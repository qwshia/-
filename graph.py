"""多智能体互动叙事游戏 · 构图入口。

回合链路：round_start → (可选 p2p_node) → player_turn_start → 玩家输入/主动 NPC
→ 意图消费 → bystander_trigger/worker → 意图消费 → fallback → 意图消费
→ time_node → social_node → story_keeper。
"""
from langgraph.graph import StateGraph, START, END
from langgraph.checkpoint.memory import MemorySaver

from state import AgentState, load_checkpointer
from world_memory_store import write_world_memory
from world import world_genesis
from npc_genesis import npc_genesis
from social_genesis import social_genesis
from social_node import social_node
from social_intent_node import social_intent_node
from input_node import record_input, fan_out
from bystander_trigger_node import bystander_trigger_node
from bystander_node import bystander_worker
from fallback_node import fallback_node
from short_plan_node import short_plan_node
from npc_node import npc_worker
from arbiter_node import arbiter_node
from npc_move_node import npc_move_node
from npc_item_node import npc_item_node
from npc_attire_node import npc_attire_node
from intent_merge_node import intent_merge_node
from contest_node import contest_node
from scene_transfer_node import scene_transfer_node
from intent_node import intent_engine
from player_action_node import action_engine, item_node, is_steal_cmd
from story_node import story_keeper
from p2p_node import p2p_node, _has_pending_chat
from hint_node import hint_node
from ending_node import judge_ending
from utils import phase_display
from constants import ACTIONS_PER_TIME_PHASE
from time_events import apply_time_events

__all__ = ["build_graph", "load_checkpointer", "AgentState"]


# 入口路由：根据输入类型分发到对应节点
def route_next(state: AgentState):
    msg = state.get("user_msg", "")
    if not state.get("npcs"):
        return "world_genesis"
    # ! 指令
    if msg.lstrip().startswith("!"):
        _m = msg.lstrip().lstrip("!").strip().lower()
        if _m == "提示" or _m.startswith("提示"):
            return "hint_node"
        if _m.startswith("结局是"):
            return "judge_ending"
    # round-start: 有延迟 chat 意图时先跑 p2p_node
    npcs = state.get("npcs") or {}
    if _has_pending_chat(npcs):
        return "p2p_node"
    return "player_turn_start"


def _route_after_player_turn(state: AgentState):
    msg = state.get("user_msg", "")
    if msg.lstrip().startswith("!"):
        _m = msg.lstrip().lstrip("!").strip().lower()
        if _m.startswith(("调查", "打开", "去")):
            return "action_engine"
    if is_steal_cmd(msg):
        return "item_node"
    return "record_input"


def _round_start_node(state: AgentState) -> dict:
    """Clear transient round state without touching delayed chat intents."""
    if state.get("npcs") and state.get("time_model_version") != 2:
        raise RuntimeError("该存档使用旧时间机制，无法按新规则继续；请新建世界。")
    return {
        "npc_intents": None,
        "round_intent_ids": None,
        "private_action_actors": None,
        "contested_items": None,
        "active_targets": [],
        "player_intent": {},
        "last_player_action": None,
        "p2p_transcript": "",
        "p2p_scene_transcripts": {},
        "round_activity_scenes": None,
        "player_activity_scenes": None,
        "round_npc_locations": {
            nid: str(info.get("location") or "")
            for nid, info in (state.get("npcs") or {}).items()
            if isinstance(info, dict)
        },
        "bystander_triggered": False,
        "intent_phase": "active",
        "round_history_start": len(state.get("history") or []),
    }


def _player_turn_start_node(state: AgentState, config=None) -> dict:
    """Advance the world clock once for this non-meta player turn."""
    world_tick = int(state.get("world_tick") or 0) + 1
    time_start = state.get("time_start") or "清晨"
    time_phase = phase_display(time_start, world_tick // ACTIONS_PER_TIME_PHASE)
    # mood.since_tick 计数器：每世界步 +1
    npcs = state.get("npcs") or {}
    npc_patch = {}
    for nid, info in npcs.items():
        if not isinstance(info, dict):
            continue
        mood = info.get("mood")
        if isinstance(mood, dict):
            npc_patch[nid] = {"mood": {**mood, "since_tick": int(mood.get("since_tick", 0) or 0) + 1}}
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
            npc_locations = ", ".join(f"{(info or {}).get('name', nid)}@{(info or {}).get('location', '')}" for nid, info in npcs.items() if isinstance(info, dict))
            write_world_memory(
                thread_id, "system", "round_start",
                f"第{world_tick}轮开始：时间={time_phase}；NPC位置：{npc_locations}",
                {"tick": world_tick, "time_phase": time_phase}
            )
        except Exception:
            pass
    out = {"world_tick": world_tick, "time_phase": time_phase}
    if npc_patch:
        out["npcs"] = npc_patch
    return out


async def time_node(state: AgentState, config=None) -> dict:
    """在当前时段检查到期短期计划，不推进世界时间。"""
    thread_id = ""
    if isinstance(config, dict):
        thread_id = config.get("configurable", {}).get("thread_id", "")
    else:
        try:
            thread_id = getattr(config, "configurable", {}).get("thread_id", "")
        except Exception:
            thread_id = ""

    out = apply_time_events(state, thread_id=thread_id)
    out["bystander_triggered"] = False
    return out


def _route_after_world(state: AgentState):
    return "npc_genesis"


def _route_after_npc_genesis(state: AgentState):
    npcs = state.get("npcs") or {}
    if len(npcs) <= 1:
        return "social_node"
    return "social_genesis"


def _route_intent_engine(state: AgentState):
    npcs = state.get("npcs") or {}
    scene = state.get("current_scene", "")
    present = [nid for nid, info in npcs.items() if isinstance(info, dict) and info.get("location") == scene]
    if len(present) > 1:
        return fan_out(state)
    return "npc_worker" if state.get("active_targets") else "arbiter_node"


def _route_after_intent_merge(state: AgentState):
    phase = state.get("intent_phase")
    routes = {
        "active": "bystander_trigger",
        "bystander": "fallback_node",
        "fallback": "time_node",
    }
    if phase not in routes:
        raise ValueError(f"Unknown intent phase after merge: {phase!r}")
    return routes[phase]


def build_graph(checkpointer=None):
    g = StateGraph(AgentState)
    g.add_node("world_genesis", world_genesis)
    g.add_node("npc_genesis", npc_genesis)
    g.add_node("social_genesis", social_genesis)
    g.add_node("social_node", social_node)
    g.add_node("social_intent_node", social_intent_node)
    g.add_node("short_plan_node", short_plan_node)
    g.add_node("record_input", record_input)
    g.add_node("round_start", _round_start_node)
    g.add_node("player_turn_start", _player_turn_start_node)
    g.add_node("bystander_trigger", bystander_trigger_node)
    g.add_node("bystander_worker", bystander_worker)
    g.add_node("fallback_node", fallback_node)
    g.add_node("intent_engine", intent_engine)
    g.add_node("npc_worker", npc_worker)
    g.add_node("arbiter_node", arbiter_node)
    g.add_node("npc_move_node", npc_move_node)
    g.add_node("npc_item_node", npc_item_node)
    g.add_node("npc_attire_node", npc_attire_node)
    g.add_node("intent_merge_node", intent_merge_node)
    g.add_node("contest_node", contest_node)
    g.add_node("scene_transfer_node", scene_transfer_node)
    g.add_node("action_engine", action_engine)
    g.add_node("item_node", item_node)
    g.add_node("story_keeper", story_keeper)
    g.add_node("p2p_node", p2p_node)
    g.add_node("time_node", time_node)
    g.add_node("hint_node", hint_node)
    g.add_node("judge_ending", judge_ending)

    g.add_edge(START, "round_start")
    g.add_conditional_edges(
        "round_start", route_next,
        {
            "world_genesis": "world_genesis",
            "hint_node": "hint_node",
            "judge_ending": "judge_ending",
            "p2p_node": "p2p_node",
            "player_turn_start": "player_turn_start",
        },
    )

    g.add_conditional_edges(
        "world_genesis",
        _route_after_world,
        {
            "npc_genesis": "npc_genesis",
        },
    )
    g.add_conditional_edges(
        "npc_genesis",
        _route_after_npc_genesis,
        {
            "social_genesis": "social_genesis",
            "social_node": "social_node",
        },
    )
    g.add_edge("social_genesis", "social_node")

    g.add_conditional_edges(
        "player_turn_start",
        _route_after_player_turn,
        {
            "record_input": "record_input",
            "action_engine": "action_engine",
            "item_node": "item_node",
        },
    )
    g.add_conditional_edges(
        "record_input",
        lambda s: "intent_engine" if (s.get("active_targets") or []) else "arbiter_node",
        {"intent_engine": "intent_engine", "arbiter_node": "arbiter_node"},
    )
    g.add_conditional_edges(
        "intent_engine",
        _route_intent_engine,
        {"npc_worker": "npc_worker", "arbiter_node": "arbiter_node"},
    )
    g.add_edge("npc_worker", "arbiter_node")
    g.add_edge("arbiter_node", "contest_node")
    g.add_edge("contest_node", "scene_transfer_node")
    g.add_edge("scene_transfer_node", "npc_move_node")
    g.add_edge("npc_move_node", "npc_item_node")
    g.add_edge("npc_item_node", "npc_attire_node")
    g.add_edge("npc_item_node", "social_intent_node")
    g.add_edge("npc_item_node", "short_plan_node")
    g.add_edge(["npc_attire_node", "social_intent_node", "short_plan_node"], "intent_merge_node")
    g.add_conditional_edges(
        "intent_merge_node",
        _route_after_intent_merge,
        {
            "bystander_trigger": "bystander_trigger",
            "fallback_node": "fallback_node",
            "time_node": "time_node",
        },
    )
    g.add_edge("bystander_worker", "arbiter_node")
    g.add_edge("fallback_node", "arbiter_node")
    g.add_edge("action_engine", "item_node")
    g.add_edge("item_node", "arbiter_node")
    g.add_edge("time_node", "social_node")
    g.add_edge("social_node", "story_keeper")
    g.add_edge("story_keeper", END)
    g.add_edge("p2p_node", "player_turn_start")
    g.add_edge("judge_ending", END)
    g.add_edge("hint_node", END)

    return g.compile(checkpointer=checkpointer or MemorySaver())
