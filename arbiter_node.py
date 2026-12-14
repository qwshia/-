"""意图分发节点：arbiter_node
收集所有 NPC 的 current_intent（id + intent），清空已消费意图，分发给下游节点处理。
不执行具体逻辑，不调用 LLM。

chat 意图不收集、不清空：留给下一轮 round-start 的 p2p_node 消费。
"""
from state import AgentState
from constants import ALL_INTENT_KINDS


async def arbiter_node(state: AgentState) -> dict:
    npcs = state.get("npcs") or {}

    npc_intents = [
        dict(entry)
        for entry in (state.get("npc_intents") or [])
        if isinstance(entry, dict) and isinstance(entry.get("intent"), dict)
    ]
    delayed_ids = {entry.get("npc_id") for entry in npc_intents}
    patches = {}
    produced_ids = set(state.get("round_intent_ids") or [])
    produced_ids.update(nid for nid in delayed_ids if nid)
    activity_scenes = set(state.get("round_activity_scenes") or [])

    private_actors = list(state.get("private_action_actors") or [])

    for nid, info in npcs.items():
        if not isinstance(info, dict):
            continue
        intent = info.get("current_intent")
        if intent is not None:
            produced_ids.add(nid)
        # 标记产出了 edge_delta 的 NPC（私密动作，旁观不可见）
        if isinstance(info, dict) and info.get("_produced_edge_delta"):
            if nid not in private_actors:
                private_actors.append(nid)
        if not isinstance(intent, dict):
            if intent is not None:
                patches[nid] = {"current_intent": None, "_produced_edge_delta": None}
            continue
        if nid in delayed_ids:
            patches[nid] = {"current_intent": None, "_produced_edge_delta": None}
            continue
        kind = str(intent.get("kind", "")).strip().lower()
        source_scene = str(info.get("location") or "")
        # chat 意图：保留到下一轮 p2p round-start，本节点跳过
        if kind == "chat":
            continue
        if kind not in ALL_INTENT_KINDS:
            # 未登记的意图：清空，不收集
            patches[nid] = {"current_intent": None, "_produced_edge_delta": None}
            continue
        if kind == "idle":
            patches[nid] = {"current_intent": None, "_produced_edge_delta": None}
            continue

        if source_scene:
            activity_scenes.add(source_scene)
        npc_intents.append({"npc_id": nid, "intent": intent, "scene": source_scene})
        if kind == "move":
            target_scene = str(intent.get("target") or intent.get("scene") or "").strip()
            if target_scene:
                activity_scenes.add(target_scene)
        patches[nid] = {"current_intent": None, "_produced_edge_delta": None}

    # 确保所有有 current_intent 的 NPC 都被清空（chat 意图保留到下一轮触发 p2p；
    # 但目标无效/不同场景的 chat 意图必须清空，避免残留在 current_intent 中永不消费）
    npcs_map = npcs
    for nid, info in npcs.items():
        if not isinstance(info, dict):
            continue
        ci = info.get("current_intent")
        if not isinstance(ci, dict):
            continue
        kind = str(ci.get("kind", "")).strip().lower()
        if kind == "chat":
            target_raw = str(ci.get("target", "") or "").strip()
            # 校验目标
            tid = None
            if target_raw in npcs_map:
                tid = target_raw
            else:
                for _nid, _info in npcs_map.items():
                    if isinstance(_info, dict) and str(_info.get("name", "") or "").strip() == target_raw:
                        tid = _nid
                        break
            valid = False
            if tid and tid != nid:
                tinfo = npcs_map.get(tid)
                if isinstance(tinfo, dict) and tinfo.get("location") == info.get("location"):
                    tst = str(tinfo.get("status", "alive") or "alive").strip().lower()
                    if tst in ("alive", "captured"):
                        valid = True
            if not valid:
                patches.setdefault(nid, {})["current_intent"] = None
                patches[nid]["_produced_edge_delta"] = None
            continue
        if ci and nid not in patches:
            patches[nid] = {"current_intent": None, "_produced_edge_delta": None}

    out = {}
    if patches:
        out["npcs"] = patches
    out["npc_intents"] = npc_intents if npc_intents else None
    out["round_intent_ids"] = list(produced_ids)
    out["round_activity_scenes"] = list(activity_scenes)
    # 传递私密动作发起者集合（供旁观过滤）
    out["private_action_actors"] = private_actors
    return out