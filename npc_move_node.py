"""NPC 移动节点：消费 arbiter 收集的 move 意图，更新 NPC location，处理场景门禁锁（自助开锁）。"""

from langchain_core.runnables import RunnableConfig
from state import AgentState
from constants import INTENT_CATEGORY
from memory_store import write_npc_long_term_memory
from world_memory_store import write_world_memory


def _can_unlock(sdef, npc_name, props):
    """仅判断移动 NPC 自身是否具备开锁凭证。返回 (can, missing_list)。"""
    if not sdef.get("locked"):
        return True, []
    mode = str(sdef.get("lock_mode") or "").strip().lower()
    key_name = str(sdef.get("key_name") or "").strip()
    bio_holder = str(sdef.get("bio_holder") or "").strip()

    has_key = False
    if key_name:
        for p in (props or []):
            if (str(p.get("name", "")).strip() == key_name
                    and str(p.get("holder", "")).strip() == npc_name
                    and not bool(p.get("locked"))):
                has_key = True
                break
    is_self_bio = bool(bio_holder) and (bio_holder == npc_name)

    if mode == "physical":
        if key_name and not has_key:
            return False, [key_name or "钥匙"]
        return True, []
    if mode == "bio":
        if bio_holder and not is_self_bio:
            return False, [f"{bio_holder}本人验证"]
        return True, []
    if mode == "both":
        miss = []
        if key_name and not has_key:
            miss.append(key_name or "钥匙")
        if bio_holder and not is_self_bio:
            miss.append(f"{bio_holder}本人验证")
        return (len(miss) == 0), miss
    if mode == "either":
        if not (key_name or bio_holder):
            return True, []
        if has_key or is_self_bio:
            return True, []
        return False, [f"{key_name or '钥匙'} 或 {bio_holder or '生物验证'}"]
    # 未知 lock_mode：保守放行
    return True, []


async def npc_move_node(state: AgentState, config: RunnableConfig = None) -> dict:
    intents = state.get("npc_intents") or []
    npcs = state.get("npcs") or {}
    avail = set(state.get("available_scenes") or [])
    scenes = state.get("scenes") or {}
    opened = list(state.get("opened_scenes") or [])
    props = [dict(p) for p in (state.get("props") or [])]

    npcs_patch = {}
    opened_changed = False
    ui_events = []

    thread_id = ""
    if isinstance(config, dict):
        thread_id = config.get("configurable", {}).get("thread_id", "")
    else:
        try:
            thread_id = getattr(config, "configurable", {}).get("thread_id", "")
        except Exception:
            thread_id = ""

    for entry in intents:
        if not isinstance(entry, dict):
            continue
        intent = entry.get("intent")
        if not isinstance(intent, dict):
            continue
        if INTENT_CATEGORY.get(str(intent.get("kind", "")).strip().lower()) != "move":
            # 非移动意图由下游节点消费，本节点跳过
            continue

        nid = entry.get("npc_id")
        info = npcs.get(nid) if isinstance(npcs, dict) else None
        if not isinstance(info, dict):
            continue

        npc_name = str(info.get("name", nid) or nid).strip()
        current_loc = info.get("location")
        target = str(intent.get("target", "") or "").strip()

        status = str(info.get("status", "alive") or "alive").strip().lower()
        if status in ("dead", "absent"):
            write_world_memory(
                thread_id, "system", "system_event",
                f"{npc_name}无法执行移动意图（状态：{status}）",
                {"scene": str(current_loc or ""), "target": target, "kind": "move_blocked", "tick": int(state.get("world_tick") or 0)}
            )
            write_npc_long_term_memory(
                thread_id, nid, "intent",
                f"我从{current_loc}前往{target}失败",
                {"scene": str(current_loc or ""), "target": target, "kind": "move_failed", "tick": int(state.get("world_tick") or 0)}
            )
            npcs_patch.setdefault(nid, {})["current_intent"] = None
            continue

        # 精确匹配：场景名必须与 available_scenes 一致
        if target not in avail:
            write_world_memory(
                thread_id, "system", "system_event",
                f"{npc_name}无法前往「{target}」（地点不存在）",
                {"scene": str(current_loc or ""), "target": target, "kind": "move_blocked", "tick": int(state.get("world_tick") or 0)}
            )
            write_npc_long_term_memory(
                thread_id, nid, "intent",
                f"我从{current_loc}前往{target}失败",
                {"scene": str(current_loc or ""), "target": target, "kind": "move_failed", "tick": int(state.get("world_tick") or 0)}
            )
            npcs_patch.setdefault(nid, {})["current_intent"] = None
            continue

        if target == current_loc:
            npcs_patch.setdefault(nid, {})["current_intent"] = None
            continue

        sdef = scenes.get(target) if isinstance(scenes, dict) else None
        sdef = sdef if isinstance(sdef, dict) else {}
        is_opened = target in opened

        # 门锁校验：仅自助开锁；门不可从内部绕过
        if sdef.get("locked") and not is_opened:
            can, missing = _can_unlock(sdef, npc_name, props)
            if not can:
                write_world_memory(
                    thread_id, "system", "system_event",
                    f"{npc_name}无法前往{target}（缺少{'、'.join(missing)}）",
                    {"scene": str(current_loc or ""), "target": target, "kind": "move_blocked", "tick": int(state.get("world_tick") or 0)}
                )
                write_npc_long_term_memory(
                    thread_id, nid, "intent",
                    f"我从{current_loc}前往{target}失败",
                    {"scene": str(current_loc or ""), "target": target, "kind": "move_failed", "tick": int(state.get("world_tick") or 0)}
                )
                npcs_patch.setdefault(nid, {})["current_intent"] = None
                continue
            if target not in opened:
                opened.append(target)
                opened_changed = True

        # 移动
        patch = npcs_patch.setdefault(nid, {})
        patch["location"] = target
        patch["current_intent"] = None
        write_world_memory(
            thread_id, nid, "action",
            f"{npc_name}从{current_loc}前往{target}",
            {"scene": str(current_loc or ""), "target": target, "kind": "move", "tick": int(state.get("world_tick") or 0)}
        )
        ui_events.append({"type": "npc_move", "npc": npc_name, "target_scene": target, "from_scene": current_loc})
        write_npc_long_term_memory(
            thread_id, nid, "intent",
            f"我从{current_loc}到了{target}",
            {"scene": str(current_loc or ""), "target": target, "kind": "move", "tick": int(state.get("world_tick") or 0)}
        )

    out = {}
    if npcs_patch:
        out["npcs"] = npcs_patch
    if ui_events:
        out["ui_events"] = ui_events
    if opened_changed:
        out["opened_scenes"] = opened
    return out
