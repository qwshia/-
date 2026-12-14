"""Turn a short_plan intent into a deadline-based world event.

The event is evaluated against the world snapshot when its deadline phase arrives.
"""

from langchain_core.runnables import RunnableConfig
from langchain_core.messages import HumanMessage

from config import world_llm
from state import AgentState
from utils import _parse_json
from constants import VALID_TIME_PHASES as TIME_PHASES
from constants import VALID_STATUSES
from memory_store import write_npc_long_term_memory
from short_plan_prompt_builder import build_short_plan_prompt
from world_memory_store import write_world_memory


def _extract_phase(value):
    phase = str(value or "").strip()
    if phase in TIME_PHASES:
        return phase
    for candidate in TIME_PHASES:
        if phase.endswith(candidate):
            return candidate
    return phase


def _phase_forward_dist(start, target):
    if start not in TIME_PHASES or target not in TIME_PHASES:
        return -1
    return (TIME_PHASES.index(target) - TIME_PHASES.index(start)) % len(TIME_PHASES)


def _content_item_names(items):
    names = set()
    for item in items or []:
        if not isinstance(item, dict):
            continue
        content = item.get("content")
        if not isinstance(content, list):
            continue
        for child in content:
            if isinstance(child, dict) and "text" in child:
                continue
            name = child.get("name") if isinstance(child, dict) else child
            name = str(name or "").strip()
            if name:
                names.add(name)
    return names


def _collect_known_items(scenes, props, initial_items):
    known = set()
    for prop in props or []:
        if isinstance(prop, dict) and prop.get("name"):
            known.add(str(prop["name"]).strip())
    for item in initial_items or []:
        name = item.get("name") if isinstance(item, dict) else item
        name = str(name or "").strip()
        if name:
            known.add(name)
    for scene in (scenes or {}).values():
        if not isinstance(scene, dict):
            continue
        items = scene.get("items") or []
        for item in items:
            if isinstance(item, dict) and item.get("name"):
                known.add(str(item["name"]).strip())
        known.update(_content_item_names(items))
    known.update(_content_item_names(props or []))
    return known


def _npc_name(npcs, nid):
    info = npcs.get(nid) if isinstance(npcs, dict) else None
    if isinstance(info, dict):
        return str(info.get("name", nid) or nid).strip()
    return str(nid).strip()


def _clean_effects(effects, scenes, npcs, props, initial_items):
    if not isinstance(effects, list):
        return []
    npc_id_by_name = {str(info.get("name", "")).strip(): nid
                      for nid, info in (npcs or {}).items()
                      if isinstance(info, dict) and info.get("name")}
    prop_by_name = {str(p["name"]).strip(): p for p in (props or [])
                    if isinstance(p, dict) and p.get("name")}
    valid = []
    for effect in effects:
        if not isinstance(effect, dict):
            continue
        etype = str(effect.get("type", "") or "").strip()
        if etype == "scene_desc_change":
            sname = str(effect.get("scene", "") or "").strip()
            desc = str(effect.get("desc", "") or "").strip()
            if sname in scenes and desc:
                valid.append({"type": "scene_desc_change", "scene": sname, "desc": desc})
        elif etype == "npc_status_change":
            nid2 = str(effect.get("npc_id", "") or "").strip()
            st = str(effect.get("status", "") or "").strip().lower()
            if nid2 in npcs and st in VALID_STATUSES:
                valid.append({"type": "npc_status_change", "npc_id": nid2, "status": st})
        elif etype == "item_move":
            item_name = str(effect.get("item", "") or "").strip()
            target = str(effect.get("to", "") or "").strip()
            if item_name not in prop_by_name:
                continue
            if target.startswith("npc:"):
                owner = target[4:].strip()
                if owner not in npc_id_by_name:
                    continue
            elif target.startswith("scene:"):
                ts = target[6:].strip()
                if ts not in scenes:
                    continue
            else:
                continue
            valid.append({"type": "item_move", "item": item_name, "to": target})
        elif etype == "lock_break":
            scene_name = str(effect.get("scene", "") or "").strip()
            if scene_name in scenes:
                valid.append({"type": "lock_break", "scene": scene_name})
        elif etype == "item_remove":
            item_name = str(effect.get("item", "") or "").strip()
            if item_name in prop_by_name:
                valid.append({"type": "item_remove", "item": item_name})
        elif etype == "item_add":
            item_name = str(effect.get("item", "") or "").strip()
            target = str(effect.get("to", "") or "").strip()
            if item_name in prop_by_name:
                if target.startswith("npc:") or target.startswith("scene:"):
                    if target.startswith("scene:"):
                        _tscene = target[6:].strip()
                        _is_key_for = any(isinstance(s, dict) and str(s.get("key_name", "")).strip() == item_name and sn == _tscene for sn, s in scenes.items())
                        if _is_key_for:
                            continue
                    valid.append({"type": "item_add", "item": item_name, "to": target})
        elif etype == "scene_lock_change":
            scene_name = str(effect.get("scene", "") or "").strip()
            mode = str(effect.get("lock_mode", "") or "").strip()
            if scene_name in scenes:
                valid.append({"type": "scene_lock_change", "scene": scene_name, "lock_mode": mode})
        elif etype == "item_modify":
            item_name = str(effect.get("item", "") or "").strip()
            fields = effect.get("fields") if isinstance(effect.get("fields"), dict) else {}
            _allowed_fields = {"desc", "locked", "lock_mode", "key_name", "bio_holder"}
            fields = {k: v for k, v in fields.items() if k in _allowed_fields}
            if item_name in prop_by_name and fields:
                valid.append({"type": "item_modify", "item": item_name, "fields": fields})
    return valid


def _clean_condition(cond, scenes, npcs, props, initial_items):
    if not isinstance(cond, dict):
        return None
    known_items = _collect_known_items(scenes, props, initial_items)
    condition_npc_id = str(cond.get("npc_id", "") or "").strip()
    condition_scene = str(cond.get("at_scene", "") or "").strip()
    raw_items = cond.get("has_items") if isinstance(cond.get("has_items"), list) else []
    condition_items = [str(x).strip() for x in raw_items if str(x).strip()]
    raw_player_items = cond.get("player_has_items") if isinstance(cond.get("player_has_items"), list) else []
    condition_player_items = [str(x).strip() for x in raw_player_items if str(x).strip()]
    condition_goal_kw = str(cond.get("npc_goal_contains", "") or "").strip()

    condition_valid = True
    if condition_npc_id:
        if condition_npc_id not in npcs:
            condition_valid = False
        elif condition_scene and condition_scene not in scenes:
            condition_valid = False
        elif any(item not in known_items for item in condition_items):
            condition_valid = False
        elif condition_items:
            npc_name = str(npcs[condition_npc_id].get("name", "") or "").strip()
            held_items = {str(p.get("name", "")).strip() for p in (props or [])
                          if isinstance(p, dict) and p.get("holder") == npc_name}
            if any(item not in held_items for item in condition_items):
                condition_valid = False
    elif condition_items:
        condition_valid = False
    for _pitem in condition_player_items:
        if _pitem not in known_items:
            condition_valid = False
    if condition_goal_kw and not condition_npc_id:
        condition_valid = False
    if not condition_valid:
        return None
    return {
        "npc_id": condition_npc_id,
        "at_scene": condition_scene,
        "has_items": condition_items,
        "player_has_items": condition_player_items,
        "npc_goal_contains": condition_goal_kw,
    }


def _clean_effects(effects, scenes, npcs, props, initial_items):
    if not isinstance(effects, list):
        return []
    npc_id_by_name = {str(info.get("name", "")).strip(): nid
                      for nid, info in (npcs or {}).items()
                      if isinstance(info, dict) and info.get("name")}
    prop_by_name = {str(p["name"]).strip(): p for p in (props or [])
                    if isinstance(p, dict) and p.get("name")}
    valid = []
    for effect in effects:
        if not isinstance(effect, dict):
            continue
        etype = str(effect.get("type", "") or "").strip()
        if etype == "scene_desc_change":
            sname = str(effect.get("scene", "") or "").strip()
            desc = str(effect.get("desc", "") or "").strip()
            if sname in scenes and desc:
                valid.append({"type": "scene_desc_change", "scene": sname, "desc": desc})
        elif etype == "npc_status_change":
            nid2 = str(effect.get("npc_id", "") or "").strip()
            st = str(effect.get("status", "") or "").strip().lower()
            if nid2 in npcs and st in VALID_STATUSES:
                valid.append({"type": "npc_status_change", "npc_id": nid2, "status": st})
        elif etype == "item_move":
            item_name = str(effect.get("item", "") or "").strip()
            target = str(effect.get("to", "") or "").strip()
            if item_name not in prop_by_name:
                continue
            if target.startswith("npc:"):
                owner = target[4:].strip()
                if owner not in npc_id_by_name:
                    continue
            elif target.startswith("scene:"):
                ts = target[6:].strip()
                if ts not in scenes:
                    continue
            else:
                continue
            valid.append({"type": "item_move", "item": item_name, "to": target})
        elif etype == "lock_break":
            scene_name = str(effect.get("scene", "") or "").strip()
            if scene_name in scenes:
                valid.append({"type": "lock_break", "scene": scene_name})
        elif etype == "item_remove":
            item_name = str(effect.get("item", "") or "").strip()
            if item_name in prop_by_name:
                valid.append({"type": "item_remove", "item": item_name})
        elif etype == "item_add":
            item_name = str(effect.get("item", "") or "").strip()
            target = str(effect.get("to", "") or "").strip()
            if item_name in prop_by_name:
                if target.startswith("npc:") or target.startswith("scene:"):
                    if target.startswith("scene:"):
                        _tscene = target[6:].strip()
                        _is_key_for = any(isinstance(s, dict) and str(s.get("key_name", "")).strip() == item_name and sn == _tscene for sn, s in scenes.items())
                        if _is_key_for:
                            continue
                    valid.append({"type": "item_add", "item": item_name, "to": target})
        elif etype == "scene_lock_change":
            scene_name = str(effect.get("scene", "") or "").strip()
            mode = str(effect.get("lock_mode", "") or "").strip()
            if scene_name in scenes:
                valid.append({"type": "scene_lock_change", "scene": scene_name, "lock_mode": mode})
        elif etype == "item_modify":
            item_name = str(effect.get("item", "") or "").strip()
            fields = effect.get("fields") if isinstance(effect.get("fields"), dict) else {}
            _allowed_fields = {"desc", "locked", "lock_mode", "key_name", "bio_holder"}
            fields = {k: v for k, v in fields.items() if k in _allowed_fields}
            if item_name in prop_by_name and fields:
                valid.append({"type": "item_modify", "item": item_name, "fields": fields})
    return valid


def _clean_condition(cond, scenes, npcs, props, initial_items):
    if not isinstance(cond, dict):
        return None
    known_items = _collect_known_items(scenes, props, initial_items)
    condition_npc_id = str(cond.get("npc_id", "") or "").strip()
    condition_scene = str(cond.get("at_scene", "") or "").strip()
    raw_items = cond.get("has_items") if isinstance(cond.get("has_items"), list) else []
    condition_items = [str(x).strip() for x in raw_items if str(x).strip()]
    raw_player_items = cond.get("player_has_items") if isinstance(cond.get("player_has_items"), list) else []
    condition_player_items = [str(x).strip() for x in raw_player_items if str(x).strip()]
    condition_goal_kw = str(cond.get("npc_goal_contains", "") or "").strip()

    condition_valid = True
    if condition_npc_id:
        if condition_npc_id not in npcs:
            condition_valid = False
        elif condition_scene and condition_scene not in scenes:
            condition_valid = False
        elif any(item not in known_items for item in condition_items):
            condition_valid = False
        elif condition_items:
            npc_name = str(npcs[condition_npc_id].get("name", "") or "").strip()
            held_items = {str(p.get("name", "")).strip() for p in (props or [])
                          if isinstance(p, dict) and p.get("holder") == npc_name}
            if any(item not in held_items for item in condition_items):
                condition_valid = False
    elif condition_items:
        condition_valid = False
    for _pitem in condition_player_items:
        if _pitem not in known_items:
            condition_valid = False
    if condition_goal_kw and not condition_npc_id:
        condition_valid = False
    if not condition_valid:
        return None
    return {
        "npc_id": condition_npc_id,
        "at_scene": condition_scene,
        "has_items": condition_items,
        "player_has_items": condition_player_items,
        "npc_goal_contains": condition_goal_kw,
    }


def _clean_one_event(event, scenes, npcs, props, initial_items, current_phase):
    """Validate/clean a single timed event. Returns cleaned dict or None."""
    if not isinstance(event, dict):
        return None
    deadline_phase = _extract_phase(event.get("deadline_phase", ""))
    scene = str(event.get("scene", "") or "").strip()
    hint = str(event.get("hint", "") or "").strip()
    trigger = event.get("trigger") if isinstance(event.get("trigger"), dict) else {}
    success = event.get("success") if isinstance(event.get("success"), dict) else {}
    failure = event.get("failure") if isinstance(event.get("failure"), dict) else {}
    executors_raw = event.get("executors")
    targets_raw = event.get("targets")
    time_pressure_hint = str(event.get("time_pressure_hint", "") or "").strip()

    if deadline_phase not in TIME_PHASES:
        return None
    distance = _phase_forward_dist(current_phase, deadline_phase)
    if distance <= 0:
        return None
    if scene not in scenes:
        return None
    if not hint:
        return None

    raw_conditions = trigger.get("conditions") if isinstance(trigger.get("conditions"), list) else []
    cleaned_conditions = []
    for c in raw_conditions:
        cc = _clean_condition(c, scenes, npcs, props, initial_items)
        if cc is not None:
            cleaned_conditions.append(cc)
    if raw_conditions and not cleaned_conditions:
        return None

    success_effects = _clean_effects(success.get("effects"), scenes, npcs, props, initial_items)
    failure_effects = _clean_effects(failure.get("effects"), scenes, npcs, props, initial_items)
    success_outcome = str(success.get("outcome", "") or "").strip()
    failure_outcome = str(failure.get("outcome", "") or "").strip()

    valid_executors = []
    if isinstance(executors_raw, list):
        for ex in executors_raw:
            exs = str(ex).strip()
            if (exs == "player" or exs in npcs) and exs not in valid_executors:
                valid_executors.append(exs)
    valid_targets = []
    if isinstance(targets_raw, list):
        for t in targets_raw:
            ts = str(t).strip()
            if ts in npcs and ts not in valid_targets:
                valid_targets.append(ts)

    event_id = str(event.get("id", "") or "").strip() or "sp_1"

    return {
        "id": event_id,
        "deadline_phase": deadline_phase,
        "scene": scene,
        "trigger": {"conditions": cleaned_conditions},
        "success": {"effects": success_effects, "outcome": success_outcome},
        "failure": {"effects": failure_effects, "outcome": failure_outcome},
        "executors": valid_executors,
        "targets": valid_targets,
        "hint": hint,
        "time_pressure_hint": time_pressure_hint,
        "initiator": "",
    }


def _has_unfinished_short_plan(npcs, fired):
    fired_set = set(fired or [])
    for nid, info in (npcs or {}).items():
        if not isinstance(info, dict):
            continue
        sp = info.get("short_term_plan")
        if isinstance(sp, dict) and sp.get("event_id"):
            if sp["event_id"] not in fired_set:
                return True
    return False


def _count_unfinished_sp_events(timed_events, fired):
    fired_set = set(fired or [])
    cnt = 0
    for ev in (timed_events or []):
        if not isinstance(ev, dict):
            continue
        eid = str(ev.get("id", "") or "")
        if eid.startswith("sp_") and eid not in fired_set:
            cnt += 1
    return cnt


async def short_plan_node(state: AgentState, config: RunnableConfig = None) -> dict:
    intents = state.get("npc_intents") or []
    npcs = state.get("npcs") or {}
    scenes = state.get("scenes") or {}
    props = state.get("props") or []
    initial_items = state.get("player_items") or []
    current_phase = _extract_phase(state.get("time_phase") or state.get("time_start") or "清晨")
    truth_leads = state.get("truth_leads") or []
    fired = state.get("fired_time_events") or []
    existing_events = list(state.get("timed_events") or [])

    thread_id = ""
    if isinstance(config, dict):
        thread_id = config.get("configurable", {}).get("thread_id", "")
    else:
        try:
            thread_id = getattr(config, "configurable", {}).get("thread_id", "")
        except Exception:
            thread_id = ""

    npcs_patch = {}
    ui_events = []
    history_msgs = []
    new_events = []

    # Serial constraint: only one unfinished short-plan at a time
    serial_blocked = _has_unfinished_short_plan(npcs, fired) or _count_unfinished_sp_events(existing_events, fired) >= 1

    for entry in intents:
        if not isinstance(entry, dict):
            continue
        intent = entry.get("intent")
        if not isinstance(intent, dict):
            continue
        if str(intent.get("kind", "")).strip().lower() != "short_plan":
            continue

        nid = entry.get("npc_id")
        info = npcs.get(nid) if isinstance(npcs, dict) else None
        if not isinstance(info, dict):
            continue
        npc_name = _npc_name(npcs, nid)
        status = str(info.get("status", "alive") or "alive").strip().lower()
        if status == "dead":
            write_world_memory(
                thread_id, "system", "system_event",
                f"{npc_name}无法执行短期计划（状态：{status}）",
                {"scene": str(info.get("location", "") or ""), "kind": "short_plan_blocked", "tick": int(state.get("world_tick") or 0)}
            )
            npcs_patch.setdefault(nid, {})["current_intent"] = None
            continue

        target = str(intent.get("target", "") or "").strip()
        detail = str(intent.get("detail", "") or "").strip()

        # Serial / mutex: abort new short plan if one is unfinished
        if serial_blocked:
            write_world_memory(
                thread_id, "system", "system_event",
                f"{npc_name}的短期计划「{target}」因已有未完成计划而作废",
                {"scene": str(info.get("location", "") or ""), "kind": "short_plan_blocked", "tick": int(state.get("world_tick") or 0)}
            )
            npcs_patch.setdefault(nid, {})["current_intent"] = None
            continue
        if not target:
            write_world_memory(
                thread_id, "system", "system_event",
                f"{npc_name}的短期计划缺少内容，已忽略",
                {"scene": str(info.get("location", "") or ""), "kind": "short_plan_blocked", "tick": int(state.get("world_tick") or 0)}
            )
            npcs_patch.setdefault(nid, {})["current_intent"] = None
            continue

        # Mutex: NPC already has unfinished short_term_plan
        sp = info.get("short_term_plan")
        if isinstance(sp, dict) and sp.get("event_id") and sp["event_id"] not in set(fired or []):
            write_world_memory(
                thread_id, "system", "system_event",
                f"{npc_name}的短期计划「{target}」因已有未完成计划而作废",
                {"scene": str(info.get("location", "") or ""), "kind": "short_plan_blocked", "tick": int(state.get("world_tick") or 0)}
            )
            npcs_patch.setdefault(nid, {})["current_intent"] = None
            continue

        held_items = [str(p.get("name", "")).strip() for p in props
                      if isinstance(p, dict) and str(p.get("holder", "")).strip() == npc_name and p.get("name")]
        mem = info.get("memory") or {}
        if not isinstance(mem, dict):
            mem = {}
        recent_l1 = list(mem.get("l1") or [])[-5:]
        cognition = info.get("cognition") or []
        fears = info.get("fears") or []
        desires = info.get("desires") or []
        location = str(info.get("location", "") or "").strip()

        social_graph = state.get("social_graph")
        prompt = build_short_plan_prompt(
            nid=nid,
            info=info,
            npcs=npcs,
            scenes=scenes,
            props=props,
            target=target,
            detail=detail,
            current_phase=current_phase,
            social_graph=social_graph,
            thread_id=thread_id,
        )

        try:
            resp = await world_llm.ainvoke([HumanMessage(content=prompt)])
            parsed = _parse_json(resp.content)
        except Exception as e:
            print(f"[short_plan LLM失败] {nid}: {e}", flush=True)
            parsed = {}

        raw_events = parsed.get("timed_events") if isinstance(parsed, dict) else None
        time_pressure_hint = ""
        if isinstance(raw_events, list) and raw_events and isinstance(raw_events[0], dict):
            time_pressure_hint = str(raw_events[0].get("time_pressure_hint", "") or "").strip()

        if not isinstance(raw_events, list) or not raw_events:
            write_world_memory(
                thread_id, "system", "system_event",
                f"{npc_name}的短期计划未能生成有效事件",
                {"scene": str(info.get("location", "") or ""), "kind": "short_plan_blocked", "tick": int(state.get("world_tick") or 0)}
            )
            npcs_patch.setdefault(nid, {})["current_intent"] = None
            continue

        cleaned = _clean_one_event(
            raw_events[0] if isinstance(raw_events, list) and raw_events else {},
            scenes,
            npcs,
            props,
            initial_items,
            current_phase,
        )

        if cleaned is None:
            write_world_memory(
                thread_id, "system", "system_event",
                f"{npc_name}的短期计划未能生成有效事件",
                {"scene": str(info.get("location", "") or ""), "kind": "short_plan_blocked", "tick": int(state.get("world_tick") or 0)}
            )
            npcs_patch.setdefault(nid, {})["current_intent"] = None
            continue

        cleaned["initiator"] = nid

        # Unique id
        used_ids = {e.get("id") for e in existing_events} | {e.get("id") for e in new_events}
        base_id = str(cleaned.get("id", "") or "").strip() or f"sp_{nid}"
        if base_id in used_ids:
            suffix = 1
            while f"{base_id}_{suffix}" in used_ids:
                suffix += 1
            cleaned["id"] = f"{base_id}_{suffix}"
        else:
            cleaned["id"] = base_id
        new_events.append(cleaned)

        deadline = cleaned["deadline_phase"]

        plan_goal = target
        if detail:
            plan_goal = f"{target}（{detail}）"

        # 发起者：自己制定的计划
        npcs_patch.setdefault(nid, {})["short_term_plan"] = {
            "goal": plan_goal,
            "deadline_phase": deadline,
            "source": "short_plan",
            "event_id": cleaned["id"],
            "reason": detail,
            "time_pressure_hint": time_pressure_hint or f"你必须在{deadline or '近期'}前完成：{target}",
        }
        npcs_patch[nid]["current_intent"] = None

        # 执行者：executors 可含 NPC id 与 player；NPC 执行者写入计划（信息不对称）
        executors = cleaned.get("executors") or []
        for exec_nid in executors:
            if exec_nid == "player":
                ui_events.append({"type": "short_plan_assigned", "npc": "玩家", "event_id": cleaned["id"], "deadline": deadline})
                continue
            if exec_nid == nid:
                continue
            if exec_nid not in npcs:
                continue
            exec_npc_name = npcs.get(exec_nid, {}).get("name", exec_nid) if isinstance(npcs.get(exec_nid), dict) else exec_nid
            npcs_patch.setdefault(exec_nid, {})["short_term_plan"] = {
                "goal": target,
                "deadline_phase": deadline,
                "source": "short_plan_assigned",
                "event_id": cleaned["id"],
                "reason": "受委托执行：" + target,
                "time_pressure_hint": time_pressure_hint or f"你必须在{deadline or '近期'}前完成：{target}",
            }
            ui_events.append({"type": "short_plan_assigned", "npc": exec_npc_name, "event_id": cleaned["id"], "deadline": deadline})

        write_world_memory(
            thread_id, "system", "action",
            f"【短期计划】{npc_name}将「{target}」付诸行动，时限 {deadline or '未定'}。",
            {"scene": str(info.get("location", "") or ""), "target": target, "kind": "short_plan", "deadline": deadline or "", "tick": int(state.get("world_tick") or 0)}
        )
        ui_events.append({"type": "short_plan", "npc": npc_name, "event_id": cleaned["id"], "deadline": deadline})
        history_msgs.append(f"【系统】{npc_name}暗中定下计划：{target}（须在 {deadline or '近期'} 前完成）。")
        write_npc_long_term_memory(
            thread_id, nid, "intent",
            f"我制定了短期计划：{target}，截止时间：{deadline or '未定'}",
            {"scene": str(info.get("location", "") or ""), "target": target, "kind": "short_plan", "deadline": deadline or "", "tick": int(state.get("world_tick") or 0)}
        )

        # Mark serial blocked after first successful event this round
        serial_blocked = True

    out = {}
    if new_events:
        out["timed_events"] = existing_events + new_events
    if npcs_patch:
        out["npcs"] = npcs_patch
    if ui_events:
        out["ui_events"] = ui_events
    if history_msgs:
        out["history"] = [{"speaker": "system", "content": m} for m in history_msgs]
    return out
