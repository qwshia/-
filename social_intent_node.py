"""Social intent node: parallel consumer of arbiter-collected social intents.

Consumes npc_intents whose kind is in VALID_SOCIAL_INTENT_KINDS and produces
social_updates (applied by social_node, the single graph writer) plus minimal
npcs patches. Does NOT call LLM and does NOT invent numeric values.
"""
import re
import copy

from langchain_core.runnables import RunnableConfig
from state import AgentState
from constants import (
    VALID_SOCIAL_INTENT_KINDS, VALID_CONNECTION_TYPES, VALID_EDGE_ATTRS,
    SOCIAL_COMPOSITE_INTENTS,
)
from memory_store import write_npc_long_term_memory
from world_memory_store import write_world_memory
from social_network import (
    empty_social_graph,
    get_relationship, create_update, normalize_known_by,
)


def _resolve_npc(npcs, raw):
    raw = str(raw or "").strip()
    if not raw:
        return None
    if raw in (npcs or {}):
        return raw
    for nid, info in (npcs or {}).items():
        if isinstance(info, dict) and str(info.get("name", "") or "").strip() == raw:
            return nid
    return None


def _parse_detail(detail):
    kv = {}
    attrs = {}
    text = str(detail or "").strip()
    for part in re.split(r"[;|]", text):
        part = part.strip()
        if not part:
            continue
        if "=" in part:
            k, v = part.split("=", 1)
            kv[k.strip().lower()] = v.strip()
            kl = k.strip().lower()
            if kl in VALID_EDGE_ATTRS:
                try:
                    attrs[kl] = float(v.strip())
                except (TypeError, ValueError):
                    pass
            continue
        m = re.match(r"^(trust|affinity|fear|resentment|dependency|familiarity)\s*[:：]\s*([+-]?\d+\.?\d*)$", part, re.I)
        if m:
            attrs[m.group(1).lower()] = float(m.group(2))
            continue
        low = part.lower()
        if low in ("create", "spread"):
            kv["mode"] = low
    if "strength" in kv:
        try:
            kv["_strength"] = float(kv["strength"])
        except (TypeError, ValueError):
            pass
    if "credibility" in kv:
        try:
            kv["_credibility"] = float(kv["credibility"])
        except (TypeError, ValueError):
            pass
    return kv, attrs


async def social_intent_node(state: AgentState, config: RunnableConfig = None) -> dict:
    npcs = state.get("npcs") or {}
    graph = state.get("social_graph")
    if not isinstance(graph, dict):
        graph = empty_social_graph(npcs)

    tick = int(state.get("world_tick") or 0)
    intents = state.get("npc_intents") or []

    thread_id = ""
    if isinstance(config, dict):
        thread_id = config.get("configurable", {}).get("thread_id", "")
    else:
        try:
            thread_id = getattr(config, "configurable", {}).get("thread_id", "")
        except Exception:
            thread_id = ""

    npcs_patch = {}
    ui_events = []
    social_updates = []

    for entry in intents:
        if not isinstance(entry, dict):
            continue
        intent = entry.get("intent")
        if not isinstance(intent, dict):
            continue
        kind = str(intent.get("kind", "")).strip().lower()
        if kind not in VALID_SOCIAL_INTENT_KINDS:
            continue

        nid = entry.get("npc_id")
        info = npcs.get(nid) if isinstance(npcs, dict) else None
        if not isinstance(info, dict):
            continue
        status = str(info.get("status", "alive") or "alive").strip().lower()
        if status == "dead":
            write_world_memory(
                thread_id, "system", "system_event",
                f"{info.get('name', nid)} 无法执行社交意图（状态：{status}）",
                {"scene": str(info.get("location", "") or ""), "kind": "social_blocked", "tick": tick}
            )
            npcs_patch.setdefault(nid, {})["current_intent"] = None
            continue

        npc_name = str(info.get("name", nid) or nid).strip()
        target_raw = str(intent.get("target", "") or "").strip()
        detail = str(intent.get("detail", "") or "").strip()
        kv, attrs = _parse_detail(detail)

        # ---------- edge-creation kinds ----------
        if kind in ("alliance", "rivalry", "kinship"):
            target_nid = _resolve_npc(npcs, target_raw)
            if not target_nid or target_nid == nid:
                write_world_memory(
                    thread_id, "system", "system_event",
                    f"{npc_name} 的 {kind} 意图目标无效",
                    {"scene": str(info.get("location", "") or ""), "kind": kind, "tick": tick}
                )
                npcs_patch.setdefault(nid, {})["current_intent"] = None
                continue
            tname = str((npcs.get(target_nid) or {}).get("name", target_nid)).strip()
            strength = kv.get("_strength", 0.5)
            social_updates.append(create_update("connect", a=nid, b=target_nid,
                                                connection_type=kind, strength=strength, note=detail or kind))
            # attr deltas -> set
            rel = get_relationship(graph, nid, target_nid)
            fields = {}
            for attr, delta in attrs.items():
                if attr not in VALID_EDGE_ATTRS:
                    continue
                cur = float(rel.get(attr, 0.0) or 0.0)
                fields[attr] = max(0.0, min(1.0, cur + float(delta)))
            if fields:
                fields["last_interaction_type"] = "social_intent"
                social_updates.append(create_update("set", a=nid, b=target_nid, fields=fields))
            write_world_memory(
                thread_id, "system", "action",
                f"{npc_name} 与 {tname} 建立 {kind} 关系",
                {"scene": str(info.get("location", "") or ""), "target": tname, "kind": kind, "tick": tick}
            )
            write_npc_long_term_memory(
                thread_id, nid, "intent",
                f"我与{tname}建立了{kind}关系",
                {"scene": str(info.get("location", "") or ""), "target": tname, "kind": kind, "tick": tick}
            )
            write_npc_long_term_memory(
                thread_id, target_nid, "intent",
                f"{npc_name}与我建立了{kind}关系",
                {"scene": str(info.get("location", "") or ""), "target": npc_name, "kind": kind, "from": nid, "tick": tick}
            )
            npcs_patch.setdefault(nid, {})["current_intent"] = None
            continue

        if kind == "info_channel":
            parts = [x.strip() for x in target_raw.split(",") if x.strip()]
            if len(parts) >= 2:
                a_id = _resolve_npc(npcs, parts[0])
                b_id = _resolve_npc(npcs, parts[1])
                if a_id and b_id and a_id != b_id:
                    if (f"{a_id}->{b_id}" in (graph.get("relationships") or {}) or
                        f"{b_id}->{a_id}" in (graph.get("relationships") or {})):
                        write_world_memory(
                            thread_id, "system", "system_event",
                            f"{npc_name} 的 info_channel 作废：{parts[0]} 与 {parts[1]} 已有关系",
                            {"scene": str(info.get("location", "") or ""), "kind": "info_channel_blocked", "tick": tick}
                        )
                        npcs_patch.setdefault(nid, {})["current_intent"] = None
                        continue
                    strength = kv.get("_strength", 0.5)
                    social_updates.append(create_update("connect", a=a_id, b=b_id,
                                                        connection_type="info_channel", strength=strength,
                                                        note=detail or "info_channel"))
                    social_updates.append(create_update("connect", a=b_id, b=a_id,
                                                        connection_type="info_channel", strength=strength,
                                                        note=detail or "info_channel"))
                    social_updates.append(create_update("set", a=a_id, b=b_id, fields={"via": nid}))
                    social_updates.append(create_update("set", a=b_id, b=a_id, fields={"via": nid}))
                    an = str((npcs.get(a_id) or {}).get("name", a_id))
                    bn = str((npcs.get(b_id) or {}).get("name", b_id))
                    write_world_memory(
                        thread_id, "system", "action",
                        f"{npc_name} 为 {an} 与 {bn} 牵线",
                        {"scene": str(info.get("location", "") or ""), "target": f"{an},{bn}", "kind": "info_channel", "tick": tick}
                    )
                    write_npc_long_term_memory(
                        thread_id, nid, "intent",
                        f"我为{an}与{bn}牵线",
                        {"scene": str(info.get("location", "") or ""), "target": f"{an},{bn}", "kind": "info_channel", "tick": tick}
                    )
                    write_npc_long_term_memory(
                        thread_id, a_id, "intent",
                        f"{npc_name}把我和{bn}牵线了",
                        {"scene": str(info.get("location", "") or ""), "target": bn, "kind": "info_channel_received", "from": nid, "tick": tick}
                    )
                    write_npc_long_term_memory(
                        thread_id, b_id, "intent",
                        f"{npc_name}把我和{an}牵线了",
                        {"scene": str(info.get("location", "") or ""), "target": an, "kind": "info_channel_received", "from": nid, "tick": tick}
                    )
                    npcs_patch.setdefault(nid, {})["current_intent"] = None
                    continue
            write_world_memory(
                thread_id, "system", "system_event",
                f"{npc_name} 的 info_channel 意图缺少两个对象",
                {"scene": str(info.get("location", "") or ""), "kind": "info_channel_blocked", "tick": tick}
            )
            npcs_patch.setdefault(nid, {})["current_intent"] = None
            continue

        if kind in ("secret_shared", "secret_leverage"):
            target_nid = _resolve_npc(npcs, target_raw)
            if not target_nid or target_nid == nid:
                write_world_memory(
                    thread_id, "system", "system_event",
                    f"{npc_name} 的 {kind} 意图目标无效",
                    {"scene": str(info.get("location", "") or ""), "kind": kind, "tick": tick}
                )
                npcs_patch.setdefault(nid, {})["current_intent"] = None
                continue
            shared = (kind == "secret_shared")
            if shared:
                owner, knower = nid, target_nid
            else:
                owner, knower = target_nid, nid
            fact = kv.get("fact") or detail
            social_updates.append(create_update("reveal", owner=owner, knower=knower, fact=fact, shared=shared))
            ct = "secret_shared" if shared else "secret_leverage"
            social_updates.append(create_update("connect", a=knower, b=owner,
                                                connection_type=ct, note=f"秘密:{str(fact)[:40]}" if fact else None))
            # cognition updates (npcs patch)
            owner_info = npcs.get(owner) or {}
            owner_cog = copy.deepcopy(owner_info.get("cognition") or [])
            matched = False
            for c in owner_cog:
                if isinstance(c, dict) and c.get("type") == "secret":
                    content = str(c.get("content", "")).strip()
                    if fact and (fact in content or content in fact):
                        kb = normalize_known_by(list(c.get("known_by") or []), valid_npc_ids=list(npcs.keys()), exclude=[owner])
                        if shared and knower not in kb:
                            kb = normalize_known_by(kb + [knower], valid_npc_ids=list(npcs.keys()), exclude=[owner])
                        c["known_by"] = kb
                        matched = True
                        break
            if not matched and fact:
                owner_cog.append({"type": "secret", "content": fact, "reveal_condition": "",
                                 "known_by": normalize_known_by(([knower] if shared else []), valid_npc_ids=list(npcs.keys()), exclude=[owner])})
            npcs_patch.setdefault(owner, {})["cognition"] = owner_cog
            knower_info = npcs.get(knower) or {}
            knower_cog = copy.deepcopy(knower_info.get("cognition") or [])
            new_secret = {"type": "secret", "content": fact, "reveal_condition": "",
                          "known_by": normalize_known_by(([owner] if shared else []), valid_npc_ids=list(npcs.keys()), exclude=[knower])}
            if not any(isinstance(c, dict) and c.get("type") == "secret" and str(c.get("content", "")).strip() == fact for c in knower_cog):
                knower_cog.append(new_secret)
            npcs_patch.setdefault(knower, {})["cognition"] = knower_cog
            write_world_memory(
                thread_id, "system", "action",
                f"{npc_name} 与 {str((npcs.get(target_nid) or {}).get('name', target_nid))} 建立秘密连接（{'共享' if shared else '要挟'}）",
                {"scene": str(info.get("location", "") or ""), "target": target_nid, "kind": kind, "tick": tick}
            )
            target_name = str((npcs.get(target_nid) or {}).get("name", target_nid))
            fact = kv.get("fact") or detail
            if shared:
                write_npc_long_term_memory(
                    thread_id, nid, "intent",
                    f"我向{target_name}分享了我的秘密：{fact}",
                    {"scene": str(info.get("location", "") or ""), "target": target_name, "kind": "secret_shared", "fact": fact, "tick": tick}
                )
                write_npc_long_term_memory(
                    thread_id, target_nid, "intent",
                    f"{npc_name}向我分享了TA的秘密：{fact}",
                    {"scene": str(info.get("location", "") or ""), "target": npc_name, "kind": "secret_shared", "from": nid, "fact": fact, "tick": tick}
                )
            else:
                write_npc_long_term_memory(
                    thread_id, nid, "intent",
                    f"我利用{target_name}的秘密进行要挟：{fact}",
                    {"scene": str(info.get("location", "") or ""), "target": target_name, "kind": "secret_leverage", "fact": fact, "tick": tick}
                )
                write_npc_long_term_memory(
                    thread_id, target_nid, "intent",
                    f"{npc_name}对我进行要挟",
                    {"scene": str(info.get("location", "") or ""), "target": npc_name, "kind": "secret_leveraged", "from": nid, "tick": tick}
                )
            npcs_patch.setdefault(nid, {})["current_intent"] = None
            continue

        if kind == "secret_leveraged":
            target_nid = _resolve_npc(npcs, target_raw)
            if not target_nid or target_nid == nid:
                write_world_memory(
                    thread_id, "system", "system_event",
                    f"{npc_name} 的 {kind} 意图目标无效",
                    {"scene": str(info.get("location", "") or ""), "kind": kind, "tick": tick}
                )
                npcs_patch.setdefault(nid, {})["current_intent"] = None
                continue
            tname = str((npcs.get(target_nid) or {}).get("name", target_nid)).strip()
            strength = kv.get("_strength", 0.5)
            social_updates.append(create_update("connect", a=nid, b=target_nid,
                                                connection_type="secret_leveraged", strength=strength,
                                                note=detail or "secret_leveraged"))
            rel = get_relationship(graph, nid, target_nid)
            fields = {}
            for attr, delta in attrs.items():
                if attr not in VALID_EDGE_ATTRS:
                    continue
                cur = float(rel.get(attr, 0.0) or 0.0)
                fields[attr] = max(0.0, min(1.0, cur + float(delta)))
            if fields:
                fields["last_interaction_type"] = "social_intent"
                social_updates.append(create_update("set", a=nid, b=target_nid, fields=fields))
            write_world_memory(
                thread_id, "system", "action",
                f"{npc_name} 记录被 {tname} 要挟",
                {"scene": str(info.get("location", "") or ""), "target": tname, "kind": kind, "tick": tick}
            )
            write_npc_long_term_memory(
                thread_id, nid, "intent",
                f"我被{tname}要挟",
                {"scene": str(info.get("location", "") or ""), "target": tname, "kind": "secret_leveraged", "tick": tick}
            )
            write_npc_long_term_memory(
                thread_id, target_nid, "intent",
                f"{npc_name} 记录了被我要挟",
                {"scene": str(info.get("location", "") or ""), "target": npc_name, "kind": "secret_leveraged", "from": nid, "tick": tick}
            )
            npcs_patch.setdefault(nid, {})["current_intent"] = None
            continue

        if kind == "disconnect":
            target_nid = _resolve_npc(npcs, target_raw)
            if not target_nid or target_nid == nid:
                write_world_memory(
                    thread_id, "system", "system_event",
                    f"{npc_name} 的 disconnect 意图目标无效",
                    {"scene": str(info.get("location", "") or ""), "kind": "disconnect", "tick": tick}
                )
                npcs_patch.setdefault(nid, {})["current_intent"] = None
                continue
            dormant = str(kv.get("dormant", "true")).lower() != "false"
            social_updates.append(create_update("disconnect", a=nid, b=target_nid, dormant=dormant, note=detail or "disconnect"))
            social_updates.append(create_update("disconnect", a=target_nid, b=nid, dormant=dormant, note=detail or "disconnect"))
            tname = str((npcs.get(target_nid) or {}).get("name", target_nid))
            write_world_memory(
                thread_id, "system", "action",
                f"{npc_name} 与 {tname} 断绝关系",
                {"scene": str(info.get("location", "") or ""), "target": tname, "kind": "disconnect", "tick": tick}
            )
            write_npc_long_term_memory(
                thread_id, nid, "intent",
                f"我与{tname}断绝了关系",
                {"scene": str(info.get("location", "") or ""), "target": tname, "kind": "disconnect", "tick": tick}
            )
            write_npc_long_term_memory(
                thread_id, target_nid, "intent",
                f"{npc_name}与我断绝了关系",
                {"scene": str(info.get("location", "") or ""), "target": npc_name, "kind": "disconnect_received", "from": nid, "tick": tick}
            )
            npcs_patch.setdefault(nid, {})["current_intent"] = None
            continue

        # ---------- faction ----------
        if kind == "faction_join":
            fid = None
            for fid2, f in (graph.get("factions") or {}).items():
                if isinstance(f, dict) and (str(f.get("name", "")).strip() == target_raw or fid2 == target_raw):
                    fid = fid2
                    break
            if not fid:
                write_world_memory(
                    thread_id, "system", "system_event",
                    f"{npc_name} 加入阵营失败：{target_raw} 不存在",
                    {"scene": str(info.get("location", "") or ""), "kind": "faction_join", "tick": tick}
                )
                npcs_patch.setdefault(nid, {})["current_intent"] = None
                continue
            social_updates.append(create_update("faction_join", npc=nid, faction=fid))
            write_world_memory(
                thread_id, "system", "action",
                f"{npc_name} 加入阵营 {target_raw}",
                {"scene": str(info.get("location", "") or ""), "target": target_raw, "kind": "faction_join", "tick": tick}
            )
            write_npc_long_term_memory(
                thread_id, nid, "intent",
                f"我加入了阵营{target_raw}",
                {"scene": str(info.get("location", "") or ""), "target": target_raw, "kind": "faction_join", "tick": tick}
            )
            npcs_patch.setdefault(nid, {})["current_intent"] = None
            continue

        if kind == "faction_leave":
            fid = None
            for fid2, f in (graph.get("factions") or {}).items():
                if isinstance(f, dict) and (str(f.get("name", "")).strip() == target_raw or fid2 == target_raw):
                    fid = fid2
                    break
            if not fid:
                write_world_memory(
                    thread_id, "system", "system_event",
                    f"{npc_name} 退出阵营失败：{target_raw} 不存在",
                    {"scene": str(info.get("location", "") or ""), "kind": "faction_leave", "tick": tick}
                )
                npcs_patch.setdefault(nid, {})["current_intent"] = None
                continue
            social_updates.append(create_update("faction_leave", npc=nid, faction=fid, note=detail or None))
            write_world_memory(
                thread_id, "system", "action",
                f"{npc_name} 退出阵营 {target_raw}",
                {"scene": str(info.get("location", "") or ""), "target": target_raw, "kind": "faction_leave", "tick": tick}
            )
            write_npc_long_term_memory(
                thread_id, nid, "intent",
                f"我退出了阵营{target_raw}",
                {"scene": str(info.get("location", "") or ""), "target": target_raw, "kind": "faction_leave", "tick": tick}
            )
            npcs_patch.setdefault(nid, {})["current_intent"] = None
            continue

        # ---------- rumor ----------
        if kind == "spread_rumor":
            content = target_raw
            mode = kv.get("mode", "create")
            to_name = kv.get("to", "")
            to_nid = _resolve_npc(npcs, to_name) if to_name else None
            credibility = kv.get("_credibility", 0.5)
            if mode == "spread":
                rid = kv.get("rumor_id")
                if not rid:
                    for rid2, r in (graph.get("rumors") or {}).items():
                        if isinstance(r, dict) and content and content in str(r.get("content", "")):
                            rid = rid2
                            break
                if rid and rid in (graph.get("rumors") or {}):
                    if to_nid:
                        _u = create_update("rumor_spread", rumor_id=rid, to=to_nid,
                                          distortion=float(kv.get("distortion", 0.0)))
                        _u["from"] = nid
                        social_updates.append(_u)
                    write_world_memory(
                        thread_id, "system", "action",
                        f"{npc_name} 传播舆论：{content}",
                        {"scene": str(info.get("location", "") or ""), "target": content, "kind": "spread_rumor", "tick": tick}
                    )
                    write_npc_long_term_memory(
                        thread_id, nid, "intent",
                        f"我传播了舆论：{content}",
                        {"scene": str(info.get("location", "") or ""), "target": content, "kind": "spread_rumor", "tick": tick}
                    )
                    if to_nid:
                        write_npc_long_term_memory(
                            thread_id, to_nid, "intent",
                            f"{npc_name}向我传播了舆论：{content}",
                            {"scene": str(info.get("location", "") or ""), "target": content, "kind": "spread_rumor_received", "from": nid, "tick": tick}
                        )
                    npcs_patch.setdefault(nid, {})["current_intent"] = None
                    continue
                mode = "create"
            targets = [to_nid] if to_nid else []
            social_updates.append(create_update("rumor_create", content=content, source=nid,
                                                credibility=credibility, targets=targets))
            write_world_memory(
                thread_id, "system", "action",
                f"{npc_name} 发起舆论：{content}",
                {"scene": str(info.get("location", "") or ""), "target": content, "kind": "spread_rumor", "tick": tick}
            )
            write_npc_long_term_memory(
                thread_id, nid, "intent",
                f"我发起了舆论：{content}",
                {"scene": str(info.get("location", "") or ""), "target": content, "kind": "spread_rumor", "tick": tick}
            )
            for _t in targets:
                if _t and _t != nid:
                    write_npc_long_term_memory(
                        thread_id, _t, "intent",
                        f"{npc_name}向我传播了舆论：{content}",
                        {"scene": str(info.get("location", "") or ""), "target": content, "kind": "spread_rumor_received", "from": nid, "tick": tick}
                    )
            npcs_patch.setdefault(nid, {})["current_intent"] = None
            continue

        # ---------- composite social intents ----------
        if kind in SOCIAL_COMPOSITE_INTENTS:
            target_nid = _resolve_npc(npcs, target_raw)
            if target_nid and target_nid != nid:
                rel = get_relationship(graph, nid, target_nid)
                fields = {}
                for attr, delta in attrs.items():
                    if attr not in VALID_EDGE_ATTRS:
                        continue
                    cur = float(rel.get(attr, 0.0) or 0.0)
                    fields[attr] = max(0.0, min(1.0, cur + float(delta)))
                if fields:
                    fields["last_interaction_type"] = "social_intent"
                    social_updates.append(create_update("set", a=nid, b=target_nid, fields=fields))
                tname = str((npcs.get(target_nid) or {}).get("name", target_nid))
                write_world_memory(
                    thread_id, "system", "action",
                    f"{npc_name} 对 {tname} 执行 {kind}",
                    {"scene": str(info.get("location", "") or ""), "target": tname, "kind": kind, "tick": tick}
                )
                if kind not in ("protect", "betray", "comfort", "warn", "accuse"):
                    write_npc_long_term_memory(
                        thread_id, nid, "intent",
                        f"我对{tname}执行了{kind}",
                        {"scene": str(info.get("location", "") or ""), "target": tname, "kind": kind, "tick": tick}
                    )
                    write_npc_long_term_memory(
                        thread_id, target_nid, "intent",
                        f"{npc_name}对我执行了{kind}",
                        {"scene": str(info.get("location", "") or ""), "target": npc_name, "kind": kind, "from": nid, "tick": tick}
                    )
            else:
                write_world_memory(
                    thread_id, "system", "system_event",
                    f"{npc_name} 的 {kind} 意图目标无效",
                    {"scene": str(info.get("location", "") or ""), "kind": kind, "tick": tick}
                )
            npcs_patch.setdefault(nid, {})["current_intent"] = None
            continue

        # ---------- fallback ----------
        npcs_patch.setdefault(nid, {})["current_intent"] = None

    out = {}
    if npcs_patch:
        out["npcs"] = npcs_patch
    if ui_events:
        out["ui_events"] = ui_events
    if social_updates:
        out["social_updates"] = social_updates
    return out