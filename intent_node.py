"""意图识别节点：@N 单人对话 → player_intent。规则优先，未命中时调用小模型做语义兜底。"""
import json
import re

from state import AgentState
from utils import _get_item_names

from parsing import (
    _parse_attire_change,
    _parse_item_request,
    _parse_npc_move,
    _parse_player_give,
)


def _strip_target_prefix(msg: str) -> str:
    return re.sub(r"^\s*@(?:子|npc_)?\d+\s*", "", msg or "").strip()


def _npc_name(npcs: dict, npc_id: str) -> str:
    return (npcs.get(npc_id) or {}).get("name", npc_id)


def _npc_item_names(props: list, target_name: str) -> list:
    return [
        p.get("name") for p in (props or [])
        if isinstance(p, dict) and p.get("holder") == target_name and p.get("name")
    ]


def _npc_attire_items(attire_raw) -> list:
    if isinstance(attire_raw, list):
        return [str(x).strip() for x in attire_raw if str(x).strip() and str(x).strip() != "无"]
    if isinstance(attire_raw, dict):
        return [str(v).strip() for v in attire_raw.values() if str(v).strip() and str(v).strip() != "无"]
    if isinstance(attire_raw, str) and attire_raw.strip():
        return [attire_raw.strip()]
    return []


def _build_command(clean_msg: str, target, available_scenes, npc_items, attire_items, player_items=None) -> dict | None:
    if not isinstance(target, str) or not target.strip():
        return None
    target = target.strip()
    if target in available_scenes:
        return {"type": "move", "item": None, "scene": target}
    if target in (npc_items or []):
        return {"type": "give", "item": [target], "scene": None}
    if target in (player_items or []):
        return {"type": "take", "item": [target], "scene": None}
    if target in (attire_items or []) or any(w in clean_msg for w in ("穿", "脱", "戴上", "脱掉", "脱下")):
        if any(w in clean_msg for w in ("脱", "脱掉", "脱下", "拿下", "卸下", "除下")):
            return {"type": "take_off", "item": [target], "scene": None}
        return {"type": "put_on", "item": [target], "scene": None}
    return None


def _extract_json(text: str) -> dict:
    if not text:
        return {}
    text = text.strip()
    try:
        return json.loads(text)
    except Exception:
        pass
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return {}
    try:
        return json.loads(m.group(0))
    except Exception:
        return {}


async def _llm_classify(state: AgentState, clean_msg: str, npc_id: str, npcs: dict, props: list, available_scenes: list, player_items: list = None) -> dict:
    target_name = _npc_name(npcs, npc_id)
    npc_items = _npc_item_names(props, target_name)
    attire_items = _npc_attire_items((npcs.get(npc_id) or {}).get("attire", {}))
    player_items = [str(x).strip() for x in (player_items or []) if x]

    prompt = (
        "你是意图分类器。只输出 JSON,不要解释.\n"
        "允许的 intent_type: chat, command, mixed.\n"
        "command 仅限四类:NPC给玩家物品,玩家给NPC物品,NPC移动,NPC换装.\n"
        "target 必须从给定候选中原样选择;禁止子串,模糊,代词猜测.\n"
        "target 只能是 available_scenes / npc_items / npc_attire_items / player_items 中的一个完整字符串;无法精确匹配时 target=null.\n"
        "如果一句话同时包含情绪/闲聊与可执行指令,输出 mixed,且 target 必须指向该可执行对象.\n"
        "若无法形成可执行命令,不要输出 command/mixed,输出 chat.\n"
        f"npc_id: {npc_id}\n"
        f"available_scenes: {json.dumps(available_scenes, ensure_ascii=False)}\n"
        f"npc_items: {json.dumps(npc_items, ensure_ascii=False)}\n"
        f"npc_attire_items: {json.dumps(attire_items, ensure_ascii=False)}\n"
        f"player_items: {json.dumps(player_items, ensure_ascii=False)}\n"
        f"player_message: {clean_msg}\n"
        '输出格式: {"intent_type":"chat|command|mixed","target":...}'
    )

    try:
        from config import judge_llm
        from langchain_core.messages import HumanMessage
        resp = await judge_llm.ainvoke([HumanMessage(content=prompt)])
        text = resp.content if hasattr(resp, "content") else str(resp)
    except Exception:
        return {}

    data = _extract_json(text if isinstance(text, str) else str(text))
    if not isinstance(data, dict):
        return {}
    intent_type = data.get("intent_type")
    if intent_type not in ("chat", "command", "mixed"):
        return {}
    target = data.get("target")
    if target is not None and not isinstance(target, str):
        target = None
    if target is not None:
        target = target.strip() or None

    if intent_type in ("command", "mixed"):
        candidates = set(available_scenes or []) | set(npc_items or []) | set(attire_items or []) | set(player_items or [])
        if target is not None and target not in candidates:
            target = None
        cmd = _build_command(clean_msg, target, available_scenes, npc_items, attire_items, player_items)
        if intent_type == "command" and cmd is None:
            return {"intent_type": "chat", "target": None, "source": "llm_invalid"}
        if intent_type == "mixed" and cmd is None:
            return {"intent_type": "chat", "target": None, "source": "llm_invalid"}
        return {"intent_type": intent_type, "target": target, "command": cmd, "source": "llm"}
    return {"intent_type": "chat", "target": None, "source": "llm"}


async def intent_engine(state: AgentState) -> dict:
    user_msg = state.get("user_msg", "")
    npcs = state.get("npcs") or {}
    player_items = _get_item_names(state.get("player_items") or [])
    available_scenes = state.get("available_scenes") or []
    props = state.get("props") or []
    active_targets = state.get("active_targets") or []

    clean_msg = _strip_target_prefix(user_msg)

    if len(active_targets) != 1:
        return {"player_intent": {
            "intent_type": "chat", "command": None,
            "clean_msg": clean_msg, "source": "fallback",
        }}

    target_id = active_targets[0]
    target_name = _npc_name(npcs, target_id)

    if "在哪" in (clean_msg or "") or "哪里" in (clean_msg or ""):
        return {"player_intent": {
            "intent_type": "chat", "command": None,
            "clean_msg": clean_msg, "source": "question_block",
        }}

    # 规则层
    give_to_npc = _parse_player_give(clean_msg, player_items)
    attire = _parse_attire_change(clean_msg)
    item = _parse_item_request(clean_msg, props, target_name)
    move = _parse_npc_move(clean_msg, available_scenes) if any(w in clean_msg for w in ("去", "前往", "走到", "移动到")) else None

    if give_to_npc:
        return {"player_intent": {
            "intent_type": "command",
            "command": {"type": "take", "item": [give_to_npc], "scene": None},
            "clean_msg": clean_msg, "source": "rule",
        }}
    if attire:
        action, it = attire
        ctype = "take_off" if action == "take_off" else "put_on"
        return {"player_intent": {
            "intent_type": "command",
            "command": {"type": ctype, "item": [it], "scene": None},
            "clean_msg": clean_msg, "source": "rule",
        }}
    if item:
        npc_items = _npc_item_names(props, target_name)
        if item not in (set(player_items) | set(npc_items)):
            return {"player_intent": {
                "intent_type": "chat", "command": None,
                "clean_msg": clean_msg, "source": "whitelist_block",
            }}
        # item 由 _parse_item_request 返回，通常为 NPC 持有物品 -> give
        if item in set(player_items) and item not in set(npc_items):
            ctype = "take"
        else:
            ctype = "give"
        return {"player_intent": {
            "intent_type": "command",
            "command": {"type": ctype, "item": [item], "scene": None},
            "clean_msg": clean_msg, "source": "rule",
        }}
    if move:
        return {"player_intent": {
            "intent_type": "command",
            "command": {"type": "move", "item": None, "scene": move},
            "clean_msg": clean_msg, "source": "rule",
        }}

    # 规则未命中 → 小模型语义兜底
    llm_result = await _llm_classify(state, clean_msg, target_id, npcs, props, available_scenes, player_items)
    if llm_result:
        if llm_result.get("intent_type") == "mixed":
            return {"player_intent": {
                "intent_type": "mixed",
                "command": llm_result.get("command"),
                "clean_msg": clean_msg,
                "source": llm_result.get("source", "llm"),
            }}
        if llm_result.get("intent_type") == "command":
            return {"player_intent": {
                "intent_type": "command",
                "command": llm_result.get("command"),
                "clean_msg": clean_msg,
                "source": llm_result.get("source", "llm"),
            }}
        return {"player_intent": {
            "intent_type": "chat", "command": None,
            "clean_msg": clean_msg, "source": llm_result.get("source", "llm"),
        }}

    return {"player_intent": {
        "intent_type": "chat", "command": None,
        "clean_msg": clean_msg, "source": "rule_miss",
    }}
