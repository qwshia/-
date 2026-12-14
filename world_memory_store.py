"""世界流程记忆统一写入入口。

所有节点（npc_move_node、npc_item_node、item_node、social_intent_node、
short_plan_node、time_events 等）通过本模块的 write_world_memory 登记
世界级动作：谁做了什么、说了什么、发生了什么客观事件。

与 NPC 个人长期记忆（memory_store）两套独立体系，不互相污染。
不做记忆压缩，全部保存，不丢弃、不截断。

RAG 检索由 query_world_memory 统一提供，供后续线索节点查询世界
最近发生了什么。
"""
import os
import uuid
import threading
from datetime import datetime
from typing import Optional, Dict, Any

from rag_manager import add_script_summary

_WRITE_LOCK = threading.Lock()


def write_world_memory(
    thread_id: str,
    actor: str,
    action_type: str,
    content: str,
    metadata: Optional[Dict[str, Any]] = None,
) -> None:
    """
    统一写入世界流程记忆。

    参数:
        thread_id: 会话 ID
        actor:     行动主体，如 "npc_1" / "player" / "system"
        action_type: 条目类型，如 dialog / action / system_event / state_change 等
        content:    记录内容，由调用节点自行决定，本模块不审查、不筛选
        metadata:   附加元数据，由调用节点自行决定
    """
    meta = dict(metadata or {})
    meta.update({
        "thread_id": thread_id,
        "actor": actor,
        "type": action_type,
        "timestamp": datetime.now().isoformat(),
    })

    # 写入世界流程日志（script_summaries）
    try:
        with _WRITE_LOCK:
            add_script_summary(thread_id, f"{action_type}:{actor}", content)
    except Exception as e:
        print(f"[世界记忆写入失败] actor={actor} type={action_type}: {e}")


async def query_world_memory(thread_id: str, query: str, top_k: int = 5) -> str:
    """
    统一检索世界流程记忆。

    供后续线索节点查询世界最近发生了什么，哪些人说了哪些话。
    """
    from rag_manager import search_script_summary
    return await search_script_summary(query, top_k=top_k)
