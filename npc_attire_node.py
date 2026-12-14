"""NPC 服装意图节点：npc_attire_node

消费 arbiter_node 收集的 npc_intents，处理 kind in {put_on, take_off} 的服装逻辑。
确定性节点，不调用 LLM。

attire 字段为 list[str]（仅服装/配饰名称，无部位），遍历 attire 本身，
不涉及 props/items。

上游：arbiter_node（npc_intents）。
与 npc_move_node / npc_item_node 并行执行。
"""
from langchain_core.runnables import RunnableConfig
from state import AgentState
from constants import INTENT_CATEGORY
from parsing import _apply_attire
from world_memory_store import write_world_memory


_ATTIRE_KINDS = {k for k, v in INTENT_CATEGORY.items() if v == "attire"}


def _npc_name(npcs, nid):
    info = npcs.get(nid) if isinstance(npcs, dict) else None
    if isinstance(info, dict):
        return str(info.get("name", nid) or nid).strip()
    return str(nid).strip()


def _normalize_attire(raw):
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip() and str(x).strip() != "无"]
    if isinstance(raw, str):
        return [raw.strip()] if raw.strip() and raw.strip() != "无" else []
    if isinstance(raw, dict):
        return [str(v).strip() for v in raw.values() if str(v).strip() and str(v).strip() != "无"]
    return []


async def npc_attire_node(state: AgentState, config: RunnableConfig = None) -> dict:
    intents = state.get("npc_intents") or []
    npcs = state.get("npcs") or {}

    thread_id = ""
    if isinstance(config, dict):
        thread_id = config.get("configurable", {}).get("thread_id", "")
    else:
        try:
            thread_id = getattr(config, "configurable", {}).get("thread_id", "")
        except Exception:
            thread_id = ""

    ui_events = []
    npcs_patch = {}

    for entry in intents:
        if not isinstance(entry, dict):
            continue
        intent = entry.get("intent")
        if not isinstance(intent, dict):
            continue
        kind = str(intent.get("kind", "")).strip().lower()
        if kind not in _ATTIRE_KINDS:
            continue

        nid = entry.get("npc_id")
        info = npcs.get(nid) if isinstance(npcs, dict) else None
        if not isinstance(info, dict):
            continue
        npc_name = _npc_name(npcs, nid)
        attire = _normalize_attire(info.get("attire", []))
        target = str(intent.get("target", "") or "").strip()
        action = "put_on" if kind == "put_on" else "take_off"

        status = str(info.get("status", "alive") or "alive").strip().lower()
        if status in ("dead", "absent"):
            write_world_memory(
                thread_id, "system", "system_event",
                f"{npc_name}无法执行服装意图（状态：{status}）",
                {"scene": str(info.get("location", "") or ""), "kind": "attire_blocked", "tick": int(state.get("world_tick") or 0)}
            )
            npcs_patch.setdefault(nid, {})["current_intent"] = None
            continue

        if not target:
            write_world_memory(
                thread_id, "system", "system_event",
                f"{npc_name}没有指定要更换的衣物",
                {"scene": str(info.get("location", "") or ""), "kind": "attire", "tick": int(state.get("world_tick") or 0)}
            )
            npcs_patch.setdefault(nid, {})["current_intent"] = None
            continue

        # take_off 必须是身上已有的衣服（全部/所有/衣服 视为清空）
        if action == "take_off" and target not in ("全部", "所有", "衣服", "全部衣服"):
            if target not in attire:
                write_world_memory(
                    thread_id, "system", "system_event",
                    f"{npc_name}身上没有「{target}」，无法脱下",
                    {"scene": str(info.get("location", "") or ""), "kind": "attire", "tick": int(state.get("world_tick") or 0)}
                )
                npcs_patch.setdefault(nid, {})["current_intent"] = None
                continue

        new_attire = _apply_attire(list(attire), action, target)

        npcs_patch.setdefault(nid, {})["attire"] = new_attire
        npcs_patch[nid]["current_intent"] = None

        verb = "穿上" if action == "put_on" else "脱下"
        write_world_memory(
            thread_id, nid, "action",
            f"{npc_name}{verb}了「{target}」。",
            {"scene": str(info.get("location", "") or ""), "target": target, "kind": action, "tick": int(state.get("world_tick") or 0)}
        )
        ui_events.append({
            "type": "attire_change",
            "npc": npc_name,
            "action": action,
            "current_attire": new_attire,
        })

    out = {}
    if npcs_patch:
        out["npcs"] = npcs_patch
    if ui_events:
        out["ui_events"] = ui_events
    return out
