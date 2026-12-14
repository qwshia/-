"""状态层：AgentState 定义、npcs 实体库的 Reducer 合并器、checkpoint 加载。

- npcs 用 Annotated[Dict, merge_npc]：多分支（Send 并发 / 多节点）写同一实体库时按
  npc_id 深合并，各 NPC 只改自己的 key，互不覆盖。
- history / clues 用 operator.add 追加合并。
"""
import copy
import operator
from contextlib import asynccontextmanager
from typing import TypedDict, Dict, List, Annotated

from langgraph.checkpoint.memory import MemorySaver

from config import _SQLITE_OK

from social_network import merge_social_graph


def merge_npc(left: dict, right: dict) -> dict:
    """并发写 npcs 时的合并器：按 npc_id 深合并，各 NPC 只改自己的 key，互不覆盖"""
    out = copy.deepcopy(left) if left else {}
    for npc_id, patch in (right or {}).items():
        if not isinstance(patch, dict):
            continue
        if npc_id in out and isinstance(out[npc_id], dict):
            merged = copy.deepcopy(out[npc_id])
            for k, v in patch.items():
                merged[k] = v
            out[npc_id] = merged
        else:
            out[npc_id] = copy.deepcopy(patch)
    return out


def merge_list_union(left, right) -> list:
    out = list(left or [])
    for x in (right or []):
        if x not in out:
            out.append(x)
    return out


def merge_round_list(left, right) -> list:
    """Union values within a round; None explicitly starts a fresh round."""
    if right is None:
        return []
    out = list(left or [])
    for value in right:
        if value not in out:
            out.append(copy.deepcopy(value))
    return out


def merge_props(left, right) -> list:
    """并发写 props 时的合并器：right 为权威快照（支持删除），None 表示不变更。"""
    if right is None:
        return copy.deepcopy(left) if left else []
    if not isinstance(right, list):
        return copy.deepcopy(left) if left else []
    return copy.deepcopy(right)


def merge_player_items(left, right) -> list:
    """并发写 player_items 时的合并器：right 为权威快照（支持删除），None 表示不变更。"""
    if right is None:
        return copy.deepcopy(left) if left else []
    if not isinstance(right, list):
        return copy.deepcopy(left) if left else []
    return copy.deepcopy(right)


class AgentState(TypedDict):
    task: str
    style_profile: dict                            # 前端传入的风格配置：{tone, setting, scale, playability, difficulty}
    backstory: str
    global_truth: str
    truth_leads: List[dict]                         # 真相拼图可达表：[{fact, via}]，后台校验用，不向玩家展示
    ending_goal: str
    endings: List[dict]                             # 结局列表（单结局或多结局）：[{id,condition}]（name/desc由结局节点生成）
    available_scenes: List[str]
    scenes: Dict[str, dict]                         # {场景名: {desc, items:[{name,desc,locked?,lock_mode?,key_name?,bio_holder?}], locked?,lock_mode?,key_name?,bio_holder?}}
    npcs: Annotated[Dict[str, dict], merge_npc]     # 实体库：固定字段 + 动态字段（含 pending_intent），Reducer 合并
    social_graph: Annotated[Dict[str, dict], merge_social_graph]  # 动态社交网络（独立于 npcs），Reducer 深合并
    social_updates: Annotated[List[dict], operator.add]            # 并发节点追加的社交更新指令，social_node 消费
    processed_social_updates: Annotated[List[str], merge_list_union]  # 已消费的更新指令 id
    props: Annotated[List[dict], merge_props]       # 重要物品归属表（全剧统一认知，NPC 不得编造位置），Reducer 合并
    time_start: str                                 # 开局时间档（如"清晨"）
    time_phase: str                                 # 当前时间段；每五个世界回合推进一段
    world_tick: int                                 # 已处理的世界回合数；用于时段推进和事件时间戳
    time_model_version: int                         # 时间状态格式版本；旧存档需重新开始
    timed_events: List[dict]                        # 短期计划生成的事件，deadline_phase 命中时判定
    fired_time_events: List[str]                    # 已判定的短期计划事件 id（防重复）
    contested_items: Annotated[List[dict], merge_round_list]  # 本轮争抢物品记录

    current_scene: str
    player_items: Annotated[List[dict], merge_player_items]  # 玩家背包（Reducer 合并，支持并发争抢）
    player_name: str                                # 玩家名字（前端玩家输入提供，world_genesis 透传）
    player_intent: dict                             # 本轮玩家意图（intent 节点产出：intent_type/command/confidence/clean_msg/source）
    npc_intents: List[dict] | None  # 本轮 NPC 自主意图列表；串行消费节点需要精确替换/删除条目
    last_npc_intents: List[dict]                             # 上一轮被消费的 NPC 意图快照（供 bystander_trigger 等节点扫描，不受 intent_merge 清空影响）
    intent_phase: str                               # 本轮意图消费阶段：active / bystander / fallback
    round_intent_ids: Annotated[List[str], merge_round_list]  # 本轮已经产出意图的 NPC（含 idle、无效与争抢败者）
    round_activity_scenes: Annotated[List[str], merge_round_list]
    player_activity_scenes: Annotated[List[str], merge_round_list]
    p2p_scene_transcripts: Dict[str, str]
    round_npc_locations: Dict[str, str]
    round_history_start: int  # 本轮 history 窗口起点，避免旁观者读取跨轮旧事件
    item_desc_map: Dict[str, str]                   # 道具用途表（导演初始从场景汇总，动态获得由 item_node 补充）
    processed_steals: List[str]                     # 已消费的偷窃指纹（防 item_node 二次执行误偷，指纹=scene::msg::world_tick）
    analysis_counter: int                           # 判定官节奏计数（仅对话轮递增，指令不计数）
    last_clue_idx: int                              # 上次线索分析时 history 的长度（窗口起点）
    player_revealed_clues: Annotated[List[str], operator.add]
    secrets_revealed: Annotated[List[dict], operator.add]   # 已透露的秘密：[{npc, fact}]（套话机制，防重复透露）
    game_over: bool
    ending_used: bool
    steal_attempts: Dict[str, int]                  # 偷窃次数记录（保底用）
    ui_events: Annotated[List[dict], operator.add]  # UI 事件总线（给物品/移动/换装/获得物品等物理交互事件，reducer 追加）
    npc_private_items: Dict[str, list]              # NPC 私有物品表（固定，NPC 验证用）

    user_msg: str
    active_targets: List[str]                       # 本轮要唤醒的 npc id（record_input 计算）
    npc_id: str                                     # Send 分支参数（当前唤醒的 npc）
    history: Annotated[List[dict], operator.add]

    p2p_transcript: str                             # 本轮 NPC 间交谈全文
    run_story: bool                                 # 本轮是否触发线索提取
    last_player_action: dict                        # 玩家上一轮的物理动作（如：{"action": "investigate", "target": "急救箱", "scene": "书房"}）
    opened_scenes: Annotated[List[str], merge_list_union]  # 已打开的门禁场景
    private_action_actors: Annotated[List[str], merge_round_list]  # 本轮产出了私密关系变化的 NPC
    bystander_triggered: bool  # 本轮旁观触发是否已执行（防级联）



@asynccontextmanager
async def load_checkpointer(db_path: str):
    """SQLite 官方 checkpoint（可用时）；不可用回退内存。yield (saver, 类型)"""
    if _SQLITE_OK:
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
        async with AsyncSqliteSaver.from_conn_string(db_path) as saver:
            yield saver, "sqlite"
    else:
        yield MemorySaver(), "memory"
