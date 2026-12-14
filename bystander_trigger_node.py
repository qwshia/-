"""旁观触发节点：bystander_trigger_node

位置：intent_merge_node 之后，time_node 之前。
职责：
- 扫描本轮场景内是否发生过任何活动（玩家对话 / NPC 台词 / NPC 间对话 / 物品争抢 / 意图）。
- 在对应场景唤醒非发起者、非私密动作发起者的在场 NPC 作为旁观者。
- 过滤：单人场景、发起者本人、私密动作发起者、本轮已作为主目标发言的 NPC。
- 把本轮场景内全部上下文（history / p2p_transcript / contested_items 等）传给旁观者。
"""
from langgraph.types import Send, Command

from state import AgentState


def bystander_trigger_node(state: AgentState):
    # 防止同一轮重复触发
    if state.get("bystander_triggered"):
        return Command(goto="fallback_node", update={"intent_phase": "bystander"})
    npcs = state.get("npcs") or {}
    private_actors = set(state.get("private_action_actors") or [])
    intent_actors = set(state.get("round_intent_ids") or [])
    history = state.get("history") or []
    history_start = max(0, int(state.get("round_history_start") or 0))
    round_history = history[history_start:]
    player_scenes = set(state.get("player_activity_scenes") or [])
    activity_scenes = set(state.get("round_activity_scenes") or [])
    if str(state.get("user_msg", "") or "").strip():
        activity_scenes.add(str(state.get("current_scene") or ""))
    last_action = state.get("last_player_action") or {}
    if isinstance(last_action, dict):
        if last_action.get("scene"):
            activity_scenes.add(str(last_action["scene"]))
        if last_action.get("action") == "move" and last_action.get("target"):
            activity_scenes.add(str(last_action["target"]))
    contested_items = state.get("contested_items") or []
    activity_scenes.update(
        str(item.get("scene") or "")
        for item in contested_items
        if isinstance(item, dict) and item.get("scene")
    )
    scene_transcripts = state.get("p2p_scene_transcripts") or {}
    activity_scenes.update(scene_transcripts.keys())
    last_intents = state.get("last_npc_intents") or []
    activity_scenes.update(
        str(entry.get("scene") or "")
        for entry in last_intents
        if isinstance(entry, dict) and entry.get("scene")
    )
    activity_scenes.discard("")
    npc_locations = state.get("round_npc_locations") or {}
    sends = []
    sent_ids = set()
    for scene in sorted(activity_scenes):
        present = [
            nid for nid, info in npcs.items()
            if isinstance(info, dict) and info.get("location") == scene
            and str(info.get("status", "alive") or "alive").strip().lower() in ("alive", "captured")
        ]
        if len(present) <= 1:
            continue

        scene_history = []
        for entry in round_history:
            if not isinstance(entry, dict):
                continue
            speaker = str(entry.get("speaker") or "")
            if speaker in npcs:
                # NPC 台词：按该 NPC 本轮开始时所在场景归属，玩家不在场也要保留
                speaker_scene = npc_locations.get(speaker, (npcs.get(speaker) or {}).get("location"))
                if speaker_scene == scene:
                    scene_history.append(entry)
            elif speaker in ("user", "system"):
                # 玩家输入/系统反馈只发生在玩家活动场景，其他场景不得误纳入
                if scene in player_scenes:
                    scene_history.append(entry)
            elif scene in player_scenes:
                scene_history.append(entry)
        scene_intents = [
            entry for entry in last_intents
            if isinstance(entry, dict) and (
                entry.get("scene") == scene
                or (
                    isinstance(entry.get("intent"), dict)
                    and str(entry["intent"].get("kind", "")).strip().lower() == "move"
                    and str(entry["intent"].get("target") or entry["intent"].get("scene") or "").strip() == scene
                )
            )
        ]
        scene_contested = [
            item for item in contested_items
            if isinstance(item, dict) and item.get("scene") == scene
        ]
        scene_transcript = str(scene_transcripts.get(scene, "") or "")
        scene_user_msg = state.get("user_msg", "") if scene in player_scenes else ""
        scene_action = None
        if isinstance(last_action, dict) and (
            last_action.get("scene") == scene
            or (last_action.get("action") == "move" and last_action.get("target") == scene)
        ):
            scene_action = last_action
        if not (scene_history or scene_intents or scene_contested or scene_transcript or scene_user_msg or scene_action):
            continue

        active_targets = set(state.get("active_targets") or []) if scene in player_scenes else set()
        snapshot = {
            "npcs": npcs,
            "current_scene": scene,
            "history": scene_history,
            "round_history_start": history_start,
            "user_msg": scene_user_msg,
            "global_truth": state.get("global_truth", ""),
            "player_revealed_clues": state.get("player_revealed_clues", []),
            "player_items": state.get("player_items", []),
            "social_graph": state.get("social_graph", {}),
            "available_scenes": state.get("available_scenes", []),
            "time_phase": state.get("time_phase", ""),
            "time_start": state.get("time_start", ""),
            "world_tick": state.get("world_tick", 0),
            "props": state.get("props", []),
            "scenes": state.get("scenes", {}),
            "player_intent": state.get("player_intent") or {} if scene in player_scenes else {},
            "player_name": state.get("player_name", ""),
            "item_desc_map": state.get("item_desc_map", {}),
            "p2p_transcript": scene_transcript,
            "opened_scenes": state.get("opened_scenes", []),
            "analysis_counter": state.get("analysis_counter", 0),
            "last_clue_idx": state.get("last_clue_idx", 0),
            "private_action_actors": list(private_actors),
            "round_intent_ids": list(intent_actors),
            "bystander_triggered": True,
            "last_player_action": scene_action,
            "contested_items": scene_contested,
            "npc_intents": scene_intents,
        }
        for nid in present:
            if nid in sent_ids or nid in private_actors or nid in active_targets or nid in intent_actors:
                continue
            sends.append(Send("bystander_worker", {"npc_id": nid, **snapshot}))
            sent_ids.add(nid)

    if not sends:
        return Command(
            goto="fallback_node",
            update={"bystander_triggered": True, "intent_phase": "bystander"},
        )
    return Command(
        goto=sends,
        update={"bystander_triggered": True, "intent_phase": "bystander"},
    )
