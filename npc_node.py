"""通用 NPC 执行器：npc_worker（对玩家回话）。"""
import re
import asyncio

from langchain_core.runnables import RunnableConfig
from langchain_core.messages import HumanMessage

from config import actor_llm
from state import AgentState
from stream_bus import inc_registered, push_chunk, push_end, push_start

from npc_node_tag_parser import parse_npc_tags
from rag_manager import retrieve_npc_memory
from world_memory_store import write_world_memory
from memory_store import write_npc_long_term_memory
from item_utils import unlock_hint
from utils import _format_attire, _get_item_names
from social_network import empty_social_graph, normalize_known_by
from prompt_context import build_npc_ctx
from npc_node_prompt_builder import build_npc_reply_prompt
from constants import VALID_INTENT_KINDS, VALID_NPC_OUTPUT_TAGS


def _safe_float(val, default=0.0):
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _safe_int(val, default=0):
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _fact_spoken(fact, content):
    if not fact or not content:
        return False
    fact = str(fact).strip()
    content = str(content)
    if fact in content:
        return True
    for tok in fact.split():
        if len(tok) >= 2 and tok in content:
            return True
    return False


def _cut_at_marks(text):
    return text


def _norm_weakness(w):
    if isinstance(w, list):
        return [x for x in w if isinstance(x, dict)]
    if isinstance(w, dict) and w:
        return [w]
    return []


async def _npc_respond(prompt, npc_id, requested_items=None, thread_id=""):
    inc_registered()
    await push_start(npc_id)
    full = ""
    pushed = 0
    half_beat_done = False
    try:
        async for chunk in actor_llm.astream([HumanMessage(content=prompt)]):
            t = chunk.content if isinstance(chunk.content, str) else ""
            if not t and isinstance(chunk.content, list):
                t = "".join(
                    (c.get("text", "") if isinstance(c, dict) else str(c)) for c in chunk.content
                )
            if not t:
                continue
            full += t
            safe = _cut_at_marks(full)
            if not half_beat_done and safe.strip():
                half_beat_done = True
                await asyncio.sleep(0.6)
            if len(safe) > pushed:
                await push_chunk(npc_id, safe[pushed:])
                pushed = len(safe)
        await push_end(npc_id)
    except Exception:
        await push_end(npc_id)
        return "（网络异常，没有说话。）", False, None, None, None, {}

    parsed = parse_npc_tags(full)
    content = parsed["content"]
    weakness_hit = parsed.get("weakness_hit")
    surrender_items = parsed.get("surrender_items", []) or []
    npc_intent = parsed.get("intent")
    state_tags = parsed.get("state_tags")
    return content, True, weakness_hit, surrender_items, npc_intent, state_tags


async def npc_worker(state, config):
    thread_id = config.get("configurable", {}).get("thread_id", "") if isinstance(config, dict) else getattr(config, "configurable", {}).get("thread_id", "")
    npc_id = state.get("npc_id", "")
    npcs = state.get("npcs") or {}
    info = npcs.get(npc_id) or {}
    player_scene = state.get("current_scene", "未知")
    npc_scene = info.get("location", "未知") or "未知"
    if npc_scene != player_scene:
        return {}
    scene = player_scene
    _npc_status = str(info.get("status", "alive") or "alive").strip().lower()
    if _npc_status in ("dead", "absent"):
        return {}

    user_msg = state.get("user_msg", "")

    player_intent = state.get("player_intent") or {}
    intent_type = player_intent.get("intent_type", "chat")
    intent_command = player_intent.get("command")
    clean_msg = player_intent.get("clean_msg") or user_msg

    attire_change = None
    requested_items = []
    offered_items = []
    move_target = None

    if isinstance(intent_command, dict):
        ctype = intent_command.get("type")
        citem = intent_command.get("item")
        cscene = intent_command.get("scene")
        if ctype in ("put_on", "take_off"):
            if isinstance(citem, list):
                attire_items = [str(x) for x in citem if x]
            elif isinstance(citem, str) and citem:
                attire_items = [citem]
            else:
                attire_items = []
            if attire_items:
                action = ctype
                if "全部" in attire_items:
                    attire_change = (action, "全部")
                else:
                    attire_change = (action, attire_items)
        if ctype == "give":
            if isinstance(citem, list):
                requested_items = [str(x) for x in citem if x]
            elif isinstance(citem, str) and citem:
                requested_items = [citem]
        if ctype == "move":
            move_target = cscene
        if ctype == "take":
            if isinstance(citem, list):
                offered_items = [str(x) for x in citem if x]
            elif isinstance(citem, str) and citem:
                offered_items = [citem]

    user_msg = clean_msg
    name = info.get("name", npc_id)
    attire_raw = info.get("attire", [])
    if isinstance(attire_raw, str):
        attire = [attire_raw.strip()] if attire_raw.strip() and attire_raw.strip() not in ("", "无") else []
    elif isinstance(attire_raw, dict):
        attire = [str(v).strip() for v in attire_raw.values() if str(v).strip() and str(v).strip() != "无"]
    elif isinstance(attire_raw, list):
        attire = [str(x).strip() for x in attire_raw if str(x).strip() and str(x).strip() != "无"]
    else:
        attire = []
    attire_text = _format_attire(attire)

    core_drive_raw = info.get("core_drive") or []
    if isinstance(core_drive_raw, dict):
        core_drive_raw = [core_drive_raw]
    core_drive_raw = [d for d in core_drive_raw if isinstance(d, dict)]
    mood = info.get("mood") or {}
    if not isinstance(mood, dict):
        mood = {}
    cognition = info.get("cognition") or []
    status = str(info.get("status", "alive")).strip()

    fears = list(info.get("fears") or [])
    desires = list(info.get("desires") or [])
    contradictions = list(info.get("contradictions") or [])

    short_plan_txt = ""


    weakness_raw = info.get("weakness", [])
    wlist = _norm_weakness(weakness_raw)
    weakness_trigger = ",".join(str(w.get("trigger", "") or "").strip() for w in wlist if str(w.get("trigger", "") or "").strip())
    weakness_state = "broken" if any(isinstance(w, dict) and str(w.get("state", "")).strip() == "broken" for w in wlist) else "closed"

    mem = info.get("memory") or {"l1": []}
    if not isinstance(mem, dict):
        mem = {"l1": []}
    l1 = list(mem.get("l1") or [])
    # memory_key 由 ctx 覆盖

    social_graph = state.get("social_graph")
    npcs_all = state.get("npcs") or {}
    if not isinstance(social_graph, dict):
        social_graph = empty_social_graph(npcs_all)
    tick = int(state.get("world_tick") or 0)

    player_name = state.get("player_name", "")

    props = state.get("props") or []
    time_phase = state.get("time_phase", "")
    available_scenes = state.get("available_scenes") or []
    all_npcs = state.get("npcs") or {}
    scenes = state.get("scenes") or {}

    items = _get_item_names(state.get("player_items") or [])
    desc_map = state.get("item_desc_map") or {}
    _snap_items = state.get("npc_private_items", {}).get(npc_id, [])
    lookup_lines = []
    _had_item_lookup = False
    # 移动指令：npc 知道要去的地方是什么样的，可拒绝
    if move_target:
        sdef = scenes.get(move_target, {})
        lookup_lines.append(f"场景「{move_target}」：{sdef.get('desc', '')}")
    # 通用物品：仅当前场景场景物品 或 本 NPC 自身物品（名称准确匹配）
    _scene_items = {}
    _cur_scene_def = scenes.get(scene, {}) if isinstance(scenes.get(scene), dict) else {}
    for _it in (_cur_scene_def.get("items") or []):
        if isinstance(_it, dict) and _it.get("name"):
            _scene_items[str(_it.get("name")).strip()] = _it.get("desc", "")
    _npc_own_names = set(str(x).strip() for x in (_snap_items or []) if x)
    for _p in (props or []):
        if isinstance(_p, dict) and str(_p.get("holder", "")).strip() == name and _p.get("name"):
            _npc_own_names.add(str(_p.get("name")).strip())
    _allowed_items = set(_scene_items.keys()) | _npc_own_names
    for nm in _allowed_items:
        if nm and nm in user_msg and nm not in offered_items:
            _desc = _scene_items.get(nm)
            if _desc is None:
                _pp = next((p for p in (props or []) if p.get("name") == nm), None)
                _desc = (_pp.get("desc") if _pp else None) or desc_map.get(nm, "")
            lookup_lines.append(f"物品「{nm}」：{_desc}")
            _had_item_lookup = True
    # 玩家给物
    if offered_items:
        for _oi in offered_items:
            _od = str(desc_map.get(_oi, "") or "").strip()
            _o_prop = next((p for p in (props or []) if p.get("name") == _oi), None)
            _status = ""
            if _o_prop and _o_prop.get("locked"):
                _status = f"（{unlock_hint(_o_prop)}）"
            lookup_lines.append(f"玩家递给你物品「{_oi}」：{(_od + _status) if _od or _status else '（无描述）'}")
    # 初始随身物品快照：仅当本轮发生了通用物品查询
    if _had_item_lookup and _snap_items:
        _cur_private = [str(p.get("name")).strip() for p in (props or [])
                        if isinstance(p, dict) and str(p.get("holder", "")).strip() == name and p.get("name")]
        lookup_lines.append(
            f"你的初始随身物品快照：{', '.join(str(x) for x in _snap_items)}；"
            f"你当前随身物品：{', '.join(_cur_private) if _cur_private else '（无）'}"
        )

    cmd_parts = []
    if status != "captured":
        if attire_change:
            _attire_items = attire_change[1]
            _attire_txt = ",".join(str(x) for x in _attire_items) if isinstance(_attire_items, (list, tuple)) else str(_attire_items)
            cmd_parts.append(f"- 脱掉衣物：{_attire_txt}")
        if requested_items:
            cmd_parts.append(f"- 索要物品：{','.join(requested_items)}")
        if offered_items:
            cmd_parts.append(f"- 玩家给你物品：{','.join(offered_items)}")
        if move_target:
            cmd_parts.append(f"- 前往地点：{move_target}")

    _skip_rag = (intent_type == "command") or (len(clean_msg) <= 4) or (move_target is not None) or bool(requested_items) or bool(offered_items) or bool(attire_change)
    _meaningless_words = ["宝宝", "亲爱的", "你好", "在吗", "谢谢", "喜欢你", "爱你", "给我吧", "给我", "给你", "拿去", "收下"]
    if not _skip_rag:
        _clean_for_check = clean_msg
        for w in _meaningless_words:
            _clean_for_check = _clean_for_check.replace(w, "")
        if len(_clean_for_check.strip()) <= 2:
            _skip_rag = True
    rag_history = "" if _skip_rag else await retrieve_npc_memory(thread_id, npc_id, clean_msg, top_k=2)

    serves_player = any(d.get("serves") == "player" for d in core_drive_raw)
    tail_mode = "cmd" if cmd_parts else "chat"

    tone_cn = ""
    try:
        from world_prompt_builder import TONES
        profile = state.get("style_profile") or {}
        tone = str(profile.get("tone", "") or "").strip().lower()
        tone_cn = TONES.get(tone, {}).get("cn", tone) if tone else ""
    except Exception:
        pass
    if not tone_cn:
        tone_cn = "未指定"

    _npc_state = {
        "npcs": all_npcs, "scenes": state.get("scenes") or {}, "props": props,
        "available_scenes": available_scenes, "time_phase": time_phase,
        "player_name": player_name, "world_tick": tick,
    }
    _ctx = build_npc_ctx(
        info, _npc_state, scene=scene, npc_id=npc_id, npcs=all_npcs,
        social_graph=social_graph, include_rumors="player",
        include_short_plan=True, recent_n=10, allow_absent=False,
        thread_id=thread_id,
    )
    # 用统一 ctx 覆盖文本字段（保持 builder 调用不变）
    attire_text = _ctx["attire_text"]
    core_drive_txt = _ctx["core_drive_txt"]
    fears_txt = _ctx["fears_txt"]
    desires_txt = _ctx["desires_txt"]
    contradictions_txt = _ctx["contradictions_txt"]
    mood_txt = _ctx["mood_txt"]
    private_txt = _ctx["private_txt"]
    present_txt = _ctx["present_txt"]
    available_txt = _ctx["available_txt"]
    scene_items_txt = _ctx["scene_items_txt"]
    memory_key = _ctx["memory_key"]
    recent_life = _ctx["recent_life"]
    key_memories_txt = recent_life
    social_ctx = _ctx["social_ctx"]
    facts_txt_v, secrets_txt_v, beliefs_txt_v, forbidden_txt_v = _ctx["facts_txt"], _ctx["secrets_txt"], _ctx["beliefs_txt"], _ctx["forbidden_txt"]
    # cognition 仍保留 raw 供 available_secrets 计算；文本字段由 ctx 提供
    facts_txt = facts_txt_v
    secrets_txt = secrets_txt_v
    beliefs_txt = beliefs_txt_v
    forbidden_txt = forbidden_txt_v
    # ctx 覆盖其余标量字段（本地冗余计算已移除）
    role = _ctx["role"]
    personality = _ctx["personality"]
    appearance = _ctx["appearance"]
    background = _ctx["background"]
    self_interest = _ctx["self_interest"]
    moral_boundary = _ctx["moral_boundary"]
    attachment = _ctx["attachment"]
    impulsivity = _ctx["impulsivity"]
    social_initiative = _ctx["social_initiative"]
    perspective = _ctx["perspective"]
    aff = _ctx["aff"]
    short_plan_txt = _ctx["short_plan_txt"]
    _available_secrets = [c for c in (cognition or []) if isinstance(c, dict) and c.get("type") == "secret" and c.get("content")]

    prompt = build_npc_reply_prompt(
        name=name, role=role, attire_text=attire_text, personality=personality,
        appearance=appearance, background=background, core_drive_txt=core_drive_txt,
        self_interest=self_interest, moral_boundary=moral_boundary, attachment=attachment,
        impulsivity=impulsivity, social_initiative=social_initiative,
        mood_txt=mood_txt, status=status,
        fears_txt=fears_txt, desires_txt=desires_txt, contradictions_txt=contradictions_txt,
        perspective=perspective, facts_txt=facts_txt, secrets_txt=secrets_txt, beliefs_txt=beliefs_txt, forbidden_txt=forbidden_txt,
        weakness=wlist, weakness_trigger=weakness_trigger, weakness_state=weakness_state,
        aff=aff, memory_key=memory_key,
        social_ctx=social_ctx,
        recent_life=key_memories_txt, private_txt=private_txt, user_msg=user_msg,
        scene=scene, player_name=player_name, time_phase=time_phase,
        available_txt=available_txt, present_txt=present_txt, scene_items_txt=scene_items_txt, cmd_parts=cmd_parts,
        intent_type=intent_type, lookup_lines=lookup_lines, rag_history=rag_history,
        tone=tone_cn, tail_mode=tail_mode, available_secrets=_available_secrets,
        player_name_for_secret=player_name, serves_player=serves_player,
        has_items=bool(props or state.get("player_items")),
        has_offered_items=bool(offered_items),
        short_plan_txt=short_plan_txt,
    )

    content, ok, weakness_hit, surrender_items, npc_intent, state_tags = await _npc_respond(prompt, npc_id, requested_items, thread_id)

    # weakness hit
    _weak_effective_hit = False
    if weakness_trigger and ok and weakness_state != "broken" and weakness_hit is True:
        _weak_effective_hit = True

    round_entry = f"玩家：{user_msg}"
    if ok:
        round_entry += f"\n{name}：{content}"
    if move_target and ok:
        round_entry += f"\n[行动]{name}前往了{move_target}"
    if _weak_effective_hit:
        round_entry += f"\n[行动]{name}的心理防线崩溃了"
    _reveals = state_tags.get("reveal", []) if isinstance(state_tags, dict) else []
    if _reveals and any(_fact_spoken(r, content) for r in _reveals):
        round_entry += f"\n[行动]{name}向玩家透露了秘密"
        write_npc_long_term_memory(
            thread_id, npc_id, "state_change",
            "我向玩家透露了秘密",
            {"scene": scene, "kind": "secret_reveal", "tick": int(state.get("world_tick") or 0)}
        )
        write_world_memory(
            thread_id, npc_id, "secret_reveal",
            f"{name}向玩家透露了秘密",
            {"scene": scene, "kind": "secret_reveal", "tick": int(state.get("world_tick") or 0)}
        )
    l1.append(round_entry)
    if len(l1) > 10:
        l1 = l1[-10:]

    # memory.key update：关键记忆仅由 NPC 输出的 [key_memory:] 标签增加
    new_key_parts = list(memory_key.split(";")) if memory_key else []
    for km in (state_tags.get("key_memory", []) if isinstance(state_tags, dict) else []):
        if km and km not in new_key_parts:
            new_key_parts.append(km)
    new_key_parts = [p.strip() for p in new_key_parts if p.strip()]
    seen = set()
    deduped = []
    for p in new_key_parts:
        if p not in seen:
            seen.add(p)
            deduped.append(p)
    new_key = ";".join(deduped) if deduped else memory_key
    new_mem = {"l1": l1, "key": new_key}

    npc_patch = {npc_id: {
        "memory": new_mem,
        "current_intent": None,
    }}

    out = {"history": [{"speaker": npc_id, "content": content}], "npcs": npc_patch}
    ui_events = []
    sys_msgs = []
    if weakness_trigger and ok and _weak_effective_hit:
        new_wlist = []
        _updated = False
        for w in wlist:
            if isinstance(w, dict) and not _updated and str(w.get("state", "")).strip() != "broken":
                nw = dict(w)
                nw["state"] = "broken"
                new_wlist.append(nw)
                _updated = True
            else:
                new_wlist.append(dict(w) if isinstance(w, dict) else w)
        npc_patch[npc_id]["weakness"] = new_wlist if new_wlist else wlist
        ui_events = [{"type": "mental_break", "npc_id": npc_id, "npc_name": name}]
        sys_msgs = [f"【系统】{name}的心理防线崩溃了。"]
    else:
        ui_events = []
        sys_msgs = []

    # apply state tags
    _st = state_tags if isinstance(state_tags, dict) else {}
    if _st.get("affection") is not None:
        try:
            _delta = int(_st["affection"])
            npc_patch[npc_id]["affection"] = max(-100, min(500, aff + _delta))
        except (TypeError, ValueError):
            pass
    _mood_val = _st.get("mood", "")
    if _mood_val:
        _mp = _mood_val.split("|", 1)
        _nm = _mp[0].strip()
        _mr = _mp[1].strip() if len(_mp) > 1 else "对话影响"
        if _nm:
            if _nm == mood.get("current"):
                npc_patch[npc_id]["mood"] = {"current": _nm, "reason": _mr, "since_tick": mood.get("since_tick", 1), "stability": mood.get("stability", "stable")}
            else:
                npc_patch[npc_id]["mood"] = {"current": _nm, "reason": _mr, "since_tick": 1, "stability": mood.get("stability", "stable")}
    for _field, _cur in (("contradictions", contradictions),):
        _cur_list = list(_cur)
        _field_cn = {"contradictions": "矛盾"}[_field]
        _added = [x for x in _st.get(f"{_field}_add", []) if x and x not in _cur_list]
        _removed = [x for x in _st.get(f"{_field}_remove", []) if x in _cur_list]
        for _x in _added:
            _cur_list.append(_x)
        for _x in _removed:
            _cur_list = [v for v in _cur_list if v != _x]
        if _added:
            write_npc_long_term_memory(
                thread_id, npc_id, "state_change",
                f"我的{_field_cn}增加了：{', '.join(_added)}",
                {"scene": scene, "kind": f"{_field}_add", "tick": int(state.get("world_tick") or 0)}
            )
        if _removed:
            write_npc_long_term_memory(
                thread_id, npc_id, "state_change",
                f"我的{_field_cn}减少了：{', '.join(_removed)}",
                {"scene": scene, "kind": f"{_field}_remove", "tick": int(state.get("world_tick") or 0)}
            )
        if _cur_list != list(_cur):
            npc_patch[npc_id][_field] = _cur_list
    if _st.get("perspective"):
        npc_patch[npc_id]["perspective"] = _st["perspective"]
        write_npc_long_term_memory(
            thread_id, npc_id, "state_change",
            f"我的视角变成了{_st['perspective']}",
            {"scene": scene, "kind": "perspective_change", "tick": int(state.get("world_tick") or 0)}
        )
    if _st.get("beliefs_add") or _st.get("beliefs_remove"):
        _eb = [c for c in cognition if isinstance(c, dict) and c.get("type") == "belief"]
        _belief_msgs = []
        _belief_remove_msgs = []
        for _rc in (_st.get("beliefs_remove") or []):
            _rn = str(_rc).strip()
            if not _rn:
                continue
            _eb = [c for c in _eb if str(c.get("content", "")).strip() != _rn]
            _belief_remove_msgs.append(_rn)
        for _cb, _cf in (_st.get("beliefs_add") or []):
            _cf = max(0, min(100, _cf))
            _replaced = False
            for _e in _eb:
                if str(_e.get("content", "")).strip() == str(_cb).strip():
                    _e["confidence"] = _cf
                    _replaced = True
                    break
            if not _replaced:
                _eb.append({"content": _cb, "type": "belief", "confidence": _cf})
                _belief_msgs.append(_cb)
        if _belief_msgs:
            write_npc_long_term_memory(
                thread_id, npc_id, "state_change",
                f"我的信念发生了变化：{'; '.join(_belief_msgs)}",
                {"scene": scene, "kind": "beliefs_change", "tick": int(state.get("world_tick") or 0)}
            )
        if _belief_remove_msgs:
            write_npc_long_term_memory(
                thread_id, npc_id, "state_change",
                f"我放弃了信念：{'; '.join(_belief_remove_msgs)}",
                {"scene": scene, "kind": "beliefs_remove", "tick": int(state.get("world_tick") or 0)}
            )
        _nonb = [c for c in cognition if not (isinstance(c, dict) and c.get("type") == "belief")]
        npc_patch[npc_id]["cognition"] = _nonb + _eb
    if _st.get("facts_add") or _st.get("facts_remove"):
        _cog = list(npc_patch[npc_id].get("cognition", info.get("cognition") or []))
        _fact_add_msgs = []
        _fact_remove_msgs = []
        for _f in _st.get("facts_remove", []):
            _cog = [c for c in _cog if not (isinstance(c, dict) and c.get("type") == "fact" and str(c.get("content", "")).strip() == str(_f).strip())]
            _fact_remove_msgs.append(str(_f))
        for _f in _st.get("facts_add", []):
            if _f and not any(isinstance(c, dict) and c.get("type") == "fact" and str(c.get("content", "")).strip() == str(_f).strip() for c in _cog):
                _cog.append({"content": _f, "type": "fact"})
                _fact_add_msgs.append(str(_f))
        if _fact_add_msgs:
            write_npc_long_term_memory(
                thread_id, npc_id, "state_change",
                f"我知道了新事实：{'; '.join(_fact_add_msgs)}",
                {"scene": scene, "kind": "facts_add", "tick": int(state.get("world_tick") or 0)}
            )
        npc_patch[npc_id]["cognition"] = _cog
    if _st.get("secrets") or _st.get("secrets_remove"):
        _cog = list(npc_patch[npc_id].get("cognition", info.get("cognition") or []))
        _secret_add_msgs = []
        _secret_remove_msgs = []
        for _r in _st.get("secrets_remove", []):
            _cog = [c for c in _cog if not (isinstance(c, dict) and c.get("type") == "secret" and str(c.get("content", "")).strip() == str(_r).strip())]
            _secret_remove_msgs.append(str(_r))
        for _s in _st.get("secrets", []):
            _sc = _s.get("content", "") if isinstance(_s, dict) else str(_s)
            if not _sc or any(isinstance(c, dict) and c.get("type") == "secret" and str(c.get("content", "")).strip() == _sc.strip() for c in _cog):
                continue
            _rc = _s.get("reveal_condition", "") if isinstance(_s, dict) else ""
            _kb = _s.get("known_by", []) if isinstance(_s, dict) else []
            _kb = normalize_known_by(_kb, valid_npc_ids=list(all_npcs.keys()), exclude=[npc_id])
            _cog.append({"content": _sc, "type": "secret", "reveal_condition": _rc, "known_by": _kb})
            _secret_add_msgs.append(_sc)
        if _secret_add_msgs:
            write_npc_long_term_memory(
                thread_id, npc_id, "state_change",
                f"我得知了新秘密：{'; '.join(_secret_add_msgs)}",
                {"scene": scene, "kind": "secrets_add", "tick": int(state.get("world_tick") or 0)}
            )
        npc_patch[npc_id]["cognition"] = _cog
    if _st.get("forbidden_add") or _st.get("forbidden_remove"):
        _cog = list(npc_patch[npc_id].get("cognition", info.get("cognition") or []))
        _forbidden_add_msgs = []
        _forbidden_remove_msgs = []
        for _r in _st.get("forbidden_remove", []):
            _rn = _r.get("content", _r) if isinstance(_r, dict) else _r
            _cog = [c for c in _cog if not (isinstance(c, dict) and c.get("type") == "forbidden" and str(c.get("content", "")).strip() == str(_rn).strip())]
            _forbidden_remove_msgs.append(str(_rn))
        for _f in _st.get("forbidden_add", []):
            _fc = _f.get("content", "") if isinstance(_f, dict) else str(_f)
            if not _fc or any(isinstance(c, dict) and c.get("type") == "forbidden" and str(c.get("content", "")).strip() == _fc.strip() for c in _cog):
                continue
            _reason = _f.get("reason", "不愿透露") if isinstance(_f, dict) else "不愿透露"
            _cog.append({"content": _fc, "type": "forbidden", "reason": _reason})
            _forbidden_add_msgs.append(_fc)
        if _forbidden_add_msgs:
            write_npc_long_term_memory(
                thread_id, npc_id, "state_change",
                f"我有了新禁忌：{'; '.join(_forbidden_add_msgs)}",
                {"scene": scene, "kind": "forbidden_add", "tick": int(state.get("world_tick") or 0)}
            )
        npc_patch[npc_id]["cognition"] = _cog
    if (not _weak_effective_hit) and weakness_state != "broken" and (_st.get("weakness_add") or _st.get("weakness_remove")):
        _cur_w = _norm_weakness(info.get("weakness"))
        _weakness_add_msgs = []
        _weakness_remove_msgs = []
        for _r in _st.get("weakness_remove", []):
            _cur_w = [w for w in _cur_w if not (isinstance(w, dict) and str(w.get("trigger", "")) == str(_r).strip())]
            _weakness_remove_msgs.append(str(_r))
        for _a in _st.get("weakness_add", []):
            _parts = [p.strip() for p in str(_a).split("|")]
            if _parts and _parts[0]:
                _kw = [k.strip() for k in _parts[1].split(",")] if len(_parts) > 1 and _parts[1] else []
                _cur_w.append({"trigger": _parts[0], "trigger_keywords": _kw, "state": "closed"})
                _weakness_add_msgs.append(_parts[0])
        if _weakness_add_msgs:
            write_npc_long_term_memory(
                thread_id, npc_id, "state_change",
                f"我有了新弱点：{'; '.join(_weakness_add_msgs)}",
                {"scene": scene, "kind": "weakness_add", "tick": int(state.get("world_tick") or 0)}
            )
        npc_patch[npc_id]["weakness"] = _cur_w
    for _field in ("self_interest", "moral_boundary", "attachment"):
        _dv = _st.get(_field)
        if _dv is not None:
            try:
                _cur = {"self_interest": self_interest, "moral_boundary": moral_boundary, "attachment": attachment}[_field]
                npc_patch[npc_id][_field] = max(0.0, min(1.0, _cur + float(_dv)))
            except (TypeError, ValueError):
                pass
    # ---- 核心驱动力增加（仅新增，不删除）----
    _cur_drive = list(npc_patch[npc_id].get("core_drive", info.get("core_drive") or []))
    _drive_add_msgs = []
    for _cd in _st.get("core_drive_add", []):
        if not _cd:
            continue
        _parts = [p.strip() for p in str(_cd).split("|")]
        if not _parts or not _parts[0]:
            continue
        _goal = _parts[0]
        _serves = _parts[1] if len(_parts) > 1 and _parts[1] else "self"
        try:
            _priority = int(_parts[2]) if len(_parts) > 2 and _parts[2] else 100
        except (TypeError, ValueError):
            _priority = 100
        if not any(str(d.get("goal", "")).strip() == _goal for d in _cur_drive):
            _cur_drive.append({"goal": _goal, "serves": _serves, "priority": _priority})
            _drive_add_msgs.append(_goal)
            write_npc_long_term_memory(
                thread_id, npc_id, "state_change",
                f"我有了新核心驱动力：{_goal}",
                {"scene": scene, "kind": "core_drive_add", "tick": int(state.get("world_tick") or 0)}
            )
    _drive_remove_msgs = []
    for _goal in _st.get("core_drive_remove", []):
        _goal = str(_goal).strip()
        if not _goal:
            continue
        _before = len(_cur_drive)
        _cur_drive = [d for d in _cur_drive if str(d.get("goal", "")).strip() != _goal]
        if len(_cur_drive) < _before:
            _drive_remove_msgs.append(_goal)
            write_npc_long_term_memory(
                thread_id, npc_id, "state_change",
                f"我放弃了核心驱动力：{_goal}",
                {"scene": scene, "kind": "core_drive_remove", "tick": int(state.get("world_tick") or 0)}
            )
    if _drive_add_msgs or _drive_remove_msgs:
        npc_patch[npc_id]["core_drive"] = _cur_drive
    # ---- 意图出口（统一写入 current_intent，交由 arbiter 收集分发）----
    _intent = None
    _intent_msgs = []
    _intent_ui = []

    # 1. 弱肋崩溃主动交出底牌
    if surrender_items and ok and weakness_trigger:
        _held_names = {p.get("name") for p in props if p.get("name") and p.get("holder") == name}
        _valid_surrender = [x for x in surrender_items if x in _held_names]
        if _valid_surrender:
            _intent = {"kind": "give", "target": _valid_surrender[0], "detail": "主动交出底牌"}
            for _si in _valid_surrender:
                _intent_msgs.append(f"【系统】{name}主动交出了「{_si}」。")
                _intent_ui.append({"type": "item_transfer", "item": _si, "from_npc": name, "to_player": True})

    # 2. 玩家要求移动
    if _intent is None and move_target and ok:
        _intent = {"kind": "move", "target": move_target, "detail": "玩家让我去"}
        _intent_msgs.append(f"【系统】{name}答应前往{move_target}。")
        _intent_ui.append({"type": "npc_move", "npc": name, "target_scene": move_target, "from_scene": scene})
    # move_blocked validation removed; arbiter handles locks


    # 3. 玩家要求换装
    if _intent is None and attire_change and ok:
        _action = "put_on" if attire_change[0] == "put_on" else "take_off"
        _target = attire_change[1]
        _tname = _target if isinstance(_target, str) else (_target[0] if isinstance(_target, (list, tuple)) and _target else "")
        _intent = {"kind": _action, "target": _tname, "detail": "玩家让我换装"}
        _intent_msgs.append(f"【系统】{name}答应{'穿上' if _action == 'put_on' else '脱掉'}。")

    # 4. 玩家索要物品 + NPC 同意（npc_intent.kind == give）
    if _intent is None and requested_items and ok and isinstance(npc_intent, dict) and npc_intent.get("kind") == "give":
        _target_item = npc_intent.get("target", "")
        if _target_item:
            _intent = {"kind": "give", "target": _target_item, "detail": "玩家索要，我同意给予"}
            _intent_msgs.append(f"【系统】{name}把「{_target_item}」交给了你。")
            _intent_ui.append({"type": "item_transfer", "item": _target_item, "from_npc": name, "to_player": True})

    # 5. 玩家给物 + NPC 收下（npc_intent.kind == take）-> take
    if _intent is None and offered_items and ok:
        if isinstance(npc_intent, dict) and npc_intent.get("kind") == "take":
            _target_item = npc_intent.get("target", offered_items[0] if offered_items else "")
            if _target_item:
                _intent = {"kind": "take", "target": _target_item, "detail": "玩家递物，我收下"}
                _intent_msgs.append(f"【系统】{name}收下了「{_target_item}」。")
                _intent_ui.append({"type": "item_transfer", "item": _target_item, "from_player": True, "to_npc": name})
        else:
            _intent_msgs.append(f"【系统】{name}没有收下「{';'.join(offered_items)}」，但 TA 已经看到了。")

    # 6. chat 模式 NPC 自主输出的 [intent:] 标签
    if _intent is None and isinstance(npc_intent, dict) and npc_intent.get("kind") and npc_intent.get("kind") != "idle":
        if npc_intent.get("kind") in VALID_INTENT_KINDS:
            _intent = {
                "kind": npc_intent.get("kind"),
                "target": npc_intent.get("target", ""),
                "detail": npc_intent.get("detail", ""),
            }

    sys_msgs.extend(_intent_msgs)
    ui_events.extend(_intent_ui)

    # 唯一出口：写入 current_intent，交由 arbiter 收集分发（仅本轮传递，不进入长期记忆）
    round_intent_ids = set(state.get("round_intent_ids") or [])
    if npc_id in round_intent_ids:
        existing_intent = info.get("current_intent")
        _intent = existing_intent if isinstance(existing_intent, dict) else {
            "kind": "idle", "target": "", "detail": "",
        }
    elif not isinstance(_intent, dict):
        _intent = {"kind": "idle", "target": "", "detail": ""}
    npc_patch[npc_id]["current_intent"] = _intent
    out["round_intent_ids"] = [npc_id]

    # reveal handling
    _reveals = state_tags.get("reveal", []) if isinstance(state_tags, dict) else []
    if _reveals and ok:
        for rv in _reveals:
            _fact = str(rv).strip()
            if not _fact or not _fact_spoken(_fact, content):
                continue
            _clue_text = f"秘密（{name}透露）：{_fact}"
            _existing_clues = {str(c).strip() for c in (state.get("player_revealed_clues") or [])}
            _existing_facts = {str(r.get("fact", "") or "").strip() for r in (state.get("secrets_revealed") or []) if isinstance(r, dict)}
            if _fact not in _existing_facts:
                out["secrets_revealed"] = [{"npc": name, "fact": _fact}]
            if _clue_text not in _existing_clues:
                out["player_revealed_clues"] = [_clue_text]
            sys_msgs.append(f"【系统】{name}松口了，你得到一条秘密，已记入线索笔记。")
            ui_events.append({"type": "secret_revealed", "npc_name": name})
            cog = list(npc_patch[npc_id].get("cognition", info.get("cognition") or []))
            # 同步原秘密的 known_by：标记已向玩家透露
            for c in cog:
                if isinstance(c, dict) and c.get("type") == "secret":
                    _content = str(c.get("content", "")).strip()
                    if _fact and (_fact in _content or _content in _fact):
                        kb = normalize_known_by(list(c.get("known_by") or []) + ["player"], valid_npc_ids=list(all_npcs.keys()), exclude=[npc_id])
                        c["known_by"] = kb
            new_secret = {"content": f"我向玩家透露了：{_fact}", "type": "secret", "reveal_condition": "", "known_by": ["player"]}
            if new_secret not in cog:
                cog.append(new_secret)
            npc_patch[npc_id]["cognition"] = cog

    if sys_msgs:
        existing = {e.get("content") for e in (out.get("history") or []) if isinstance(e, dict)}
        for m in sys_msgs:
            if m not in existing:
                out["history"].append({"speaker": "system", "content": m})
                existing.add(m)

    if ui_events:
        out["ui_events"] = ui_events

    meta = {"scene": scene, "time": state.get("time_phase", "")}
    if ok and content:
        write_npc_long_term_memory(thread_id, npc_id, "dialog", f"玩家对我说：{user_msg}\n我回答：{content}", meta)
        write_world_memory(thread_id, npc_id, "dialog", f"{name}回答玩家：{content}", {"scene": scene, "tick": int(state.get("world_tick") or 0)})
    else:
        write_npc_long_term_memory(thread_id, npc_id, "dialog", f"玩家对我说：{user_msg}", meta)

    out["npcs"] = npc_patch
    return out
