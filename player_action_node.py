"""玩家动作引擎节点：player_action_node —— 合并 action_engine 与 item_node。

本文件整合了原 action_node.py 与 item_node.py 的全部玩家侧物理动作逻辑，
保留两个独立入口函数，供 graph.py 路由直接调用，无需修改 graph.py。

前端需要发送的指令格式（后端仅识别以下指令，其余指令返回失败提示）：
1) 场景移动：
   - 发送：!去 <场景名>
   - 后端：目标场景名需与 available_scenes 精确匹配；门禁锁会校验钥匙/生物验证，缺凭证则移动失败。
2) 调查（背包查看 / 场景拾取）：
   - 发送：!调查 <物品名>
   - 后端：物品在背包中则查看 desc（锁定则提示缺什么）；物品在当前场景则拾取到背包（不主动开锁，锁定物品保持锁定）。
3) 打开（仅背包物品开锁）：
   - 发送：!打开 <物品名>
   - 后端：只针对背包里已有的锁定物品；能开就展示完整 desc 并解锁，开不了就提示还缺什么。
4) 偷窃：
   - 发送：!偷 <NPC名>
   - 后端：锁定目标 NPC 后随机偷其一件可偷物品；排除生物锁物品和个人生物凭证类物品（工牌、身份证、指纹等）。

直接上游：graph route_next。
直接下游：item_node / contest_node。
只返回 state.py 已有的字段，不新增字段。
"""
import copy
import random
import re

from state import AgentState
from item_utils import (
    is_locked, lock_mode_of, key_name_of, bio_holder_of,
    unlock_missing, unlock_hint, can_acquire,
)
from utils import _get_item_names, _upsert_item
from parsing import _parse_steal_cmd
from memory_store import write_npc_long_term_memory
from world_memory_store import write_world_memory


_STEAL_RE = re.compile(r"^偷")

_CRED_WORDS = ("工牌", "员工卡", "工作证", "门禁卡", "身份证", "证件", "指纹", "虹膜", "声纹", "瞳孔", "DNA", "血液", "唾液", "毛发", "眼角膜", "视网膜")


def _strip_exclamations(msg: str) -> str:
    return (msg or "").lstrip().lstrip("!").strip()


def _match_avail(target: str, avail: list) -> str | None:
    """精确匹配可用场景（与 NPC 侧一致，不再模糊子串匹配）。"""
    target = (target or "").strip(" ，,、")
    if not target:
        return None
    for s in (avail or []):
        if str(s).strip() == target:
            return s
    return None


def is_steal_cmd(msg: str) -> bool:
    """路由判断：消息是否为偷窃指令。graph.py 调用此函数决定是否进入 item_node。"""
    s = (msg or "").lstrip()
    if not s.startswith("!"):
        return False
    return bool(re.match(r"偷", s[1:].strip()))


def _find_prop(props: list, name: str, holder: str | None = None):
    for p in props:
        if str(p.get("name", "")).strip() != name:
            continue
        if holder is not None and str(p.get("holder", "")).strip() != holder:
            continue
        return p
    return None


def _is_stealable(p: dict, scene_npc_names: set) -> bool:
    if not p or not p.get("name") or p.get("holder") not in scene_npc_names:
        return False
    _txt = f"{p.get('name','')} {p.get('desc','')}"
    return not any(w in _txt for w in _CRED_WORDS)


# ============================================================
# 入口 1：action_engine —— 移动 / 调查 / 打开
# ============================================================
async def action_engine(state: AgentState, config=None) -> dict:
    msg = state.get("user_msg", "")
    scene = state.get("current_scene", "未知")
    scenes = copy.deepcopy(state.get("scenes") or {})
    new_items = copy.deepcopy(state.get("player_items") or [])
    sys_replies = []
    ui_events = []
    new_scene = scene
    avail = state.get("available_scenes", [])
    opened = list(state.get("opened_scenes") or [])
    props = [dict(p) for p in (state.get("props") or [])]
    desc_map = dict(state.get("item_desc_map") or {})
    npcs = state.get("npcs") or {}

    thread_id = ""
    if isinstance(config, dict):
        thread_id = (config.get("configurable") or {}).get("thread_id", "")
    else:
        try:
            thread_id = getattr(getattr(config, "configurable", None), "thread_id", "") or ""
        except Exception:
            thread_id = ""

    stripped_msg = _strip_exclamations(msg)
    _act_type = "unknown"
    _target = ""
    _action_done = False

    # ==== 移动：!去 / ！去 ====
    if stripped_msg.startswith("去"):
        target = stripped_msg[1:].strip()
        _act_type = "move"
        _target = target
        hit = _match_avail(target, avail)
        if hit:
            sdef = scenes.get(hit, {})
            _enter = False
            _opened_now = False
            if hit in opened:
                _enter = True
            elif sdef.get("locked"):
                _missing = unlock_missing(sdef, new_items, props, npcs, scene)
                if _missing:
                    sys_replies.append(f"门锁着，还缺{'、'.join(_missing)}，无法进入 {hit}。")
                else:
                    opened.append(hit)
                    _enter = True
                    _opened_now = True
            else:
                _enter = True
            if _enter:
                new_scene = hit
                ui_events.append({"type": "scene_transition", "from_scene": scene, "to_scene": hit, "motion": "walk"})
                sys_replies.append(f"{'门已打开，你来到了' if _opened_now else '你来到了'} {hit}。")
                _scene_desc = str(sdef.get("desc", "") or "").strip()
                if _scene_desc:
                    sys_replies.append(_scene_desc)
                _action_done = True
        else:
            sys_replies.append(f"这里没有叫 {target} 的地方。可去：{'、'.join(avail) or '（无）'}")

    # ==== 调查：只做背包查看 + 场景拾取，不主动开锁 ====
    elif stripped_msg.startswith("调查"):
        verb = "调查"
        loc = stripped_msg[len(verb):].strip().strip(" ，,、")
        _act_type = "investigate"
        _target = loc

        if not loc:
            sys_replies.append("你想调查什么？输入「调查 物品名」或「调查 场景名」。")
        elif loc in avail and loc != scene:
            sys_replies.append(f"你不在 {loc}，没法调查那里。去其他场景请用「去 {loc}」。")
        elif loc in avail and loc == scene:
            loc = ""

        if not sys_replies:
            # 1. 调查背包已有物品
            if loc and loc in _get_item_names(new_items):
                _target_item = next(
                    (it for it in new_items if (it.get("name") if isinstance(it, dict) else it) == loc), None
                )
                _locked = isinstance(_target_item, dict) and bool(_target_item.get("locked"))
                _d = str((_target_item.get("desc", "") if isinstance(_target_item, dict) else "") or "").strip()
                if not _d:
                    _d = str(desc_map.get(loc, "") or "").strip()
                if _locked:
                    _missing = unlock_missing(_target_item, new_items, props, None, "")
                    if _missing:
                        sys_replies.append(f"「{loc}」还缺{'、'.join(_missing)}才能打开。")
                    else:
                        # 已具备开锁凭证，展示完整 desc
                        for _it in new_items:
                            if isinstance(_it, dict) and str(_it.get("name", "")).strip() == loc:
                                _full = str(desc_map.get(loc, "") or _d).strip()
                                _it["desc"] = _full
                                _it["locked"] = False
                                break
                        desc_map[loc] = _full
                        sys_replies.append(f"你打开了「{loc}」：{_full or '（里面是空的）'}")
                else:
                    sys_replies.append(f"「{loc}」：{_d or '用途不明'}")
                _action_done = True
            else:
                # 2. 调查场景物品（scenes.items + props 中未随身且在本场景的）→ 拾取到背包
                _s_items = (scenes.get(scene) or {}).get("items", []) if isinstance((scenes.get(scene) or {}).get("items"), list) else []
                cand = []
                for it in _s_items:
                    if isinstance(it, dict) and it.get("name"):
                        _d = dict(it)
                        _d.setdefault("location", scene)
                        cand.append(_d)
                for p in props:
                    if isinstance(p, dict) and p.get("name") and not p.get("carried") and p.get("location") == scene:
                        cand.append(dict(p))
                # 去重
                _seen = set()
                cand2 = []
                for it in cand:
                    if it.get("name") in _seen:
                        continue
                    _seen.add(it.get("name"))
                    cand2.append(it)
                cand = cand2

                sel = [it for it in cand if it["name"] == loc] if loc else cand
                if loc and not sel:
                    sys_replies.append(f"这里没有 {loc}。")
                elif not sel:
                    sys_replies.append(f"你把{scene}翻了个遍，没有更多发现。")
                else:
                    found_any = False
                    for it in sel:
                        it_name = it["name"]
                        desc = str(it.get("desc", "") or "").strip()
                        if it_name in _get_item_names(new_items):
                            continue
                        status, detail = can_acquire(it, npcs, new_items, props, scene)
                        if status == "free":
                            # 拾取到背包，不主动开锁，desc 原样保留
                            _upsert_item(new_items, it_name, desc=desc)
                            _si = (scenes.get(scene) or {}).get("items", [])
                            if isinstance(_si, list):
                                scenes[scene]["items"] = [x for x in _si if not (isinstance(x, dict) and x.get("name") == it_name)]
                            for _p in list(props):
                                if _p.get("name") == it_name:
                                    props.remove(_p)
                            desc_map[it_name] = desc
                            sys_replies.append(f"你拿走了「{it_name}」。")
                            found_any = True
                        elif status == "locked":
                            # 上锁，不主动开锁，放入背包但保持锁定，desc 显示解锁提示
                            _upsert_item(new_items, it_name, desc=unlock_hint(it))
                            _found_it = next((x for x in new_items if isinstance(x, dict) and x.get("name") == it_name), None)
                            if _found_it is not None:
                                _found_it["locked"] = True
                                _found_it["lock_mode"] = str(it.get("lock_mode") or "").strip()
                                _found_it["key_name"] = str(it.get("key_name") or "").strip()
                                _found_it["bio_holder"] = str(it.get("bio_holder") or "").strip()
                            _si = (scenes.get(scene) or {}).get("items", [])
                            if isinstance(_si, list):
                                scenes[scene]["items"] = [x for x in _si if not (isinstance(x, dict) and x.get("name") == it_name)]
                            for _p in list(props):
                                if _p.get("name") == it_name:
                                    props.remove(_p)
                            desc_map[it_name] = unlock_hint(it)
                            sys_replies.append(f"你拿走了「{it_name}」，{unlock_hint(it)}。")
                            found_any = True
                        elif status == "npc_present":
                            sys_replies.append(f"「{it_name}」被{detail}盯着，需要先把{detail}支走再拿。")
                            found_any = True
                        elif status == "unknown":
                            sys_replies.append(detail if detail else f"这里没有 {it_name}。")
                            found_any = True
                    if not found_any and loc:
                        sys_replies.append(f"你把{scene}翻了个遍，没有更多发现。")
                    if found_any:
                        _action_done = True

    # ==== 打开：只针对背包里已有的锁定物品，不处理场景物品拾取 ====
    elif stripped_msg.startswith("打开"):
        verb = "打开"
        loc = stripped_msg[len(verb):].strip().strip(" ，,、")
        _act_type = "investigate"
        _target = loc

        if not loc:
            sys_replies.append("你想打开什么？输入「打开 物品名」。")
        elif loc in avail:
            # 打开只针对背包物品，场景名不在此处处理
            sys_replies.append(f"「{loc}」是场景，无法直接打开。请使用「调查 {loc}」查看场景物品。")
        else:
            if loc and loc in _get_item_names(new_items):
                _target_item = next(
                    (it for it in new_items if (it.get("name") if isinstance(it, dict) else it) == loc), None
                )
                _locked = isinstance(_target_item, dict) and bool(_target_item.get("locked"))
                _d = str((_target_item.get("desc", "") if isinstance(_target_item, dict) else "") or "").strip()
                if not _d:
                    _d = str(desc_map.get(loc, "") or "").strip()
                if _locked:
                    _missing = unlock_missing(_target_item, new_items, props, None, "")
                    if _missing:
                        sys_replies.append(f"「{loc}」还缺{'、'.join(_missing)}才能打开。")
                    else:
                        # 已具备开锁凭证，展示完整 desc
                        for _it in new_items:
                            if isinstance(_it, dict) and str(_it.get("name", "")).strip() == loc:
                                _full = str(desc_map.get(loc, "") or _d).strip()
                                _it["desc"] = _full
                                _it["locked"] = False
                                break
                        desc_map[loc] = _full
                        sys_replies.append(f"你打开了「{loc}」：{_full or '（里面是空的）'}")
                else:
                    sys_replies.append(f"「{loc}」：{_d or '用途不明'}")
                _action_done = True
            else:
                # 打开同场景物品：先拾取再打开
                _s_items = (scenes.get(scene) or {}).get("items", []) if isinstance((scenes.get(scene) or {}).get("items"), list) else []
                cand = []
                for it in _s_items:
                    if isinstance(it, dict) and it.get("name") == loc:
                        _d = dict(it)
                        _d.setdefault("location", scene)
                        cand.append(_d)
                for p in props:
                    if isinstance(p, dict) and p.get("name") == loc and not p.get("carried") and p.get("location") == scene:
                        cand.append(dict(p))
                if cand:
                    it = cand[0]
                    it_name = it["name"]
                    desc = str(it.get("desc", "") or "").strip()
                    status, detail = can_acquire(it, npcs, new_items, props, scene)
                    if status == "free":
                        _upsert_item(new_items, it_name, desc=desc)
                        _si = (scenes.get(scene) or {}).get("items", [])
                        if isinstance(_si, list):
                            scenes[scene]["items"] = [x for x in _si if not (isinstance(x, dict) and x.get("name") == it_name)]
                        for _p in list(props):
                            if _p.get("name") == it_name:
                                props.remove(_p)
                        desc_map[it_name] = desc
                        sys_replies.append(f"你打开了「{it_name}」：{desc or '（里面是空的）'}")
                        _action_done = True
                    elif status == "locked":
                        _upsert_item(new_items, it_name, desc=unlock_hint(it))
                        _found_it = next((x for x in new_items if isinstance(x, dict) and x.get("name") == it_name), None)
                        if _found_it is not None:
                            _found_it["locked"] = True
                            _found_it["lock_mode"] = str(it.get("lock_mode") or "").strip()
                            _found_it["key_name"] = str(it.get("key_name") or "").strip()
                            _found_it["bio_holder"] = str(it.get("bio_holder") or "").strip()
                        _si = (scenes.get(scene) or {}).get("items", [])
                        if isinstance(_si, list):
                            scenes[scene]["items"] = [x for x in _si if not (isinstance(x, dict) and x.get("name") == it_name)]
                        for _p in list(props):
                            if _p.get("name") == it_name:
                                props.remove(_p)
                        _target_item = next((x for x in new_items if isinstance(x, dict) and x.get("name") == it_name), None)
                        _missing = unlock_missing(_target_item, new_items, props, None, "")
                        if _missing:
                            desc_map[it_name] = unlock_hint(it)
                            sys_replies.append(f"你拿走了「{it_name}」，{unlock_hint(it)}。")
                        else:
                            _full = str(desc_map.get(it_name, "") or desc).strip()
                            for _it in new_items:
                                if isinstance(_it, dict) and str(_it.get("name", "")).strip() == it_name:
                                    _it["desc"] = _full
                                    _it["locked"] = False
                                    break
                            desc_map[it_name] = _full
                            sys_replies.append(f"你打开了「{it_name}」：{_full or '（里面是空的）'}")
                        _action_done = True
                    elif status == "npc_present":
                        sys_replies.append(f"「{it_name}」被{detail}盯着，需要先把{detail}支走再拿。")
                    elif status == "unknown":
                        sys_replies.append(detail if detail else f"这里没有 {it_name}。")
                else:
                    sys_replies.append(f"你身上没有「{loc}」。")

    if not sys_replies:
        sys_replies.append(f"你把{scene}翻了个遍，没有更多发现。")

    if thread_id and _action_done:
        try:
            write_world_memory(thread_id, "player", "action", f"玩家执行了{_act_type}：{msg}", {"scene": scene, "target": _target, "tick": int(state.get("world_tick") or 0)})
        except Exception:
            pass

    return {
        "current_scene": new_scene,
        "player_items": new_items,
        "props": props,
        "item_desc_map": desc_map,
        "opened_scenes": opened,
        "scenes": scenes,
        "ui_events": ui_events,
        "last_player_action": {"action": _act_type, "target": _target, "scene": scene} if _action_done else None,
        "round_activity_scenes": list(dict.fromkeys([scene, new_scene] if _action_done else [scene])),
        "player_activity_scenes": list(dict.fromkeys([scene, new_scene] if _action_done else [scene])),
        "active_targets": [],
        "history": [
            {"speaker": "user", "content": msg},
            {"speaker": "system", "content": f"【系统】{' '.join(sys_replies)}"},
        ],
    }


# ============================================================
# 入口 2：item_node —— 偷窃
# ============================================================
async def item_node(state: AgentState, config=None) -> dict:
    thread_id = ""
    if isinstance(config, dict):
        thread_id = (config.get("configurable") or {}).get("thread_id", "")
    else:
        try:
            thread_id = getattr(getattr(config, "configurable", None), "thread_id", "") or ""
        except Exception:
            thread_id = ""
    scene = state.get("current_scene", "")
    npcs = state.get("npcs") or {}
    player_items = copy.deepcopy(state.get("player_items") or [])
    props = [dict(p) for p in (state.get("props") or [])]
    desc_map = dict(state.get("item_desc_map") or {})
    processed_steals = list(state.get("processed_steals") or [])
    steal_attempts = dict(state.get("steal_attempts") or {})
    sys_msgs = []
    ui_events = []
    contested_items = []

    scenes = state.get("scenes") or {}

    msg = state.get("user_msg", "")
    if is_steal_cmd(msg):
        _steal_sig = f"{scene}::{msg.strip()}::{int(state.get('world_tick') or 0)}"
        if _steal_sig in processed_steals:
            return {
                "player_items": player_items,
                "props": props,
                "item_desc_map": desc_map,
                "processed_steals": processed_steals,
                "steal_attempts": steal_attempts,
            }
        processed_steals.append(_steal_sig)
        if len(processed_steals) > 20:
            processed_steals = processed_steals[-20:]

        parsed_steal = _parse_steal_cmd(msg)
        npc_name = parsed_steal["npc_name"] if parsed_steal else ""

        _scene_npc_names = {
            info.get("name") for info in (state.get("npcs") or {}).values()
            if info.get("location") == scene
        }

        def _is_stealable_local(p):
            if not p or not p.get("name") or p.get("holder") not in _scene_npc_names:
                return False
            _txt = f"{p.get('name','')} {p.get('desc','')}"
            return not any(w in _txt for w in _CRED_WORDS)

        steal_target = None
        _matched_holder = ""

        if not npc_name:
            return {
                "history": [{"speaker": "system", "content": "【系统】偷窃必须指定 NPC：输入「偷 NPC名」。"}],
                "processed_steals": processed_steals,
                "steal_attempts": steal_attempts,
            }

        if npc_name not in _scene_npc_names:
            return {
                "history": [{"speaker": "system", "content": f"【系统】这里没有叫「{npc_name}」的人，无法偷窃。"}],
                "processed_steals": processed_steals,
                "steal_attempts": steal_attempts,
            }

        _cands = [p for p in props if _is_stealable_local(p) and p.get("holder") == npc_name]
        if _cands:
            _pick = random.choice(_cands)
            steal_target = _pick.get("name")
            _matched_holder = _pick.get("holder", "")

        if not steal_target:
            return {
                "history": [{"speaker": "system", "content": f"【系统】{npc_name}身上没什么可偷的东西。"}],
                "processed_steals": processed_steals,
                "steal_attempts": steal_attempts,
            }

        tp = next((p for p in props if p.get("name") == steal_target), None)
        holder = (tp or {}).get("holder", "") or _matched_holder
        holder_npc = next((nid for nid, info in (state.get("npcs") or {}).items() if info.get("name") == holder), None)
        holder_info = (state.get("npcs") or {}).get(holder_npc, {}) if holder_npc else {}
        aff = int(holder_info.get("affection", 50))
        attempts = steal_attempts.get(steal_target, 0) + 1
        steal_attempts[steal_target] = attempts
        PITY = 5
        if attempts >= PITY:
            success = True
        else:
            base = 0.2 + aff / 500.0
            base = min(0.7, max(0.05, base))
            success = random.random() < base

        world_tick = int(state.get("world_tick") or 0)

        if success:
            tp = next((p for p in props if p.get("name") == steal_target), None)

            if tp is not None and tp.get("locked"):
                # 锁定物品：偷到但保持锁定进背包，锁字段保留
                _found_it = next((x for x in player_items if isinstance(x, dict) and x.get("name") == steal_target), None)
                if _found_it is None:
                    player_items.append({
                        "name": steal_target,
                        "desc": unlock_hint(tp),
                        "locked": True,
                        "lock_mode": lock_mode_of(tp),
                        "key_name": key_name_of(tp),
                        "bio_holder": bio_holder_of(tp),
                    })
                desc_map[steal_target] = str(tp.get("desc", "") or "").strip()
                # 从 NPC props 移除，物品归属转移到玩家背包
                props[:] = [p for p in props if p.get("name") != steal_target]
                sys_msgs.append(f"【系统】你偷到了「{steal_target}」，但它是锁着的（{unlock_hint(tp)}）。")
                steal_attempts[steal_target] = 0
                ui_events.append({"type": "item_acquired", "item": steal_target})
                contested_items.append({"item": steal_target, "source": "player"})
                write_world_memory(
                    thread_id, "player", "action",
                    f"玩家偷到了「{steal_target}」，但它是锁着的（{unlock_hint(tp)}）。",
                    {"scene": scene, "target": steal_target, "kind": "steal", "tick": world_tick}
                )
            else:
                # 无锁物品：直接进入玩家背包
                sys_msgs.append(f"【系统】你成功偷到了「{steal_target}」，它已进入背包。")
                if tp is not None:
                    desc = str(tp.get("desc", "") or "").strip()
                    _upsert_item(player_items, steal_target, desc=desc)
                    desc_map[steal_target] = desc
                    # 从 NPC props 移除，物品归属转移到玩家背包
                    props[:] = [p for p in props if p.get("name") != steal_target]
                steal_attempts[steal_target] = 0
                ui_events.append({"type": "item_acquired", "item": steal_target})
                contested_items.append({"item": steal_target, "source": "player"})
                write_world_memory(
                    thread_id, "player", "action",
                    f"玩家成功偷到了「{steal_target}」，它已进入背包。",
                    {"scene": scene, "target": steal_target, "kind": "steal", "tick": world_tick}
                )

            out = {
                "player_items": player_items,
                "props": props,
                "item_desc_map": desc_map,
                "processed_steals": processed_steals,
                "steal_attempts": steal_attempts,
                "last_player_action": {"action": "steal", "target": steal_target, "scene": scene},
                "active_targets": [],
                "contested_items": contested_items,
                "history": [{"speaker": "system", "content": "【系统】" + "\n".join(sys_msgs)}] if sys_msgs else None,
            }
        else:
            # 偷窃失败：扣好感，返回 NPC 反应
            penalty = 15 if aff < 50 else 8 if aff < 80 else 3
            npcs_patch = {}
            if holder_npc:
                npcs_patch = {holder_npc: {"affection": max(-100, int(holder_info.get("affection", 50)) - penalty)}}
            sys_msgs.append(f"【系统】偷窃「{steal_target}」失败，{holder}似乎有所察觉。")
            if holder_npc:
                try:
                    write_npc_long_term_memory(
                        thread_id, holder_npc, "action",
                        f"玩家想偷我的{steal_target}，但被我察觉了",
                        {"scene": scene, "target": steal_target, "kind": "steal_failed", "reason": "detected", "tick": int(state.get("world_tick") or 0)}
                    )
                except Exception:
                    pass
            ui_events.append({"type": "action_feedback", "target": holder, "action": "steal_failed", "shake_screen": True})
            # 将偷窃失败登记到世界流程记忆（不依赖 world_events 字段）
            steal_fail_msg = f"玩家试图偷窃「{steal_target}」失败，{holder}产生警觉"
            write_world_memory(
                thread_id, "player", "action",
                steal_fail_msg,
                {"scene": scene, "target": steal_target, "kind": "steal_failed", "tick": int(state.get("world_tick") or 0)}
            )
            # 将偷窃失败写入全体 NPC 的 cognition.fact（不依赖 world_events 字段）
            for _nid, _info in (npcs or {}).items():
                if not isinstance(_info, dict):
                    continue
                _cog = list(_info.get("cognition") or [])
                if not isinstance(_cog, list):
                    _cog = []
                _ex = {str(c.get("content", "")) for c in _cog if isinstance(c, dict)}
                if steal_fail_msg and steal_fail_msg not in _ex:
                    _cog.append({"type": "fact", "content": steal_fail_msg})
                if _nid in npcs_patch:
                    npcs_patch[_nid]["cognition"] = _cog
                else:
                    npcs_patch[_nid] = {"cognition": _cog}
            try:
                from config import actor_llm
                from langchain_core.messages import HumanMessage
                _p = f"你是{holder}，性格{holder_info.get('personality','')}，外貌{holder_info.get('appearance','')}。"
                _p += f"对玩家好感度{aff}。玩家试图偷你的{steal_target}但失败了，用一句话反应（40字内），好感低时更愤怒。"
                r = await actor_llm.ainvoke([HumanMessage(content=_p)])
                npc_reply = (r.content or "").strip()
            except Exception:
                npc_reply = "（没有说话。）"
            out = {
                "player_items": player_items,
                "props": props,
                "item_desc_map": desc_map,
                "processed_steals": processed_steals,
                "steal_attempts": steal_attempts,
                "npcs": npcs_patch,
                "ui_events": ui_events,
                "history": [
                    {"speaker": "user", "content": msg},
                    {"speaker": holder_npc or "system", "content": npc_reply},
                    {"speaker": "system", "content": "【系统】" + "\n".join(sys_msgs)},
                ],
                "analysis_counter": int(state.get("analysis_counter") or 0) + 1,
                "run_story": True,
                "last_player_action": {"action": "steal", "target": steal_target, "scene": scene},
                "active_targets": [],
            }

        if ui_events:
            out["ui_events"] = ui_events
        return out

    # 非偷窃指令，返回空（由其他节点处理）
    return {
        "player_items": player_items,
        "props": props,
        "item_desc_map": desc_map,
        "processed_steals": processed_steals,
        "steal_attempts": steal_attempts,
    }
