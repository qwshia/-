"""NPC 间交流节点：p2p_node —— round-start 消费延迟 chat 意图，产出意图。

触发：NPC.current_intent.kind == "chat"（上一轮遗留）。本轮 npc_worker 产生的 chat 意图由
arbiter 跳过，保留到下一轮 round-start 再处理，避免循环。

模式：
- 单向 A→B：A 主动开口，B 被动回应。
- 互聊 A↔B：双方均有 chat 意图，prompt 鼓励更充分表达（仍为一轮）。
- 多对：无共享节点的配对并发执行；共享节点的配对只处理先到的一组，其余放弃。

产出：
- 每个 NPC 最多一个 [intent:]（核心/社交意图）+ 可选 [key_memory:] + 可选单属性 edge 标签。
- edge 标签（trust/affinity/...）写入 social_updates，由 social_node 统一落图。
- 对话与行动摘要写入双方 memory.l1 与 RAG；ui_events 保留给前端。
- 不推进时间，不调用 NPC 个人意图处理节点。
"""
import re
import asyncio

from langchain_core.messages import HumanMessage

from config import actor_llm
from state import AgentState
from langchain_core.runnables import RunnableConfig
from constants import (
    VALID_INTENT_KINDS, VALID_SOCIAL_INTENT_KINDS,
    VALID_SOCIAL_EDGE_TAGS, VALID_EDGE_ATTRS, INTENT_CATEGORY, TAIL_RULES_COMMON, TAIL_RULES_SOCIAL,
)
from npc_node_tag_parser import parse_npc_tags
from prompt_context import npc_persona_block, npc_social_block, world_dynamic_block, build_npc_ctx
from social_network import (
    empty_social_graph,
    create_update,
)
from memory_store import write_npc_long_term_memory
from rag_manager import retrieve_npc_memory
from world_memory_store import write_world_memory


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


def _merge_key(old, new_list):
    parts = [p.strip() for p in str(old or "").split(";") if p.strip()]
    for km in (new_list or []):
        km = str(km).strip()
        if km and km not in parts:
            parts.append(km)
    return ";".join(parts)


def _collect_pending_chat(npcs, scene):
    pending = []
    for nid, info in (npcs or {}).items():
        if not isinstance(info, dict):
            continue
        st = str(info.get("status", "alive") or "alive").strip().lower()
        if st not in ("alive", "captured"):
            continue
        if info.get("location") != scene:
            continue
        ci = info.get("current_intent")
        if not isinstance(ci, dict):
            continue
        if str(ci.get("kind", "")).strip().lower() != "chat":
            continue
        target_raw = str(ci.get("target", "") or "").strip()
        tid = _resolve_npc(npcs, target_raw)
        if not tid or tid == nid:
            continue
        tinfo = (npcs or {}).get(tid)
        if not isinstance(tinfo, dict) or tinfo.get("location") != scene:
            continue
        tst = str(tinfo.get("status", "alive") or "alive").strip().lower()
        if tst not in ("alive", "captured"):
            continue
        pending.append((nid, tid))
    pending.sort(key=lambda x: (x[0], x[1]))
    seen = set()
    deduped = []
    for a, b in pending:
        key = frozenset((a, b))
        if key in seen:
            continue
        seen.add(key)
        deduped.append((a, b))
    return deduped


def _greedy_select(pairs):
    selected = []
    abandoned = []
    used = set()
    for a, b in pairs:
        if a in used or b in used:
            abandoned.append((a, b))
        else:
            selected.append((a, b))
            used.add(a)
            used.add(b)
    return selected, abandoned


def _filter_pool(info, npcs, scene, self_id, avail_scenes, props, player_items):
    pool = set(VALID_INTENT_KINDS) | set(VALID_SOCIAL_INTENT_KINDS)
    pool.discard("chat")
    others = [nid for nid, i in (npcs or {}).items()
              if isinstance(i, dict) and i.get("location") == scene and nid != self_id
              and str(i.get("status", "alive") or "alive").strip().lower() in ("alive", "captured")]
    if not others:
        pool -= set(VALID_SOCIAL_INTENT_KINDS.keys())
        pool.discard("spread_rumor")
        pool -= set(VALID_SOCIAL_EDGE_TAGS)
    else:
        pool |= set(VALID_SOCIAL_EDGE_TAGS)
    avail = [s for s in (avail_scenes or []) if s and str(s).strip() and str(s).strip() != "（无）"]
    if len(avail) <= 1:
        pool -= {k for k, v in INTENT_CATEGORY.items() if v == "move"}
    has_items = bool(props or player_items)
    if not has_items:
        pool -= {k for k, v in INTENT_CATEGORY.items() if v == "item"}
    stealable = False
    for it in (player_items or []):
        if isinstance(it, dict) and it.get("name"):
            stealable = True
            break
    if not stealable:
        for p in (props or []):
            if not isinstance(p, dict):
                continue
            holder = str(p.get("holder", "") or "").strip()
            if not holder or holder == str(info.get("name", self_id)):
                continue
            holder_in_scene = any(isinstance(i, dict) and i.get("name") == holder and i.get("location") == scene
                                 for i in (npcs or {}).values())
            if holder_in_scene and p.get("carried") and p.get("name"):
                stealable = True
                break
    if not stealable:
        pool.discard("steal")
    return pool


def _parse_edge_tags(text):
    tags = []
    for attr in VALID_EDGE_ATTRS:
        for m in re.finditer(rf'\[\s*{attr}\s*:\s*([^\]|]+?)\s*\|\s*([+-]?\d+\.?\d*)\s*\]', text, re.I):
            tags.append((attr, m.group(1).strip(), m.group(2).strip()))
    return tags


async def _npc_talk(prompt: str) -> tuple[str, bool]:
    for _ in range(2):
        try:
            resp = await actor_llm.ainvoke([HumanMessage(content=prompt)])
            c = resp.content
            if isinstance(c, list):
                c = "".join((x.get("text", "") if isinstance(x, dict) else str(x)) for x in c)
            c = (c or "").strip()
            if c:
                return c, True
        except Exception:
            pass
    return "（沉默不语。）", False

def _role_block(info, self_id, npcs, graph, tick, scene, avail_scenes, present_names, props, pool, mutual, time_phase="", rag_history="", scenes=None, chat_detail="", thread_id=""):
    name = info.get("name", self_id)
    _state = {
        "npcs": npcs or {},
        "scenes": scenes or {},
        "props": props or [],
        "available_scenes": avail_scenes or [],
        "time_phase": time_phase,
        "player_name": "",
        "world_tick": tick,
    }
    _ctx = build_npc_ctx(
        info, _state, scene=scene, npc_id=self_id, npcs=npcs or {},
        social_graph=graph, include_rumors="all", include_short_plan=False,
        recent_n=10, allow_absent=False, thread_id=thread_id,
    )
    # p2p mood 后缀
    _ctx["mood_txt"] = _ctx["mood_txt"] + "[参考，不改变]"
    social_ctx = _ctx["social_ctx"]
    # p2p 的 social_ctx 可能为空，npc_social_block 仍可用


    def _desc(k):
        if k in VALID_INTENT_KINDS:
            return VALID_INTENT_KINDS[k]
        if k in VALID_SOCIAL_INTENT_KINDS:
            return VALID_SOCIAL_INTENT_KINDS[k]
        if k in VALID_SOCIAL_EDGE_TAGS:
            return VALID_SOCIAL_EDGE_TAGS[k]
        return ""

    pool_txt = "\n".join(
        f"- {k}: {_desc(k)}"
        for k in sorted(pool)
    )

    sections = []
    sections.append(npc_persona_block(_ctx, include_short_plan=False))
    sections.append(npc_social_block(_ctx))
    sections.append(world_dynamic_block(_ctx))
    if chat_detail:
        sections.append(f"[上一轮交流意图]\n{chat_detail}")
    sections.append("情境：你正在与另一位NPC对话。")
    sections.append("任务：生成一句符合人设的台词 + 尾部标签。")
    sections.append("[禁令] 不要代写对方；不要开启新场景；不要描述第三方行为。")
    if rag_history:
        sections.append(f"[RAG 相关历史记忆]\n{rag_history}")
    if mutual:
        sections.append("[互聊] 你们彼此也有话想说，请充分表达。")
    if "secret_leverage" in social_ctx or "secret_leveraged" in social_ctx:
        sections.append("[关系提示] 你与某人存在要挟/被要挟关系.若要解除/改变该威胁,需你与对方在同一轮同时发出边修改意图,双方改变方式可不同;仅单方发出不会解除威胁.")
    tail = (
        TAIL_RULES_COMMON + "\n" + TAIL_RULES_SOCIAL + "\n"
        "[意图池]\n" + pool_txt + "\n"
        "[单属性] 修改对某 NPC 的关系数值，格式 [属性名: 对方NPC名 | +/-数值]，每次只改一个属性；无关系边时不要输出。\n"
        "[key_memory] 将本轮有影响的大事记入关键记忆（自由文本，主观视角）。\n"
        "[输出格式] 主响应 40-80 字自然台词 + 尾部标签，标签统一最后一行。\n"
        "不知道时必须输出 [intent: idle]."
    )
    sections.append(tail)
    sections.append("[交互红线]\n1. 严禁编造未登记的人物/物品/地点。\n2. 严禁复读上一轮句式/神态。\n3. 动作必须基于当前真实衣着。")
    return "\n\n".join(s for s in sections if s)


def _has_pending_chat(npcs):
    for info in (npcs or {}).values():
        if isinstance(info, dict):
            ci = info.get("current_intent")
            if isinstance(ci, dict) and str(ci.get("kind", "")).strip().lower() == "chat":
                return True
    return False


async def p2p_node(state: AgentState, config: RunnableConfig = None) -> dict:
    thread_id = ""
    if isinstance(config, dict):
        thread_id = config.get("configurable", {}).get("thread_id", "")
    else:
        try:
            thread_id = getattr(config, "configurable", {}).get("thread_id", "")
        except Exception:
            thread_id = ""

    npcs = state.get("npcs") or {}
    avail_scenes = state.get("available_scenes") or []
    props = state.get("props") or []
    player_items = state.get("player_items") or []
    time_phase = state.get("time_phase", "")

    social_graph = state.get("social_graph")
    if not isinstance(social_graph, dict):
        social_graph = empty_social_graph(npcs)

    tick = int(state.get("world_tick") or 0)

    raw_pairs = []
    for nid, info in (npcs or {}).items():
        if not isinstance(info, dict):
            continue
        st = str(info.get("status", "alive") or "alive").strip().lower()
        if st not in ("alive", "captured"):
            continue
        loc = info.get("location")
        if not loc:
            continue
        ci = info.get("current_intent")
        if not isinstance(ci, dict) or str(ci.get("kind", "")).strip().lower() != "chat":
            continue
        tid = _resolve_npc(npcs, str(ci.get("target", "") or "").strip())
        if tid and tid != nid:
            tinfo = (npcs or {}).get(tid)
            if isinstance(tinfo, dict) and tinfo.get("location") == loc:
                tst = str(tinfo.get("status", "alive") or "alive").strip().lower()
                if tst in ("alive", "captured"):
                    raw_pairs.append((nid, tid))
    raw_set = set(raw_pairs)

    scenes_set = {i.get("location") for i in (npcs or {}).values() if isinstance(i, dict) and i.get("location")}
    pairs = []
    for sc in scenes_set:
        pairs.extend(_collect_pending_chat(npcs, sc))
    if not pairs:
        return {}

    mutual_map = {}
    for a, b in pairs:
        mutual_map[(a, b)] = (b, a) in raw_set

    selected, abandoned = _greedy_select(pairs)

    npcs_patch = {}
    for a, b in abandoned:
        npcs_patch.setdefault(a, {})["current_intent"] = None
        info_b = (npcs or {}).get(b) or {}
        ci_b = info_b.get("current_intent")
        if isinstance(ci_b, dict) and str(ci_b.get("kind", "")).strip().lower() == "chat":
            target_raw = str(ci_b.get("target", "") or "").strip()
            tid_b = _resolve_npc(npcs, target_raw)
            if tid_b == a:
                npcs_patch.setdefault(b, {})["current_intent"] = None

    graph = social_graph
    ui_events = []
    transcripts = []
    scene_transcripts = {}
    round_intent_ids = set()
    delayed_intents = []
    social_updates = []

    async def _run_pair(a, b):
        scene = (npcs.get(a) or {}).get("location", "未知") or "未知"
        present_names = [i.get("name", "") for i in npcs.values() if isinstance(i, dict) and i.get("location") == scene and i.get("name")
                         and str(i.get("status", "alive") or "alive").strip().lower() in ("alive", "captured")]
        info_a = (npcs.get(a) or {})
        info_b = (npcs.get(b) or {})
        sta = str(info_a.get("status", "alive") or "alive").strip().lower()
        stb = str(info_b.get("status", "alive") or "alive").strip().lower()
        if sta not in ("alive", "captured") or stb not in ("alive", "captured"):
            return None
        name_a = info_a.get("name", a)
        name_b = info_b.get("name", b)
        mutual = mutual_map.get((a, b), False)

        _chat_detail_a = ""
        _ci_a = (npcs.get(a) or {}).get("current_intent")
        if isinstance(_ci_a, dict):
            _t = str(_ci_a.get("target", "") or "").strip()
            _d = str(_ci_a.get("detail", "") or "").strip()
            _chat_detail_a = " | ".join(x for x in (_t, _d) if x)
        _chat_detail_b = ""
        _ci_b = (npcs.get(b) or {}).get("current_intent")
        if isinstance(_ci_b, dict):
            _t = str(_ci_b.get("target", "") or "").strip()
            _d = str(_ci_b.get("detail", "") or "").strip()
            _chat_detail_b = " | ".join(x for x in (_t, _d) if x)

        local_ui = [{"type": "npc_chat_start", "npc_ids": [a, b], "names": [name_a, name_b]}]

        topic = f"（你们在{scene}，自然地搭话。）"

        pool_a = _filter_pool(info_a, npcs, scene, a, avail_scenes, props, player_items)
        pool_b = _filter_pool(info_b, npcs, scene, b, avail_scenes, props, player_items)

        prompt_a = _role_block(info_a, a, npcs, graph, tick, scene, avail_scenes, present_names, props, pool_a, mutual, time_phase, rag_history="", scenes=state.get("scenes"), chat_detail=_chat_detail_a, thread_id=thread_id) + \
            f"\n\n请以{name_a}的身份，对{name_b}说一句话（40-80字）。"
        raw_a, _ = await _npc_talk(prompt_a)
        parsed_a = parse_npc_tags(raw_a)
        content_a = parsed_a["content"]
        intent_a = parsed_a.get("intent")
        km_a = parsed_a.get("state_tags", {}).get("key_memory", []) or []
        edge_a = _parse_edge_tags(raw_a)

        rag_b = ""
        try:
            rag_b = await retrieve_npc_memory(thread_id, b, content_a, top_k=2)
        except Exception as e:
            print(f"[RAG检索失败] {e}")

        prompt_b = _role_block(info_b, b, npcs, graph, tick, scene, avail_scenes, present_names, props, pool_b, mutual, time_phase, rag_history=rag_b, scenes=state.get("scenes"), chat_detail=_chat_detail_b, thread_id=thread_id) + \
            f"\n\n[对方{name_a}刚对你说] {content_a}\n\n请以{name_b}的身份，回一句话（40-80字）。"
        raw_b, _ = await _npc_talk(prompt_b)
        parsed_b = parse_npc_tags(raw_b)
        content_b = parsed_b["content"]
        intent_b = parsed_b.get("intent")
        km_b = parsed_b.get("state_tags", {}).get("key_memory", []) or []
        edge_b = _parse_edge_tags(raw_b)

        transcript = f"{name_a}：{content_a}\n{name_b}：{content_b}"

        local_ui.append({"type": "npc_chat_line", "npc_id": a, "npc_name": name_a, "content": content_a})
        local_ui.append({"type": "npc_chat_line", "npc_id": b, "npc_name": name_b, "content": content_b})
        local_ui.append({"type": "npc_chat_end", "npc_ids": [a, b]})

        entry_a = f"我与{name_b}交流：\n{name_a}：{content_a}\n{name_b}：{content_b}"
        entry_b = f"我与{name_a}交流：\n{name_a}：{content_a}\n{name_b}：{content_b}"

        action_a = []
        action_b = []

        pa = {}
        mem_a = (npcs.get(a) or {}).get("memory") or {"l1": []}
        if not isinstance(mem_a, dict):
            mem_a = {"l1": []}
        l1_a = list(mem_a.get("l1") or [])
        l1_a.append(entry_a)
        if len(l1_a) > 10:
            l1_a = l1_a[-10:]
        pa["memory"] = {"l1": l1_a, "key": _merge_key(mem_a.get("key", ""), km_a)}
        pa["current_intent"] = {
            "kind": str((intent_a or {}).get("kind", "idle")).strip().lower(),
            "target": str((intent_a or {}).get("target", "") or "").strip(),
            "detail": str((intent_a or {}).get("detail", "") or "").strip(),
        }

        pb = {}
        mem_b = (npcs.get(b) or {}).get("memory") or {"l1": []}
        if not isinstance(mem_b, dict):
            mem_b = {"l1": []}
        l1_b = list(mem_b.get("l1") or [])
        l1_b.append(entry_b)
        if len(l1_b) > 10:
            l1_b = l1_b[-10:]
        pb["memory"] = {"l1": l1_b, "key": _merge_key(mem_b.get("key", ""), km_b)}
        pb["current_intent"] = {
            "kind": str((intent_b or {}).get("kind", "idle")).strip().lower(),
            "target": str((intent_b or {}).get("target", "") or "").strip(),
            "detail": str((intent_b or {}).get("detail", "") or "").strip(),
        }

        collected_edges = []
        for holder, tags in ((a, edge_a), (b, edge_b)):
            for attr, target_name, delta_str in tags:
                if attr not in VALID_EDGE_ATTRS:
                    continue
                target_id = _resolve_npc(npcs, target_name)
                if not target_id or target_id == holder:
                    continue
                key1 = f"{holder}->{target_id}"
                rels = graph.get("relationships") or {}
                if key1 not in rels:
                    continue
                try:
                    delta = float(delta_str)
                except (TypeError, ValueError):
                    continue
                collected_edges.append((holder, target_id, attr, delta))

        rag_a_content = f"我与{name_b}交流：\n{name_a}：{content_a}\n{name_b}：{content_b}"
        rag_b_content = f"我与{name_a}交流：\n{name_a}：{content_a}\n{name_b}：{content_b}"
        try:
            write_npc_long_term_memory(thread_id, a, "dialog", rag_a_content, {"scene": scene})
            write_npc_long_term_memory(thread_id, b, "dialog", rag_b_content, {"scene": scene})
            write_world_memory(thread_id, "system", "p2p_dialog", f"{name_a}与{name_b}在{scene}对话：\n{transcript}", {"scene": scene, "tick": tick})
        except Exception as e:
            print(f"[RAG写入失败] {e}")

        return {
            "a": a, "b": b,
            "scene": scene,
            "transcript": transcript,
            "ui_events": local_ui,
            "npcs_patch": {a: pa, b: pb},
            "edge_tags": collected_edges,
        }

    results = await asyncio.gather(*[_run_pair(a, b) for a, b in selected], return_exceptions=True)

    for r in results:
        if r is None or isinstance(r, Exception):
            if isinstance(r, Exception):
                print(f"[p2p _run_pair 异常] {r}")
            continue
        transcripts.append(r["transcript"])
        scene_transcripts.setdefault(r["scene"], []).append(r["transcript"])
        round_intent_ids.update((r["a"], r["b"]))
        ui_events.extend(r["ui_events"])
        for nid, patch in r["npcs_patch"].items():
            if nid in npcs_patch and isinstance(npcs_patch[nid], dict):
                npcs_patch[nid] = {**npcs_patch[nid], **patch}
            else:
                npcs_patch[nid] = dict(patch)
            intent = patch.get("current_intent")
            if isinstance(intent, dict) and intent.get("kind") not in ("idle", "chat"):
                delayed_intents.append({
                    "npc_id": nid,
                    "intent": dict(intent),
                    "scene": str((npcs.get(nid) or {}).get("location") or ""),
                })
        for holder, target_id, attr, delta in r["edge_tags"]:
            social_updates.append(create_update(
                "edge_delta", a=holder, b=target_id, attr=attr, delta=delta,
            ))

    out = {}
    if transcripts:
        out["p2p_transcript"] = "\n---\n".join(transcripts)
        out["p2p_scene_transcripts"] = {
            scene: "\n---\n".join(scene_lines)
            for scene, scene_lines in scene_transcripts.items()
        }
        out["round_activity_scenes"] = list(scene_transcripts)
    if npcs_patch:
        out["npcs"] = npcs_patch
    if delayed_intents:
        out["npc_intents"] = delayed_intents
    if ui_events:
        out["ui_events"] = ui_events
    out["social_graph"] = social_graph
    if round_intent_ids:
        out["round_intent_ids"] = list(round_intent_ids)
    if social_updates:
        out["social_updates"] = social_updates
    out["analysis_counter"] = int(state.get("analysis_counter") or 0) + 1
    out["run_story"] = True
    return out


__all__ = ["p2p_node", "_has_pending_chat"]
