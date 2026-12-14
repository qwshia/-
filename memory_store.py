"""NPC 长期记忆统一写入入口（L2）+ 剧本流程全局日志。

所有节点（npc_worker、p2p_node、short_plan_node、item_node、action_node 等）
通过本模块的 write_npc_long_term_memory 写入 NPC 个人长期记忆，并同步
落入剧本流程全局日志。不做记忆压缩，全部保存，不丢弃、不截断。

RAG 检索由 rag_manager.retrieve_npc_memory 统一提供，本模块只负责写入。
"""
import threading
from datetime import datetime
from typing import Optional, Dict, Any

from rag_manager import add_npc_dialog, add_script_summary

_WRITE_LOCK = threading.Lock()


def write_npc_long_term_memory(
    thread_id: str,
    npc_id: str,
    entry_type: str,
    content: str,
    metadata: Optional[Dict[str, Any]] = None,
) -> None:
    meta = dict(metadata or {})
    meta.update({
        "thread_id": thread_id,
        "npc_id": npc_id,
        "type": entry_type,
        "timestamp": datetime.now().isoformat(),
    })

    try:
        with _WRITE_LOCK:
            add_npc_dialog(thread_id, npc_id, content, meta)
    except Exception as e:
        print(f"[NPC长期记忆写入失败] npc_id={npc_id} type={entry_type}: {e}")

    try:
        with _WRITE_LOCK:
            log_content = f"[{npc_id}] {content}"
            add_script_summary(thread_id, f"{entry_type}:{npc_id}", log_content)
    except Exception as e:
        print(f"[剧本流程日志写入失败] npc_id={npc_id} type={entry_type}: {e}")
