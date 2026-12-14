"""输入记录与动态唤醒节点：record_input（在场判定 + 目标解析）+ fan_out（唤醒主动 NPC）。

- record_input：判断在场 NPC，解析 @数字/@npc_N（统一按编号，不支持名字）；目标不在场或无人时给出系统反馈。
- fan_out：本版本 LangGraph 中 Send 分支的 state = payload（不会自动带上父状态），
  因此把 npc_worker 需要的字段全部快照进 payload，返回时再经 reducer 合并回父状态。
"""
from langgraph.types import Send

from state import AgentState
from utils import resolve_target


from world_memory_store import write_world_memory

def record_input(state: AgentState, config=None) -> dict:
    msg = state.get("user_msg", "")
    npcs = state.get("npcs") or {}
    scene = state.get("current_scene", "未知")
    thread_id = ""
    if isinstance(config, dict):
        thread_id = (config.get("configurable") or {}).get("thread_id", "")
    else:
        try:
            thread_id = getattr(getattr(config, "configurable", None), "thread_id", "") or ""
        except Exception:
            thread_id = ""
    if thread_id:
        try:
            write_world_memory(thread_id, "player", "input", f"玩家在{scene}输入：{msg}", {"scene": scene, "tick": int(state.get("world_tick") or 0)})
        except Exception:
            pass
    present = [nid for nid, info in npcs.items() if info.get("location") == scene]

    counter = int(state.get("analysis_counter") or 0)

    tid = resolve_target(msg, npcs)
    if tid and tid not in present:
        info = npcs.get(tid, {})
        return {
            "history": [{"speaker": "system", "content": f"【系统】{info.get('name', tid)} 不在这里（当前在 {scene}）。"}],
            "active_targets": [],
            "analysis_counter": counter,
            "bystander_triggered": False,
            "private_action_actors": [],
            "round_activity_scenes": [scene],
            "player_activity_scenes": [scene],
        }
    targets = [tid] if tid else []
    target_tag = tid or "全部"

    if not targets:
        return {
            "history": [{"speaker": "user", "target": target_tag, "content": msg},
                        {"speaker": "system", "content": f"【系统】{scene} 里没有其他人。"}],
            "active_targets": [],
            "analysis_counter": counter,
            "bystander_triggered": False,
            "private_action_actors": [],
            "round_activity_scenes": [scene],
            "player_activity_scenes": [scene],
        }
    return {
        "history": [{"speaker": "user", "target": target_tag, "content": msg}],
        "active_targets": targets,
        "npc_id": targets[0] if targets else "",
        "analysis_counter": counter + 1,
        "run_story": True,
        "bystander_triggered": False,
        "private_action_actors": [],
        "round_activity_scenes": [scene],
        "player_activity_scenes": [scene],
    }


def fan_out(state: AgentState):
    """动态并发：只唤醒玩家本轮明确指定的主动 NPC。"""
    targets = state.get("active_targets") or []
    scene = state.get("current_scene", "")
    npcs = state.get("npcs") or {}
    
    # 找出所有在当前场景的 NPC
    present = [nid for nid, info in npcs.items() if info.get("location") == scene]
    
    # 如果场上一个人都没有，直接收尾
    if not present:
        return "arbiter_node"

    targets = [nid for nid in targets if nid in present]
    if not targets:
        return "arbiter_node"

    history_start = max(0, int(state.get("round_history_start") or 0))
    round_history = (state.get("history") or [])[history_start:]
    scene_transcripts = state.get("p2p_scene_transcripts") or {}

    snapshot = {
        "npcs": state.get("npcs"),
        "current_scene": state.get("current_scene"),
        "history": round_history,
        "user_msg": state.get("user_msg", ""),
        "global_truth": state.get("global_truth", ""),
        "player_revealed_clues": state.get("player_revealed_clues", []),
        "secrets_revealed": state.get("secrets_revealed", []),
        "player_items": state.get("player_items", []),
        "npc_private_items": state.get("npc_private_items", {}),
        "social_graph": state.get("social_graph", {}),
        "available_scenes": state.get("available_scenes", []),
        "time_phase": state.get("time_phase", ""),
        "time_start": state.get("time_start", ""),
        "world_tick": state.get("world_tick", 0),
        "props": state.get("props", []),
        "scenes": state.get("scenes", {}),
        "player_intent": state.get("player_intent") or {},
        "player_name": state.get("player_name", ""),
        "style_profile": state.get("style_profile", {}),
        "item_desc_map": state.get("item_desc_map", {}),
        "p2p_transcript": scene_transcripts.get(scene, ""),
        "opened_scenes": state.get("opened_scenes", []),
        "analysis_counter": state.get("analysis_counter", 0),
        "last_clue_idx": state.get("last_clue_idx", 0),
        "round_history_start": history_start,
        "round_intent_ids": state.get("round_intent_ids", []),
        "round_activity_scenes": state.get("round_activity_scenes", []),
        "player_activity_scenes": state.get("player_activity_scenes", []),
        "bystander_triggered": state.get("bystander_triggered", False),
        "private_action_actors": list(state.get("private_action_actors") or []),
    }
    
    sends = []
    for nid in targets:
        sends.append(Send("npc_worker", {"npc_id": nid, **snapshot}))

    return sends
