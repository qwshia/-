"""NPC 物品意图节点：npc_item_node

消费 arbiter_node 收集的 npc_intents，处理 kind in {take, give, steal, sabotage} 的物品逻辑。
确定性节点，不调用 LLM，不执行社交/移动/服装逻辑。

直接上游：arbiter_node（npc_intents）。
直接下游：暂未固定，当前图中串行接入 item_node 之前。
"""
import copy
import random

from langchain_core.runnables import RunnableConfig
from state import AgentState
from constants import INTENT_CATEGORY
from item_utils import (
    is_locked,
    lock_mode_of,
    key_name_of,
    bio_holder_of,
    unlock_hint,
    open_bio_part,
)
from utils import _get_item_names, _upsert_item
from memory_store import write_npc_long_term_memory
from world_memory_store import write_world_memory


_ITEM_KINDS = {k for k, v in INTENT_CATEGORY.items() if v == "item"}


def _npc_name(npcs, nid):
    info = npcs.get(nid) if isinstance(npcs, dict) else None
    if isinstance(info, dict):
        return str(info.get("name", nid) or nid).strip()
    return str(nid).strip()


def _find_npc_id(npcs, name):
    name = str(name or "").strip()
    if not name:
        return None
    for nid, info in (npcs or {}).items():
        if isinstance(info, dict) and str(info.get("name", "") or "").strip() == name:
            return nid
    return None


def _find_npc_scene(npcs, name):
    nid = _find_npc_id(npcs, name)
    if nid is None:
        return None
    info = (npcs or {}).get(nid)
    if isinstance(info, dict):
        return info.get("location")
    return None


def _npc_has_key(key, npc_name, props):
    if not key:
        return False
    for p in props or []:
        if (
            str(p.get("name", "")).strip() == key
            and str(p.get("holder", "")).strip() == npc_name
            and not bool(p.get("locked"))
        ):
            return True
    return False


def _npc_can_unlock(p, npc_name, props):
    """NPC 自身是否具备解锁该物品的凭证。"""
    if not is_locked(p):
        return True
    mode = lock_mode_of(p)
    key = key_name_of(p)
    bio = bio_holder_of(p)
    has_key = _npc_has_key(key, npc_name, props) if key else False
    has_bio = bool(bio) and bio == npc_name
    if mode == "physical":
        return (not key) or has_key
    if mode == "bio":
        return (not bio) or has_bio
    if mode == "both":
        return ((not key) or has_key) and ((not bio) or has_bio)
    if mode == "either":
        if not key and not bio:
            return True
        return has_key or has_bio
    return True


def _npc_unlock_item(p, npc_name, props):
    """NPC 尝试解锁物品。返回 (new_item_dict, fully_unlocked)。"""
    if not is_locked(p):
        return dict(p), True
    mode = lock_mode_of(p)
    key = key_name_of(p)
    bio = bio_holder_of(p)
    has_key = _npc_has_key(key, npc_name, props) if key else False
    has_bio = bool(bio) and bio == npc_name

    can_full = False
    if mode == "physical":
        can_full = (not key) or has_key
    elif mode == "bio":
        can_full = (not bio) or has_bio
    elif mode == "both":
        can_full = ((not key) or has_key) and ((not bio) or has_bio)
    elif mode == "either":
        can_full = (not key and not bio) or has_key or has_bio
    else:
        can_full = True

    p = dict(p)
    if can_full:
        p["locked"] = False
        p.pop("lock_mode", None)
        p.pop("key_name", None)
        p.pop("bio_holder", None)
        return p, True

    # both 锁：生物部分可开，物理部分仍锁
    if mode == "both" and has_bio and not has_key:
        _auto = open_bio_part(p, npc_name)
        if _auto is not None:
            p.update(_auto)
    return p, False


def _bio_locked(p):
    """物品是否带生物锁（偷窃时默认不允许）。"""
    if not is_locked(p):
        return False
    mode = lock_mode_of(p)
    if mode not in ("bio", "both", "either"):
        return False
    return bool(bio_holder_of(p))


def _remove_prop(props, name, holder=None, location=None):
    out = []
    removed = False
    for p in props:
        if (
            str(p.get("name", "")).strip() == name
            and (holder is None or str(p.get("holder", "")).strip() == holder)
            and (location is None or str(p.get("location", "")).strip() == location)
        ):
            removed = True
            continue
        out.append(p)
    return out, removed


def _remove_scene_item(scenes, scene_name, item_name):
    sdef = scenes.get(scene_name)
    if not isinstance(sdef, dict):
        return False
    items = sdef.get("items")
    if not isinstance(items, list):
        return False
    before = len(items)
    sdef["items"] = [
        it for it in items
        if not (isinstance(it, dict) and str(it.get("name", "")).strip() == item_name)
    ]
    return len(sdef["items"]) < before


def _find_prop(props, name, holder=None):
    for p in props:
        if str(p.get("name", "")).strip() != name:
            continue
        if holder is not None and str(p.get("holder", "")).strip() != holder:
            continue
        return p
    return None


def _scene_item(scenes, scene_name, item_name):
    sdef = scenes.get(scene_name)
    if not isinstance(sdef, dict):
        return None
    for it in sdef.get("items") or []:
        if isinstance(it, dict) and str(it.get("name", "")).strip() == item_name:
            return it
    return None


async def npc_item_node(state: AgentState, config: RunnableConfig = None) -> dict:
    intents = state.get("npc_intents") or []
    npcs = state.get("npcs") or {}
    current_scene = state.get("current_scene", "")
    npc_loc_by_id = {}

    thread_id = ""
    if isinstance(config, dict):
        thread_id = config.get("configurable", {}).get("thread_id", "")
    else:
        try:
            thread_id = getattr(config, "configurable", {}).get("thread_id", "")
        except Exception:
            thread_id = ""

    props = [dict(p) for p in (state.get("props") or [])]
    player_items = copy.deepcopy(state.get("player_items") or [])
    scenes = copy.deepcopy(state.get("scenes") or {})
    for sdef in scenes.values():
        if isinstance(sdef, dict) and isinstance(sdef.get("items"), list):
            sdef["items"] = [dict(i) if isinstance(i, dict) else i for i in sdef["items"]]
    desc_map = dict(state.get("item_desc_map") or {})

    ui_events = []
    contested_items = []
    npcs_patch = {}

    for entry in intents:
        if not isinstance(entry, dict):
            continue
        intent = entry.get("intent")
        if not isinstance(intent, dict):
            continue
        kind = str(intent.get("kind", "")).strip().lower()
        if kind not in _ITEM_KINDS:
            continue

        nid = entry.get("npc_id")
        info = npcs.get(nid) if isinstance(npcs, dict) else None
        if not isinstance(info, dict):
            # 无 NPC：消费意图
            continue
        npc_name = _npc_name(npcs, nid)
        npc_loc = info.get("location")
        target = str(intent.get("target", "") or "").strip()
        detail = str(intent.get("detail", "") or "").strip()

        status = str(info.get("status", "alive") or "alive").strip().lower()
        if status in ("dead", "absent"):
            write_world_memory(
                thread_id, "system", "system_event",
                f"{npc_name}无法执行物品意图（状态：{status}）",
                {"scene": str(npc_loc or ""), "kind": "item_blocked", "tick": int(state.get("world_tick") or 0)}
            )
            continue

        # ---------- take ----------
        if kind == "take":
            item_name = target
            if not item_name:
                write_world_memory(
                    thread_id, "system", "system_event",
                    f"{npc_name}没有指定要拿取的物品",
                    {"scene": str(npc_loc or ""), "kind": "take", "tick": int(state.get("world_tick") or 0)}
                )
                continue

            original = None
            source_handled = False
            take_source = "scene"
            source_player_it = None
            source_scene_item = None
            source_prop = None

            # 1) 玩家背包
            _player_it = next(
                (it for it in player_items
                 if isinstance(it, dict) and str(it.get("name", "")).strip() == item_name),
                None,
            )
            if _player_it is not None and npc_loc == current_scene:
                original = _player_it
                source_player_it = _player_it
                take_source = "player"
                source_handled = True

            # 2) NPC 当前场景的场景物品
            if not source_handled:
                _si = _scene_item(scenes, npc_loc, item_name)
                if _si is not None:
                    original = _si
                    source_scene_item = _si
                    take_source = "scene"
                    source_handled = True

            # 3) props 中已存在的物品（其它 NPC / 场景平铺）
            if not source_handled:
                _p = _find_prop(props, item_name)
                if _p is not None:
                    # 非携带物品要求同场景
                    if not bool(_p.get("carried")):
                        if str(_p.get("location", "")).strip() != str(npc_loc or "").strip():
                            write_world_memory(
                                thread_id, "system", "system_event",
                                f"{npc_name}无法在{npc_loc}拿到「{item_name}」",
                                {"scene": str(npc_loc or ""), "kind": "take", "tick": int(state.get("world_tick") or 0)}
                            )
                            continue
                    original = _p
                    source_prop = _p
                    take_source = str(_p.get("holder", "") or "").strip() or "scene"
                    source_handled = True

            if not source_handled or original is None:
                write_world_memory(
                    thread_id, "system", "system_event",
                    f"{npc_name}无法拿到「{item_name}」（物品不存在或不在身边）",
                    {"scene": str(npc_loc or ""), "kind": "take", "tick": int(state.get("world_tick") or 0)}
                )
                continue

            locked = bool(original.get("locked"))
            original_desc = str(desc_map.get(item_name, "") or original.get("desc", "") or "").strip()

            # 先判断：锁定物品需要 NPC 自身具备凭证，否则不改变物品状态
            if locked and not _npc_can_unlock(original, npc_name, props):
                write_world_memory(
                    thread_id, "system", "system_event",
                    f"{npc_name}无法拿起「{item_name}」（{unlock_hint(original)}）",
                    {"scene": str(npc_loc or ""), "kind": "take", "tick": int(state.get("world_tick") or 0)}
                )
                continue

            # 判断通过后再移除来源
            if source_player_it is not None:
                player_items = [it for it in player_items if it is not source_player_it]
            elif source_scene_item is not None:
                _remove_scene_item(scenes, npc_loc, item_name)
                props, _ = _remove_prop(props, item_name, location=npc_loc)
            elif source_prop is not None:
                props, _ = _remove_prop(props, item_name, holder=source_prop.get("holder"), location=source_prop.get("location"))

            # 锁处理：有凭证则打开
            lock_mode = ""
            key_name = ""
            bio_holder = ""
            if locked:
                new_item, opened = _npc_unlock_item(original, npc_name, props)
                original = new_item
                locked = bool(new_item.get("locked"))
                lock_mode = lock_mode_of(new_item)
                key_name = key_name_of(new_item)
                bio_holder = bio_holder_of(new_item)

            desc = original_desc

            # 构建新 prop
            new_prop = {
                "name": item_name,
                "holder": npc_name,
                "carried": True,
                "location": npc_loc,
                "desc": desc,
                "locked": locked,
            }
            if lock_mode:
                new_prop["lock_mode"] = lock_mode
            if key_name:
                new_prop["key_name"] = key_name
            if bio_holder:
                new_prop["bio_holder"] = bio_holder
            props.append(new_prop)

            desc_map[item_name] = desc_map.get(item_name, original_desc) or original_desc
            ui_evt = {
                "type": "item_transfer",
                "item": item_name,
                "to_npc": npc_name,
            }
            if take_source == "player":
                ui_evt["from_player"] = True
            elif take_source == "scene":
                ui_evt["from_scene"] = True
            else:
                ui_evt["from_npc"] = take_source
            ui_events.append(ui_evt)
            if locked:
                write_world_memory(
                    thread_id, nid, "action",
                    f"{npc_name}拿起了「{item_name}」，但它是锁着的（{unlock_hint(original)}）。",
                    {"scene": str(npc_loc or ""), "target": item_name, "kind": "take", "tick": int(state.get("world_tick") or 0)}
                )
            else:
                write_world_memory(
                    thread_id, nid, "action",
                    f"{npc_name}拿起了「{item_name}」。",
                    {"scene": str(npc_loc or ""), "target": item_name, "kind": "take", "tick": int(state.get("world_tick") or 0)}
                )
            contested_items.append({"item": item_name, "npc_id": nid, "source": "npc"})
            write_npc_long_term_memory(
                thread_id, nid, "action",
                f"我从{take_source}拿到了{item_name}",
                {"scene": str(npc_loc or ""), "target": item_name, "kind": "take", "tick": int(state.get("world_tick") or 0)}
            )

        # ---------- give ----------
        elif kind == "give":
            item_name = target
            if not item_name:
                write_world_memory(
                    thread_id, "system", "system_event",
                    f"{npc_name}没有指定要给予的物品",
                    {"scene": str(npc_loc or ""), "kind": "give", "tick": int(state.get("world_tick") or 0)}
                )
                continue

            p = _find_prop(props, item_name, holder=npc_name)
            # 必须随身携带
            if p is None or not bool(p.get("carried")):
                write_world_memory(
                    thread_id, "system", "system_event",
                    f"{npc_name}身上没有「{item_name}」，无法给予",
                    {"scene": str(npc_loc or ""), "kind": "give", "tick": int(state.get("world_tick") or 0)}
                )
                continue

            # 接收方解析
            recipient_name = "玩家"
            if detail:
                low = detail.lower()
                if "玩家" in detail or "player" in low:
                    recipient_name = "玩家"
                else:
                    rid = _find_npc_id(npcs, detail)
                    if rid is not None:
                        recipient_name = str((npcs.get(rid) or {}).get("name", detail)).strip()
                    else:
                        # detail 无法解析为 NPC，回退为玩家，避免脏 holder
                        recipient_name = "玩家"

            original_desc = str(desc_map.get(item_name, "") or p.get("desc", "") or "").strip()
            locked = bool(p.get("locked"))

            # 锁处理：NPC 有钥匙则打开后交付；无钥匙则保持锁定交付
            if locked:
                new_item, opened = _npc_unlock_item(p, npc_name, props)
                p = new_item
                locked = bool(p.get("locked"))
                lock_mode = lock_mode_of(p) if locked else ""
                key_name = key_name_of(p) if locked else ""
                bio_holder = bio_holder_of(p) if locked else ""
            else:
                lock_mode = ""
                key_name = ""
                bio_holder = ""
            desc = original_desc

            # 移除原 prop
            props, _ = _remove_prop(props, item_name, holder=npc_name)

            if recipient_name == "玩家":
                _upsert_item(player_items, item_name, desc=desc)
                _found = next((it for it in player_items if isinstance(it, dict) and str(it.get("name", "")).strip() == item_name), None)
                if _found is not None:
                    _found["locked"] = locked
                    if locked:
                        _found["lock_mode"] = lock_mode
                        _found["key_name"] = key_name
                        _found["bio_holder"] = bio_holder
                    else:
                        for k in ("lock_mode", "key_name", "bio_holder"):
                            _found.pop(k, None)
                ui_events.append({
                    "type": "item_transfer",
                    "item": item_name,
                    "from_npc": npc_name,
                    "to_player": True,
                })
                if locked:
                    write_world_memory(
                        thread_id, nid, "action",
                        f"{npc_name}把「{item_name}」交给了你，但它是锁着的（{unlock_hint(p)}）。",
                        {"scene": str(npc_loc or ""), "target": item_name, "kind": "give", "recipient": recipient_name, "tick": int(state.get("world_tick") or 0)}
                    )
                else:
                    write_world_memory(
                        thread_id, nid, "action",
                        f"{npc_name}把「{item_name}」交给了你。",
                        {"scene": str(npc_loc or ""), "target": item_name, "kind": "give", "recipient": recipient_name, "tick": int(state.get("world_tick") or 0)}
                    )
            else:
                recipient_loc = _find_npc_scene(npcs, recipient_name)
                if recipient_loc is None:
                    recipient_loc = npc_loc
                new_prop = {
                    "name": item_name,
                    "holder": recipient_name,
                    "carried": True,
                    "location": recipient_loc,
                    "desc": desc,
                    "locked": locked,
                }
                if locked:
                    if lock_mode:
                        new_prop["lock_mode"] = lock_mode
                    if key_name:
                        new_prop["key_name"] = key_name
                    if bio_holder:
                        new_prop["bio_holder"] = bio_holder
                props.append(new_prop)
                ui_events.append({
                    "type": "item_transfer",
                    "item": item_name,
                    "from_npc": npc_name,
                    "to_npc": recipient_name,
                })
                if locked:
                    write_world_memory(
                        thread_id, nid, "action",
                        f"{npc_name}把「{item_name}」交给了{recipient_name}，但它是锁着的（{unlock_hint(p)}）。",
                        {"scene": str(npc_loc or ""), "target": item_name, "kind": "give", "recipient": recipient_name, "tick": int(state.get("world_tick") or 0)}
                    )
                else:
                    write_world_memory(
                        thread_id, nid, "action",
                        f"{npc_name}把「{item_name}」交给了{recipient_name}。",
                        {"scene": str(npc_loc or ""), "target": item_name, "kind": "give", "recipient": recipient_name, "tick": int(state.get("world_tick") or 0)}
                    )
            if recipient_name != "玩家":
                write_npc_long_term_memory(
                    thread_id, _find_npc_id(npcs, recipient_name) or "", "intent",
                    f"{npc_name}把「{item_name}」交给了我",
                    {"scene": str(npc_loc or ""), "target": item_name, "kind": "give_received", "from": npc_name, "tick": int(state.get("world_tick") or 0)}
                )

            write_npc_long_term_memory(
                thread_id, nid, "action",
                f"我把{item_name}给了{recipient_name}",
                {"scene": str(npc_loc or ""), "target": item_name, "kind": "give", "recipient": recipient_name, "tick": int(state.get("world_tick") or 0)}
            )

            desc_map[item_name] = desc_map.get(item_name, original_desc) or original_desc

        # ---------- steal ----------
        elif kind == "steal":
            victim_name = target if target else ""
            if not victim_name:
                write_world_memory(
                    thread_id, "system", "system_event",
                    f"{npc_name}没有指定偷窃目标",
                    {"scene": str(npc_loc or ""), "kind": "steal", "tick": int(state.get("world_tick") or 0)}
                )
                continue

            victim_is_player = victim_name in ("玩家", "player", "Player")
            if victim_is_player:
                victim_loc = current_scene
            else:
                victim_loc = _find_npc_scene(npcs, victim_name)
                if victim_loc is None:
                    write_world_memory(
                        thread_id, "system", "system_event",
                        f"{npc_name}找不到偷窃目标「{victim_name}」",
                        {"scene": str(npc_loc or ""), "kind": "steal", "tick": int(state.get("world_tick") or 0)}
                    )
                    continue

                if str(npc_loc or "") != str(victim_loc or ""):
                    write_world_memory(
                        thread_id, "system", "system_event",
                        f"{npc_name}与{victim_name}不在同一场景，无法偷窃",
                        {"scene": str(npc_loc or ""), "kind": "steal", "tick": int(state.get("world_tick") or 0)}
                    )
                    continue

            # 候选随身物品
            if victim_is_player:
                candidates = [it for it in player_items if isinstance(it, dict) and it.get("name")]
            else:
                candidates = [pp for pp in props if str(pp.get("holder", "")).strip() == victim_name and bool(pp.get("carried")) and pp.get("name")]

            # 生物锁物品默认不允许偷窃
            stealable = [c for c in candidates if not _bio_locked(c)]

            chosen = None
            if detail:
                chosen = next(
                    (c for c in stealable
                     if str(c.get("name", "")).strip() == detail
                     or detail in str(c.get("name", ""))),
                    None,
                )
            if chosen is None and stealable:
                chosen = random.choice(stealable)

            if chosen is None:
                if not candidates:
                    write_world_memory(
                        thread_id, nid, "action",
                        f"{npc_name}试图偷窃{victim_name}，但对方身上没有什么可偷的东西",
                        {"scene": str(npc_loc or ""), "kind": "steal", "tick": int(state.get("world_tick") or 0)}
                    )
                    write_npc_long_term_memory(
                        thread_id, nid, "action",
                        f"我试图偷{victim_name}的东西，但对方身上没有可偷之物",
                        {"scene": str(npc_loc or ""), "target": victim_name, "kind": "steal_failed", "reason": "no_item", "tick": int(state.get("world_tick") or 0)}
                    )
                else:
                    write_world_memory(
                        thread_id, nid, "action",
                        f"{npc_name}试图偷窃{victim_name}，但对方的物品无法偷取",
                        {"scene": str(npc_loc or ""), "kind": "steal", "tick": int(state.get("world_tick") or 0)}
                    )
                    write_npc_long_term_memory(
                        thread_id, nid, "action",
                        f"我试图偷{victim_name}的物品，但对方的物品无法偷取",
                        {"scene": str(npc_loc or ""), "target": victim_name, "kind": "steal_failed", "reason": "not_stealable", "tick": int(state.get("world_tick") or 0)}
                    )
                continue

            item_name = str(chosen.get("name", "")).strip()
            locked = bool(chosen.get("locked"))
            lock_mode = lock_mode_of(chosen)
            key_name = key_name_of(chosen)
            bio_holder = bio_holder_of(chosen)
            original_desc = str(desc_map.get(item_name, "") or chosen.get("desc", "") or "").strip()

            # 从受害者处移除物品
            if victim_is_player:
                _found_v = next((it for it in player_items if isinstance(it, dict) and str(it.get("name", "")).strip() == item_name), None)
                if _found_v is not None:
                    player_items = [it for it in player_items if it is not _found_v]
            else:
                _vp = _find_prop(props, item_name, holder=victim_name)
                if _vp is not None:
                    props, _ = _remove_prop(props, item_name, holder=victim_name)

            # 追加到 NPC 名下
            desc = original_desc
            new_prop = {
                "name": item_name,
                "holder": npc_name,
                "carried": True,
                "location": npc_loc,
                "desc": desc,
                "locked": locked,
            }
            if locked:
                if lock_mode:
                    new_prop["lock_mode"] = lock_mode
                if key_name:
                    new_prop["key_name"] = key_name
                if bio_holder:
                    new_prop["bio_holder"] = bio_holder
            props.append(new_prop)

            desc_map[item_name] = desc_map.get(item_name, original_desc) or original_desc

            from_field = "from_player" if victim_is_player else None
            ui_evt = {
                "type": "item_transfer",
                "item": item_name,
                "to_npc": npc_name,
            }
            if victim_is_player:
                ui_evt["from_player"] = True
            else:
                ui_evt["from_npc"] = victim_name
            ui_events.append(ui_evt)

            if locked:
                write_world_memory(
                    thread_id, nid, "action",
                    f"{npc_name}偷到了「{item_name}」，但它是锁着的（{unlock_hint(chosen)}）。",
                    {"scene": str(npc_loc or ""), "target": item_name, "kind": "steal", "tick": int(state.get("world_tick") or 0)}
                )
            else:
                write_world_memory(
                    thread_id, nid, "action",
                    f"{npc_name}偷到了「{item_name}」。",
                    {"scene": str(npc_loc or ""), "target": item_name, "kind": "steal", "tick": int(state.get("world_tick") or 0)}
                )
            contested_items.append({"item": item_name, "npc_id": nid, "source": "npc"})
            write_npc_long_term_memory(
                thread_id, nid, "action",
                f"我从{victim_name}成功偷到了{item_name}",
                {"scene": str(npc_loc or ""), "target": item_name, "kind": "steal", "tick": int(state.get("world_tick") or 0)}
            )

        # ---------- sabotage ----------
        elif kind == "sabotage":
            item_name = target
            if not item_name:
                write_world_memory(
                    thread_id, "system", "system_event",
                    f"{npc_name}没有指定要破坏的物品",
                    {"scene": str(npc_loc or ""), "kind": "sabotage", "tick": int(state.get("world_tick") or 0)}
                )
                continue

            # sabotage 仅处理物品；目标为场景名时视为无效并消费
            if item_name in (state.get("available_scenes") or []) or item_name in scenes:
                write_world_memory(
                    thread_id, "system", "system_event",
                    f"{npc_name}无法破坏场景「{item_name}」（sabotage 仅支持物品）",
                    {"scene": str(npc_loc or ""), "kind": "sabotage", "tick": int(state.get("world_tick") or 0)}
                )
                continue

            # 1) props 中的非携带物品
            p = _find_prop(props, item_name)
            if p is not None:
                if bool(p.get("carried")):
                    write_world_memory(
                        thread_id, "system", "system_event",
                        f"{npc_name}无法破坏随身物品「{item_name}」",
                        {"scene": str(npc_loc or ""), "kind": "sabotage", "tick": int(state.get("world_tick") or 0)}
                    )
                    continue
                owner = str(p.get("holder", "") or "").strip()
                if owner and owner not in ("", "玩家") and owner != npc_name:
                    owner_loc = _find_npc_scene(npcs, owner)
                    if owner_loc is not None and str(owner_loc) == str(npc_loc or ""):
                        write_world_memory(
                            thread_id, "system", "system_event",
                            f"{npc_name}无法破坏「{item_name}」，所有者{owner}在场",
                            {"scene": str(npc_loc or ""), "kind": "sabotage", "tick": int(state.get("world_tick") or 0)}
                        )
                        continue
                # 允许破坏
                props, _ = _remove_prop(props, item_name, holder=p.get("holder"), location=p.get("location"))
                desc_map.pop(item_name, None)
                write_world_memory(
                    thread_id, nid, "action",
                    f"{npc_name}破坏了「{item_name}」",
                    {"scene": str(npc_loc or ""), "target": item_name, "kind": "sabotage", "tick": int(state.get("world_tick") or 0)}
                )
                write_npc_long_term_memory(
                    thread_id, nid, "action",
                    f"我摧毁了{item_name}",
                    {"scene": str(npc_loc or ""), "target": item_name, "kind": "sabotage", "tick": int(state.get("world_tick") or 0)}
                )
                continue

            # 2) 当前场景的场景物品
            _si = _scene_item(scenes, npc_loc, item_name)
            if _si is not None:
                _remove_scene_item(scenes, npc_loc, item_name)
                desc_map.pop(item_name, None)
                write_world_memory(
                    thread_id, nid, "action",
                    f"{npc_name}破坏了「{item_name}」",
                    {"scene": str(npc_loc or ""), "target": item_name, "kind": "sabotage", "tick": int(state.get("world_tick") or 0)}
                )
                write_npc_long_term_memory(
                    thread_id, nid, "action",
                    f"我摧毁了{item_name}",
                    {"scene": str(npc_loc or ""), "target": item_name, "kind": "sabotage", "tick": int(state.get("world_tick") or 0)}
                )
                continue

            write_world_memory(
                thread_id, "system", "system_event",
                f"{npc_name}找不到可破坏的物品「{item_name}」",
                {"scene": str(npc_loc or ""), "kind": "sabotage", "tick": int(state.get("world_tick") or 0)}
            )

    out = {}
    if ui_events:
        out["ui_events"] = ui_events
    out["props"] = props
    out["player_items"] = player_items
    out["scenes"] = scenes
    out["item_desc_map"] = desc_map
    if contested_items:
        out["contested_items"] = contested_items
    if npcs_patch:
        out["npcs"] = npcs_patch
    return out
