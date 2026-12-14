"""按短期计划的 deadline_phase 检查并执行世界事件。

设计：
- 到达事件截止时段时读取当前完整世界状态；
- 条件满足执行 success.effects，否则执行 failure.effects；
- 已判定的事件记入 fired_time_events，不会重复执行。
"""
import copy

from state import AgentState
from constants import VALID_STATUSES
from world_memory_store import write_world_memory
from memory_store import write_npc_long_term_memory


def _check_condition(cond: dict, state: AgentState, props_override=None) -> tuple[bool, str]:
    """返回 (是否满足, 不满足的原因简述)。支持 npc_id/at_scene/has_items/player_has_items/npc_goal_contains。"""
    if not isinstance(cond, dict):
        return True, ""
    npcs = state.get("npcs") or {}
    props = props_override if props_override is not None else (state.get("props") or [])
    player_items = state.get("player_items") or []
    npc_id = str(cond.get("npc_id", "") or "").strip()
    at_scene = str(cond.get("at_scene", "") or "").strip()
    has_items = cond.get("has_items") if isinstance(cond.get("has_items"), list) else []
    has_items = [str(x).strip() for x in has_items if str(x).strip()]
    player_has_items = cond.get("player_has_items") if isinstance(cond.get("player_has_items"), list) else []
    player_has_items = [str(x).strip() for x in player_has_items if str(x).strip()]
    npc_goal_contains = str(cond.get("npc_goal_contains", "") or "").strip()

    if npc_id:
        info = npcs.get(npc_id)
        if not info:
            return False, f"NPC {npc_id} 不存在"
        _st = str(info.get("status", "alive") or "alive").strip().lower()
        if _st in ("dead", "absent"):
            return False, f"{info.get('name', npc_id)} 已无法行动"
        if at_scene:
            if str(info.get("location", "")).strip() != at_scene:
                return False, f"{info.get('name', npc_id)} 不在 {at_scene}"
        if has_items:
            npc_name = str(info.get("name", "")).strip()
            held = {p.get("name") for p in props if isinstance(p, dict) and p.get("holder") == npc_name}
            missing = [it for it in has_items if it not in held]
            if missing:
                return False, f"{npc_name} 未携带 {'、'.join(missing)}"
        if npc_goal_contains:
            _stg = info.get("short_term_plan") if isinstance(info.get("short_term_plan"), dict) else (info.get("short_term_goal") if isinstance(info.get("short_term_goal"), dict) else {})
            _cg_raw = info.get("core_drive") if (isinstance(info.get("core_drive"), (dict, list))) else (info.get("core_goal") if isinstance(info.get("core_goal"), (dict, list)) else {})
            if isinstance(_cg_raw, dict):
                _cg_raw = [_cg_raw]
            _cg_goals = " ".join(str(x.get("goal", "") or "") for x in _cg_raw if isinstance(x, dict))
            _goal_txt = str(_stg.get("goal", "") or "") + " " + _cg_goals
            if npc_goal_contains not in _goal_txt:
                return False, f"{info.get('name', npc_id)} 当前目标不含「{npc_goal_contains}」"
    else:
        if has_items:
            return False, "无 npc_id 时 has_items 无意义"
        if npc_goal_contains:
            return False, "无 npc_id 时 npc_goal_contains 无意义"

    if player_has_items:
        held_names = {str(it.get("name", "") or "").strip() for it in player_items if isinstance(it, dict)}
        held_names |= {str(it).strip() for it in player_items if not isinstance(it, dict)}
        missing = [it for it in player_has_items if it not in held_names]
        if missing:
            return False, f"玩家未持有 {'、'.join(missing)}"

    return True, ""


def _apply_effects(ev_effects, npcs, npcs_patch, new_props, scenes, opened, player_items):
    """..."""
    scenes_changed = False
    player_items_changed = False
    applied = []
    changed = False
    for ef in ev_effects:
        if not isinstance(ef, dict):
            continue
        etype = str(ef.get("type", "") or "").strip()
        if etype == "scene_desc_change":
            _scene = str(ef.get("scene", "") or "").strip()
            _desc = str(ef.get("desc", "") or "").strip()
            if _scene in scenes and _desc:
                if isinstance(scenes.get(_scene), dict):
                    scenes[_scene]["desc"] = _desc
                applied.append(f"{_scene}的描述发生变化")
                changed = True
                scenes_changed = True
        elif etype == "npc_status_change":
            _nid = str(ef.get("npc_id", "") or "").strip()
            _st = str(ef.get("status", "") or "").strip().lower()
            if _nid in npcs and _st in VALID_STATUSES:
                npcs_patch.setdefault(_nid, {})["status"] = _st
                applied.append(f"{(npcs.get(_nid) or {}).get('name', _nid)}状态变为{_st}")
                changed = True
        elif etype == "item_move":
            _item = str(ef.get("item", "") or "").strip()
            _to = str(ef.get("to", "") or "").strip()
            _found = None
            for p in new_props:
                if isinstance(p, dict) and p.get("name") == _item:
                    _found = p
                    break
            if _found is None:
                continue
            if _to.startswith("npc:"):
                _owner = _to[4:].strip()
                _found["holder"] = _owner
                _found["carried"] = True
                _loc = ""
                for _nid2, _ninfo2 in npcs.items():
                    if _ninfo2.get("name") == _owner:
                        _loc = npcs_patch.get(_nid2, {}).get("location") or _ninfo2.get("location", "")
                        break
                if _loc:
                    _found["location"] = _loc
                applied.append(f"「{_item}」到了{_owner}手中")
                changed = True
            elif _to.startswith("scene:"):
                _scene_name = _to[6:].strip()
                _found["holder"] = ""
                _found["carried"] = False
                _found["location"] = _scene_name
                applied.append(f"「{_item}」出现在{_scene_name}")
                changed = True
            elif _to.startswith("player:"):
                # 移动到玩家背包
                _new = copy.deepcopy(_found)
                new_props[:] = [p for p in new_props if not (isinstance(p, dict) and p.get("name") == _item)]
                for _sname, _sdef in scenes.items():
                    if isinstance(_sdef, dict) and isinstance(_sdef.get("items"), list):
                        _sdef["items"] = [it for it in _sdef["items"] if not (isinstance(it, dict) and it.get("name") == _item)]
                if not any(isinstance(it, dict) and it.get("name") == _item for it in player_items):
                    player_items.append({"name": _item, "desc": _new.get("desc", "")})
                applied.append(f"「{_item}」到了玩家手中")
                changed = True
                scenes_changed = True
                player_items_changed = True
        elif etype == "lock_break":
            _scene_name = str(ef.get("scene", "") or "").strip()
            if _scene_name in scenes:
                if isinstance(scenes.get(_scene_name), dict):
                    scenes[_scene_name]["locked"] = False
                    scenes[_scene_name].pop("lock_mode", None)
                    scenes[_scene_name].pop("key_name", None)
                    scenes[_scene_name].pop("bio_holder", None)
                applied.append(f"{_scene_name}的门禁被破坏")
                changed = True
                scenes_changed = True
                if _scene_name not in opened:
                    opened.append(_scene_name)
        elif etype == "item_remove":
            _item = str(ef.get("item", "") or "").strip()
            # remove from props (in-place, so caller's new_props is updated)
            new_props[:] = [p for p in new_props if not (isinstance(p, dict) and p.get("name") == _item)]
            # remove from scenes
            for _sname, _sdef in scenes.items():
                if isinstance(_sdef, dict) and isinstance(_sdef.get("items"), list):
                    _sdef["items"] = [it for it in _sdef["items"]
                                      if not (isinstance(it, dict) and it.get("name") == _item)]
            applied.append(f"「{_item}」消失了")
            changed = True
            scenes_changed = True
            # remove from player_items
            if isinstance(player_items, list):
                _before = len(player_items)
                player_items[:] = [it for it in player_items if not (isinstance(it, dict) and it.get("name") == _item) and not (isinstance(it, str) and it.strip() == _item)]
                if len(player_items) != _before:
                    player_items_changed = True
        elif etype == "item_add":
            _item = str(ef.get("item", "") or "").strip()
            _to = str(ef.get("to", "") or "").strip()
            _src = None
            _src_idx = None
            for i, p in enumerate(new_props):
                if isinstance(p, dict) and p.get("name") == _item:
                    _src = p
                    _src_idx = i
                    break
            if _src is None:
                continue
            # Key safety: cannot add a key to the scene that requires it (would lock forever)
            _target_scene = _to[6:].strip() if _to.startswith("scene:") else ""
            _is_key_for_target = False
            if _target_scene and _target_scene in scenes:
                for _sname, _sdef in scenes.items():
                    if isinstance(_sdef, dict) and str(_sdef.get("key_name", "")).strip() == _item and _sname == _target_scene:
                        _is_key_for_target = True
            if _is_key_for_target:
                applied.append(f"「{_item}」无法转移到需要它的场景")
                continue
            _new_item = copy.deepcopy(_src)
            # Move: remove source from new_props and scene items BEFORE adding target
            # (avoids self-deletion when source scene == target scene)
            if _src_idx is not None and _src_idx < len(new_props):
                del new_props[_src_idx]
            for _sname, _sdef in list(scenes.items()):
                if isinstance(_sdef, dict) and isinstance(_sdef.get("items"), list):
                    _sdef["items"] = [it for it in _sdef["items"] if not (isinstance(it, dict) and it.get("name") == _item)]
            _skip_tail = False
            if _to.startswith("npc:"):
                _owner = _to[4:].strip()
                _new_item["holder"] = _owner
                _new_item["carried"] = True
                _loc = ""
                for _nid2, _ninfo2 in npcs.items():
                    if _ninfo2.get("name") == _owner:
                        _loc = npcs_patch.get(_nid2, {}).get("location") or _ninfo2.get("location", "")
                        break
                if _loc:
                    _new_item["location"] = _loc
            elif _to.startswith("scene:"):
                _scene_name = _to[6:].strip()
                _new_item["holder"] = ""
                _new_item["carried"] = False
                _new_item["location"] = _scene_name
                if isinstance(scenes.get(_scene_name), dict):
                    scenes[_scene_name].setdefault("items", [])
                    if not any(isinstance(it, dict) and it.get("name") == _item for it in scenes[_scene_name]["items"]):
                        scenes[_scene_name]["items"].append({"name": _item, "desc": _new_item.get("desc", "")})
                scenes_changed = True
            elif _to.startswith("player:"):
                _new_item["holder"] = ""
                _new_item["carried"] = True
                if not any(isinstance(it, dict) and it.get("name") == _item for it in player_items):
                    player_items.append({"name": _item, "desc": _new_item.get("desc", "")})
                player_items_changed = True
                applied.append(f"「{_item}」到了玩家手中")
                changed = True
                _skip_tail = True
            if not _skip_tail:
                new_props.append(_new_item)
                applied.append(f"「{_item}」出现了")
                changed = True
        elif etype == "scene_lock_change":
            _scene_name = str(ef.get("scene", "") or "").strip()
            _mode = str(ef.get("lock_mode", "") or "").strip()
            if _scene_name in scenes and isinstance(scenes.get(_scene_name), dict):
                # Do not lock an already opened/passable scene
                if _mode and _scene_name in opened:
                    applied.append(f"{_scene_name}已打开, 无法重新上锁")
                    continue
                if _mode:
                    scenes[_scene_name]["locked"] = True
                    scenes[_scene_name]["lock_mode"] = _mode
                    if _scene_name in opened:
                        opened.remove(_scene_name)
                else:
                    scenes[_scene_name]["locked"] = False
                    scenes[_scene_name].pop("lock_mode", None)
                    scenes[_scene_name].pop("key_name", None)
                    scenes[_scene_name].pop("bio_holder", None)
                    if _scene_name not in opened:
                        opened.append(_scene_name)
                applied.append(f"{_scene_name}的门禁状态变化")
                changed = True
                scenes_changed = True
        elif etype == "item_modify":
            _item = str(ef.get("item", "") or "").strip()
            _fields = ef.get("fields") if isinstance(ef.get("fields"), dict) else {}
            _allowed = {"desc", "locked", "lock_mode", "key_name", "bio_holder"}
            _found = None
            for p in new_props:
                if isinstance(p, dict) and p.get("name") == _item:
                    _found = p
                    break
            if _found is not None:
                for _k, _v in _fields.items():
                    if _k in _allowed:
                        _found[_k] = _v
                applied.append(f"「{_item}」属性变化")
                changed = True
            # also update scene items desc if present
            for _sname, _sdef in scenes.items():
                if isinstance(_sdef, dict) and isinstance(_sdef.get("items"), list):
                    for _it in _sdef["items"]:
                        if isinstance(_it, dict) and _it.get("name") == _item:
                            if "desc" in _fields:
                                _it["desc"] = _fields["desc"]
                            scenes_changed = True
    return applied, changed, scenes_changed, player_items_changed


def _check_conditions(conds, state, props_override=None):
    if isinstance(conds, dict):
        conds = [conds]
    if not isinstance(conds, list) or not conds:
        return True, ""
    for c in conds:
        ok, reason = _check_condition(c, state, props_override)
        if not ok:
            return False, reason
    return True, ""


def _clear_event_plans(npcs_patch, ev):
    if not isinstance(ev, dict):
        return
    ids = set()
    init = str(ev.get("initiator", "") or "").strip()
    if init:
        ids.add(init)
    for ex in (ev.get("executors") or []):
        exs = str(ex).strip()
        if exs and exs != "player":
            ids.add(exs)
    for nid in ids:
        npcs_patch.setdefault(nid, {})["short_term_plan"] = {}


def apply_time_events(state: AgentState, thread_id: str = "") -> dict:
    timed_events = state.get("timed_events") or []
    fired = list(state.get("fired_time_events") or [])
    current_phase = state.get("time_phase") or state.get("time_start", "清晨")
    npcs = state.get("npcs") or {}
    props = state.get("props") or []
    scenes = copy.deepcopy(state.get("scenes") or {})
    player_items = list(state.get("player_items") or [])
    opened = list(state.get("opened_scenes") or [])

    new_fired = []
    sys_msgs = []
    world_evt_msgs = []
    npcs_patch = {}
    new_props = copy.deepcopy(props)
    props_changed = False
    scenes_changed = False
    player_items_changed = False

    for ev in timed_events:
        if not isinstance(ev, dict):
            continue
        evt_id = str(ev.get("id", "") or "").strip()
        if not evt_id or evt_id in fired or evt_id in new_fired:
            continue
        deadline = str(ev.get("deadline_phase") or "").strip()
        if deadline != current_phase:
            continue

        _trigger = ev.get("trigger") if isinstance(ev.get("trigger"), dict) else {}
        _conds = _trigger.get("conditions") if isinstance(_trigger.get("conditions"), list) else []
        ok, reason = _check_conditions(_conds, state, new_props)
        if not ok:
            _failure = ev.get("failure") if isinstance(ev.get("failure"), dict) else {}
            _fail_effects = _failure.get("effects") if isinstance(_failure.get("effects"), list) else []
            _, _fail_changed, _fsc, _fpic = _apply_effects(
                _fail_effects, npcs, npcs_patch, new_props, scenes, opened, player_items,
            )
            if _fail_changed:
                props_changed = True
            if _fsc:
                scenes_changed = True
            if _fpic:
                player_items_changed = True
            world_evt_msgs.append(f"【计划失败·{deadline}】{reason}，计划未发生")
            _of = str(_failure.get("outcome", "") or "").strip()
            if _of:
                world_evt_msgs.append(f"【结果·{deadline}】{_of}")
            _initiator = str(ev.get("initiator", "") or "").strip()
            if _initiator and _initiator in npcs:
                write_npc_long_term_memory(
                    thread_id, _initiator, "intent",
                    f"我制定的计划失败了：{reason}",
                    {"kind": "short_plan_failed", "tick": int(state.get("world_tick") or 0)}
                )
            new_fired.append(evt_id)
            _clear_event_plans(npcs_patch, ev)
            continue

        _success = ev.get("success") if isinstance(ev.get("success"), dict) else {}
        ev_effects = _success.get("effects") if isinstance(_success.get("effects"), list) else []
        ev_applied_effects, _chg, _sc, _pic = _apply_effects(ev_effects, npcs, npcs_patch, new_props, scenes, opened, player_items)
        if _chg:
            props_changed = True
        if _sc:
            scenes_changed = True
        if _pic:
            player_items_changed = True

        _clear_event_plans(npcs_patch, ev)

        ev_hint = str(ev.get("hint", "") or "").strip()
        _effect_summary = "；".join(ev_applied_effects) if ev_applied_effects else "环境悄然变化"
        world_evt_msgs.append(f"【大事·{deadline}】{str(ev.get('scene', '')).strip()}：{_effect_summary}")
        _os = str(_success.get("outcome", "") or "").strip()
        if _os:
            world_evt_msgs.append(f"【结果·{deadline}】{_os}")
        _initiator = str(ev.get("initiator", "") or "").strip()
        if _initiator and _initiator in npcs:
            _success_text = "我制定的计划成功了"
            if _os:
                _success_text += f"：{_os}"
            write_npc_long_term_memory(
                thread_id, _initiator, "intent",
                _success_text,
                {"kind": "short_plan_success", "tick": int(state.get("world_tick") or 0)}
            )
        if ev_hint:
            sys_msgs.append(ev_hint)
        new_fired.append(evt_id)

    out = {}
    if new_fired:
        out["fired_time_events"] = list(dict.fromkeys((state.get("fired_time_events") or []) + new_fired))
    if npcs_patch:
        out["npcs"] = npcs_patch
    if scenes_changed:
        out["scenes"] = scenes
    if props_changed:
        out["props"] = new_props
    if player_items_changed:
        out["player_items"] = player_items
    if opened != (state.get("opened_scenes") or []):
        out["opened_scenes"] = opened
    if world_evt_msgs:
        # 将重大世界事件登记到世界流程记忆（不再输出 world_events 字段）
        for msg in world_evt_msgs:
            if msg:
                write_world_memory(
                    thread_id, "system", "system_event",
                    msg,
                    {"kind": "time_event", "tick": int(state.get("world_tick") or 0)}
                )
        # 将重大世界事件注入全体 NPC 的 cognition.fact（全体 NPC 共享世界事实）
        fact_npcs_patch = {}
        for nid, info in npcs.items():
            if not isinstance(info, dict):
                continue
            cog = info.get("cognition") or []
            if not isinstance(cog, list):
                cog = []
            ex = {str(c.get("content", "")) for c in cog if isinstance(c, dict)}
            nc = list(cog)
            ad = False
            for msg in world_evt_msgs:
                if msg and msg not in ex:
                    nc.append({"type": "fact", "content": msg})
                    ex.add(msg)
                    ad = True
            if ad:
                fact_npcs_patch[nid] = {"cognition": nc}
        if fact_npcs_patch:
            for nid, patch in fact_npcs_patch.items():
                if nid in npcs_patch:
                    npcs_patch[nid].update(patch)
                else:
                    npcs_patch[nid] = patch
    if sys_msgs:
        out["history"] = [{"speaker": "system", "content": m} for m in sys_msgs]
    return out
