"""工具层：JSON 解析、NPC 目标解析、广播判定、时间档位等纯函数。"""

import re

import json

from typing import List


from state import AgentState


from constants import VALID_TIME_PHASES as TIME_PHASES


def time_index(phase: str) -> int:

    """时间档在序列中的下标；未知档位按序列中最接近者折算"""

    if phase in TIME_PHASES:

        return TIME_PHASES.index(phase)

    for i, p in enumerate(TIME_PHASES):

        if p in (phase or ""):

            return i

    return 0


def phase_display(start: str, progress: float) -> str:

    """按已流逝档数 progress 折算当前显示档位（环形；加 epsilon 防浮点取整回退）"""

    n = len(TIME_PHASES)

    pos = (time_index(start) + int(progress + 1e-9)) % n

    return TIME_PHASES[pos]


def _parse_json(text) -> dict:
    def _unwrap_blocks(obj):
        if isinstance(obj, list):
            parts = []
            for part in obj:
                if isinstance(part, dict) and part.get("type") == "text":
                    parts.append(part.get("text", ""))
                elif isinstance(part, str):
                    parts.append(part)
            if parts:
                return "".join(parts)
        return None

    # 1) 字符串形式的 block 数组：先 json.loads 再解包
    if isinstance(text, str):
        s = text.strip()
        try:
            maybe = json.loads(s)
            unwrapped = _unwrap_blocks(maybe)
            if unwrapped is not None:
                text = unwrapped
        except Exception:
            pass
    # 2) 真 list 形式的 block 数组
    elif isinstance(text, list):
        unwrapped = _unwrap_blocks(text)
        if unwrapped is not None:
            text = unwrapped
    elif not isinstance(text, str):
        text = str(text)

    if not isinstance(text, str):
        text = str(text)

    # 3) 剥离 think 标签与代码围栏
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE)
    try:
        t = text.strip()
        t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t).strip()
        result = json.loads(t)
        if isinstance(result, dict):
            return result
        # 4) 解析结果仍是 block 列表 → 递归解包
        if isinstance(result, list):
            unwrapped = _unwrap_blocks(result)
            if unwrapped is not None:
                inner = _parse_json(unwrapped)
                if isinstance(inner, dict):
                    return inner
    except Exception:
        pass

    # 5) 兜底：从文本中搜索第一个完整 JSON 对象
    decoder = json.JSONDecoder()
    idx = text.find("{")
    while idx != -1:
        try:
            obj, _ = decoder.raw_decode(text[idx:])
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
        idx = text.find("{", idx + 1)
    return {}


def _npc_display(state: AgentState, npc_id: str) -> str:

    info = (state.get("npcs") or {}).get(npc_id, {})

    return info.get("name") or npc_id


def resolve_target(msg: str, npcs: dict) -> str | None:

    """解析 @数字 / @npc_N / @子N → npc_id；不支持按名字引用（统一用编号）"""

    m = re.search(r"@(?:子|npc_)?(\d+)", msg)

    if m:

        return f"npc_{m.group(1)}"

    return None


def _format_attire(attire) -> str:
    if isinstance(attire, list):
        parts = [str(x).strip() for x in attire if str(x).strip()]
        return "、".join(parts) if parts else "无"
    if isinstance(attire, dict):
        parts = []
        for k, v in (attire or {}).items():
            if v not in (None, ''):
                parts.append(f'{k}：{v}')
        return '，'.join(parts) if parts else '无'
    if isinstance(attire, str):
        return attire.strip() or '无'
    if attire is None:
        return '无'
    return str(attire)


def _get_item_names(items: list) -> list:
    """把对象化背包（或任意物品列表）提取为纯净名称字符串列表。"""
    out = []
    for it in (items or []):
        if isinstance(it, dict):
            name = it.get("name")
        else:
            name = it
        if isinstance(name, str):
            name = name.strip()
        if name and name not in out:
            out.append(name)
    return out


def _upsert_item(items: list, name: str, desc: str = "") -> list:
    """向对象化物品列表中添加物品；已存在则保留（名称唯一），不存在则新建条目。"""
    items = items if isinstance(items, list) else []
    name = str(name or "").strip()
    if not name:
        return items
    for it in items:
        if isinstance(it, dict) and str(it.get("name", "")).strip() == name:
            if desc and not str(it.get("desc", "") or "").strip():
                it["desc"] = desc
            return items
    items.append({"name": name, "desc": desc or ""})
    return items

