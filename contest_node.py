"""Contest adjudication node: contest_node

位置：arbiter_node 之后，物品消费节点（npc_item_node / player_action_node / item_node）之前。
职责：
- 读取 state.player_intent（玩家 take 意图）和 state.npc_intents（NPC take 意图）。
- 只处理场景物品（state.scenes[scene].items[]），不处理 props / player_items。
- steal 意图（偷人身上物品）不参与 take 争抢；give 意图已由其他节点处理，此处忽略。
- 对同一场景物品的多方争抢（玩家vsNPC，或NPC vs NPC）调用 judge_llm 裁决。
- 支持多场景并发争抢：A 场景抢花瓶、B 场景抢杯子同时处理。
- 不直接修改物品状态，只输出：
    * 修正后的 npc_intents（获胜者保留，败者意图被删除，后续节点不再处理）
    * 修正后的 player_intent（若玩家败北，置为 None，后续节点不再处理）
    * contested_items 记录
    * npcs 状态标签（state_tags 字符串列表）
    * ui_events 提示
- 争抢事件写入剧本记忆（write_world_memory）。
- NPC 胜败写入各自长期记忆（write_npc_long_term_memory）。
"""
import json
import random

from langchain_core.messages import HumanMessage
from langchain_core.runnables import RunnableConfig

from config import judge_llm
from state import AgentState
from utils import _parse_json
from memory_store import write_npc_long_term_memory
from world_memory_store import write_world_memory


def _npc_name(npcs, nid):
    info = npcs.get(nid) if isinstance(npcs, dict) else None
    if isinstance(info, dict):
        return str(info.get("name", nid) or nid).strip()
    return str(nid).strip()


def _npc_blood(npcs, nid):
    info = npcs.get(nid) if isinstance(npcs, dict) else None
    if not isinstance(info, dict):
        return {}
    mem = info.get("memory") or {}
    if not isinstance(mem, dict):
        mem = {}
    return {
        "name": info.get("name", nid),
        "personality": info.get("personality", ""),
        "self_interest": info.get("self_interest", 50),
        "moral_boundary": info.get("moral_boundary", 50),
        "social_initiative": info.get("social_initiative", 50),
        "attachment": info.get("attachment", 50),
        "stability": info.get("stability", 50),
        "affection": info.get("affection", 50),
        "fears": info.get("fears", []),
        "desires": info.get("desires", []),
        "contradictions": info.get("contradictions", []),
        "perspective": info.get("perspective", ""),
        "core_drive": info.get("core_drive", []),
        "cognition": info.get("cognition", []),
        "key_memory": mem.get("key", ""),
        "location": info.get("location", ""),
        "status": info.get("status", "alive"),
    }


def _state_tags(mood_cur, mood_reason, affection_delta=None):
    tags = [f"mood: {mood_cur}|{mood_reason}"]
    if affection_delta is not None and affection_delta != 0:
        sign = "+" if affection_delta > 0 else ""
        tags.append(f"affection: {sign}{affection_delta}")
    return tags


def _get_scene_item(scenes, scene_name, item_name):
    """从 state.scenes 中查找场景物品定义（sence.item，不是 props）。"""
    if not isinstance(scenes, dict):
        return None
    sdef = scenes.get(scene_name)
    if not isinstance(sdef, dict):
        return None
    for it in sdef.get("items") or []:
        if isinstance(it, dict) and str(it.get("name", "")).strip() == item_name:
            return it
    return None


def _find_item_scene(scenes, item_name):
    """遍历 scenes 字典，找到物品所在的场景名。"""
    if not isinstance(scenes, dict):
        return None
    for scene_name, sdef in scenes.items():
        if not isinstance(sdef, dict):
            continue
        for it in sdef.get("items") or []:
            if isinstance(it, dict) and str(it.get("name", "")).strip() == item_name:
                return scene_name
    return None


async def _adjudicate(npc_blood, player_msg, item_name, item_desc, scene, scene_npcs, second_npc_blood=None):
    if second_npc_blood is not None:
        prompt = (
            "你是互动叙事中的仲裁官, 两个 NPC 同时争夺同一场景物品, 请根据双方 NPC 血肉裁决.\n"
            "只输出纯净 JSON, 不要思考过程. \n"
            f"NPC A血肉: {json.dumps(npc_blood, ensure_ascii=False)}\n"
            f"NPC B血肉: {json.dumps(second_npc_blood, ensure_ascii=False)}\n"
            f"物品: {item_name} | 描述: {item_desc}\n"
            f"场景: {scene} | 同场景NPC: {json.dumps(scene_npcs, ensure_ascii=False)}\n"
            '输出格式: {"winner":"npc_a|npc_b","action":"take","reason":"...","emotion_winner":"仅获胜NPC输出"}'
        )
    else:
        prompt = (
            "你是互动叙事中的仲裁官, 玩家与 NPC 同时争夺同一场景物品, 请根据 NPC 血肉与玩家行动裁决.\n"
            "只输出纯净 JSON, 不要思考过程. \n"
            f"NPC血肉: {json.dumps(npc_blood, ensure_ascii=False)}\n"
            f"玩家行动: {player_msg}\n"
            f"物品: {item_name} | 描述: {item_desc}\n"
            f"场景: {scene} | 同场景NPC: {json.dumps(scene_npcs, ensure_ascii=False)}\n"
            '输出格式: {"winner":"player|npc","action":"take","reason":"...","emotion":"仅NPC获胜时输出","npc_reply":"..."}'
        )
    try:
        resp = await judge_llm.ainvoke([HumanMessage(content=prompt)])
        text = resp.content if hasattr(resp, "content") else str(resp)
        data = _parse_json(text if isinstance(text, str) else str(text))
        if second_npc_blood is not None:
            if isinstance(data, dict) and data.get("winner") in ("npc_a", "npc_b") and data.get("action") in ("take", "surrender"):
                return data
        else:
            if isinstance(data, dict) and data.get("winner") in ("player", "npc") and data.get("action") in ("take", "give", "contest", "surrender"):
                return data
    except Exception:
        pass
    # fallback: 50% 抛硬币
    if second_npc_blood is not None:
        w = "npc_a" if random.random() < 0.5 else "npc_b"
        return {"winner": w, "action": "take", "reason": "抛硬币裁决", "emotion_a": "", "emotion_b": "", "reply_a": "", "reply_b": ""}
    w = "player" if random.random() < 0.5 else "npc"
    return {"winner": w, "action": "take", "reason": "抛硬币裁决", "emotion": "", "npc_reply": ""}


async def _adjudicate_group(contenders, player_msg, item_name, item_desc, scene, scene_npcs):
    contender_data = []
    for contender in contenders:
        if contender["id"] == "player":
            contender_data.append({"id": "player", "type": "player", "action": player_msg})
        else:
            contender_data.append({
                "id": contender["id"],
                "type": "npc",
                "blood": _npc_blood(contender["npcs"], contender["id"]),
            })
    prompt = (
        "你是互动叙事中的仲裁官, 多方同时争夺同一场景物品, 请从所有参与者中选出唯一胜者.\n"
        "只输出纯净 JSON, 不要思考过程. \n"
        f"参与者: {json.dumps(contender_data, ensure_ascii=False)}\n"
        f"物品: {item_name} | 描述: {item_desc}\n"
        f"场景: {scene} | 同场景NPC: {json.dumps(scene_npcs, ensure_ascii=False)}\n"
        '输出格式: {"winner":"参与者id","reason":"裁决理由"}'
    )
    valid_ids = {contender["id"] for contender in contenders}
    try:
        resp = await judge_llm.ainvoke([HumanMessage(content=prompt)])
        text = resp.content if hasattr(resp, "content") else str(resp)
        data = _parse_json(text if isinstance(text, str) else str(text))
        if isinstance(data, dict) and data.get("winner") in valid_ids:
            return data
    except Exception:
        pass
    return {
        "winner": random.choice(list(valid_ids)),
        "reason": "随机裁决（仲裁模型未返回有效结果）",
    }


def _get_thread_id(config):
    if isinstance(config, dict):
        cfg = config.get("configurable") or {}
        return str(cfg.get("thread_id", "") or "")
    if config is not None and hasattr(config, "configurable"):
        cfg = config.configurable or {}
        return str(cfg.get("thread_id", "") or "")
    return ""


async def contest_node(state: AgentState, config: RunnableConfig = None) -> dict:
    thread_id = _get_thread_id(config)

    player_intent = state.get("player_intent") or {}
    npc_intents = state.get("npc_intents") or []
    npcs = state.get("npcs") or {}
    scenes = state.get("scenes") or {}
    msg = state.get("user_msg", "")
    desc_map = dict(state.get("item_desc_map") or {})
    world_tick = int(state.get("world_tick") or 0)
    player_current_scene = state.get("current_scene", "")

    ui_events = []
    contested_items = []
    new_npc_intents = []
    npcs_patch = {}
    player_lost = False  # 标记玩家是否在争抢中败北

    # ---------------------------------------------------------------
    # 1. 提取玩家想 take 的场景物品（只在当前场景）
    # ---------------------------------------------------------------
    player_take_item = None
    if isinstance(player_intent, dict):
        cmd = player_intent.get("command") or {}
        if isinstance(cmd, dict) and str(cmd.get("type", "")).strip().lower() == "take":
            items = cmd.get("item") or []
            if isinstance(items, list) and items:
                player_take_item = str(items[0]).strip()

    # ---------------------------------------------------------------
    # 2. 提取 NPC 的 take 意图（只针对场景物品，kind == "take"）
    #    按 (scene, item_name) 分组，支持多场景并发
    # ---------------------------------------------------------------
    npc_take_by_scene_item = {}  # (scene, item_name) -> list of {npc_id, intent}
    for entry in npc_intents:
        if not isinstance(entry, dict):
            continue
        intent = entry.get("intent")
        if not isinstance(intent, dict):
            continue
        kind = str(intent.get("kind", "")).strip().lower()
        if kind != "take":
            continue
        nid = entry.get("npc_id")
        target = str(intent.get("target", "") or "").strip()
        if not target:
            continue
        # 找到物品所在场景
        item_scene = _find_item_scene(scenes, target)
        if not item_scene:
            continue
        npc_take_by_scene_item.setdefault((item_scene, target), []).append(entry)

    # ---------------------------------------------------------------
    # 3. 收集所有涉及争抢的 (scene, item) 组合
    # ---------------------------------------------------------------
    contest_keys = set()
    if player_take_item and player_current_scene:
        contest_keys.add((player_current_scene, player_take_item))
    contest_keys.update(npc_take_by_scene_item.keys())

    consumed_npc_entries = set()

    for (item_scene, item_name) in contest_keys:
        npc_entries = npc_take_by_scene_item.get((item_scene, item_name), [])
        has_player = (player_take_item == item_name and player_current_scene == item_scene)
        has_npc = bool(npc_entries)

        # 不是真正的争抢（只有一方）：保留原意图，不做裁决
        if not has_npc or (not has_player and len(npc_entries) < 2):
            for e in npc_entries:
                new_npc_intents.append(e)
                consumed_npc_entries.add(id(e))
            continue

        # 真正的争抢：同一场景物品被多方同时 take
        item_desc_obj = _get_scene_item(scenes, item_scene, item_name)
        item_desc = str(item_desc_obj.get("desc", "") if item_desc_obj else "") or str(desc_map.get(item_name, ""))

        scene_npcs = [info.get("name") for info in npcs.values()
                      if isinstance(info, dict) and info.get("location") == item_scene]

        # 记录争抢条目
        contested_items.append({"item": item_name, "source": "player", "scene": item_scene})
        for e in npc_entries:
            contested_items.append({"item": item_name, "source": "npc", "npc_id": e["npc_id"], "scene": item_scene})

        unique_npc_ids = [e["npc_id"] for e in npc_entries]

        if len(unique_npc_ids) + int(has_player) > 2:
            contenders = ([{"id": "player"}] if has_player else [])
            contenders.extend({"id": nid, "npcs": npcs} for nid in unique_npc_ids)
            verdict = await _adjudicate_group(
                contenders, msg, item_name, item_desc, item_scene, scene_npcs,
            )
            winner_id = verdict.get("winner")
            reason = str(verdict.get("reason", "") or "")
            winner_name = "玩家" if winner_id == "player" else _npc_name(npcs, winner_id)
            for entry in npc_entries:
                consumed_npc_entries.add(id(entry))
                nid = entry["npc_id"]
                is_winner = nid == winner_id
                if is_winner:
                    new_npc_intents.append(entry)
                previous_mood = (npcs.get(nid) or {}).get("mood")
                previous_mood = previous_mood if isinstance(previous_mood, dict) else {}
                npcs_patch[nid] = {
                    "mood": {
                        "current": "得手" if is_winner else "愤怒",
                        "reason": "争抢成功" if is_winner else f"争抢中败给{winner_name}",
                        "since_tick": 1,
                        "stability": previous_mood.get("stability", "stable"),
                    }
                }
                _opponents = []
                if has_player:
                    _opponents.append("玩家")
                for _nid2 in unique_npc_ids:
                    if _nid2 != nid:
                        _opponents.append(_npc_name(npcs, _nid2))
                _opponents_str = "、".join(_opponents)
                try:
                    write_npc_long_term_memory(
                        thread_id, nid, "contest_win" if is_winner else "contest_lose",
                        (f"我在和{_opponents_str}抢夺成功，抢到了{item_name}" if is_winner else f"我在和{_opponents_str}抢夺失败"),
                        {"scene": item_scene, "item": item_name, "result": "win" if is_winner else "lose", "tick": world_tick},
                    )
                except Exception:
                    pass
            player_lost = has_player and winner_id != "player"
            ui_events.append({
                "type": "contest_result", "item": item_name, "winner": winner_id,
                "npc": winner_name if winner_id != "player" else None, "scene": item_scene,
            })
            try:
                write_world_memory(
                    thread_id, "system", "contest",
                    f"「{item_name}」发生多方争抢，{winner_name}胜出（{reason}）。",
                    {"scene": item_scene, "item": item_name, "winner": winner_id, "tick": world_tick},
                )
            except Exception:
                pass
            continue

        # -----------------------------------------------------------
        # 3.1 玩家 vs NPC（玩家在场）
        # -----------------------------------------------------------
        if has_player:
            npc_entry = npc_entries[0]
            nid = npc_entry["npc_id"]
            npc_name = _npc_name(npcs, nid)
            npc_blood = _npc_blood(npcs, nid)

            verdict = await _adjudicate(npc_blood, msg, item_name, item_desc, item_scene, scene_npcs)
            winner = verdict.get("winner")
            action = verdict.get("action")
            reason = verdict.get("reason", "")
            emotion = verdict.get("emotion", "")
            npc_reply = verdict.get("npc_reply", "")

            if winner == "player":
                # 玩家获胜：玩家 take 意图保留（不改 player_intent，继续分发）
                # 消灭该 NPC 的 take 意图（不加入 new_npc_intents，后续节点不处理）
                consumed_npc_entries.add(id(npc_entry))
                _mood = (npcs.get(nid) or {}).get("mood") if isinstance((npcs.get(nid) or {}).get("mood"), dict) else {}
                npcs_patch[nid] = {"mood": {"current": emotion or "被抢先", "reason": "争抢落败", "since_tick": 1, "stability": _mood.get("stability", "stable")}}
                # NPC 长期记忆：失败
                try:
                    write_npc_long_term_memory(
                        thread_id, nid, "contest_lose",
                        f"我在和玩家抢夺失败",
                        {"scene": item_scene, "item": item_name, "result": "lose", "tick": world_tick}
                    )
                except Exception:
                    pass
                ui_events.append({"type": "item_acquired", "item": item_name})
                ui_events.append({"type": "contest_result", "item": item_name, "winner": "player", "npc": npc_name, "scene": item_scene})
                # 剧本记忆：争抢事件，玩家获胜
                try:
                    write_world_memory(
                        thread_id, "system", "contest",
                        f"「{item_name}」发生争抢，玩家抢先拿走，{npc_name} 落败（{reason}）。",
                        {"scene": item_scene, "item": item_name, "winner": "player", "loser_npc": nid, "tick": world_tick}
                    )
                except Exception:
                    pass
            else:
                # NPC 获胜：直接删除玩家的 take 意图（不输出 player_intent，后续节点不处理）
                player_lost = True
                consumed_npc_entries.add(id(npc_entry))
                _mood = (npcs.get(nid) or {}).get("mood") if isinstance((npcs.get(nid) or {}).get("mood"), dict) else {}
                npcs_patch[nid] = {"mood": {"current": emotion or "得手", "reason": "争抢成功", "since_tick": 1, "stability": _mood.get("stability", "stable")}}
                # NPC 长期记忆：胜利
                try:
                    write_npc_long_term_memory(
                        thread_id, nid, "contest_win",
                        f"我在和玩家抢夺成功，抢到了{item_name}",
                        {"scene": item_scene, "item": item_name, "result": "win", "tick": world_tick}
                    )
                except Exception:
                    pass
                ui_events.append({"type": "item_acquired", "item": item_name, "by_npc": npc_name})
                ui_events.append({"type": "contest_result", "item": item_name, "winner": "npc", "npc": npc_name, "hint": "你 take 失败了", "scene": item_scene})
                # 剧本记忆：争抢事件，NPC 获胜
                try:
                    write_world_memory(
                        thread_id, "system", "contest",
                        f"「{item_name}」发生争抢，{npc_name} 抢先拿走，玩家落败（{reason}）。",
                        {"scene": item_scene, "item": item_name, "winner": "npc", "winner_npc": nid, "tick": world_tick}
                    )
                except Exception:
                    pass

        # -----------------------------------------------------------
        # 3.2 NPC vs NPC（玩家不在场，多个 NPC 抢同一场景物品）
        # -----------------------------------------------------------
        elif not has_player and len(unique_npc_ids) >= 2:
            nid_a = unique_npc_ids[0]
            nid_b = unique_npc_ids[1]
            name_a = _npc_name(npcs, nid_a)
            name_b = _npc_name(npcs, nid_b)
            blood_a = _npc_blood(npcs, nid_a)
            blood_b = _npc_blood(npcs, nid_b)

            verdict = await _adjudicate(blood_a, msg, item_name, item_desc, item_scene, scene_npcs, second_npc_blood=blood_b)
            winner = verdict.get("winner")
            action = verdict.get("action")
            reason = verdict.get("reason", "")

            winner_nid = nid_a if winner == "npc_a" else nid_b
            loser_nid = nid_b if winner == "npc_a" else nid_a
            winner_name = name_a if winner == "npc_a" else name_b
            loser_name = name_b if winner == "npc_a" else name_a

            for e in npc_entries:
                consumed_npc_entries.add(id(e))

            if action == "surrender":
                # 输家主动让出：保留赢家 take 意图，消灭输家 take 意图
                for e in npc_entries:
                    if e["npc_id"] == winner_nid:
                        new_npc_intents.append(e)
                _lm = (npcs.get(loser_nid) or {}).get("mood") if isinstance((npcs.get(loser_nid) or {}).get("mood"), dict) else {}
                _la = (npcs.get(loser_nid) or {}).get("affection", 0)
                try:
                    _la = int(_la)
                except (TypeError, ValueError):
                    _la = 0
                npcs_patch[loser_nid] = {
                    "mood": {"current": "大方", "reason": f"主动让出「{item_name}」给{winner_name}", "since_tick": 1, "stability": _lm.get("stability", "stable")},
                    "affection": max(-100, min(500, _la + 5)),
                }
                _wm = (npcs.get(winner_nid) or {}).get("mood") if isinstance((npcs.get(winner_nid) or {}).get("mood"), dict) else {}
                npcs_patch[winner_nid] = {"mood": {"current": "得手", "reason": f"{loser_name}让出「{item_name}」", "since_tick": 1, "stability": _wm.get("stability", "stable")}}
                # NPC 长期记忆：输家让步
                try:
                    write_npc_long_term_memory(
                        thread_id, loser_nid, "contest_lose",
                        f"我在和{winner_name}抢夺失败",
                        {"scene": item_scene, "item": item_name, "result": "lose", "tick": world_tick}
                    )
                except Exception:
                    pass
                # NPC 长期记忆：赢家获得
                try:
                    write_npc_long_term_memory(
                        thread_id, winner_nid, "contest_win",
                        f"我在和{loser_name}抢夺成功，抢到了{item_name}",
                        {"scene": item_scene, "item": item_name, "result": "win", "tick": world_tick}
                    )
                except Exception:
                    pass
                ui_events.append({"type": "contest_result", "item": item_name, "winner": "npc", "npc": winner_name, "scene": item_scene})
                # 剧本记忆：NPC 争抢，输家让步
                try:
                    write_world_memory(
                        thread_id, "system", "contest",
                        f"「{item_name}」发生 NPC 争抢，{winner_name} 从 {loser_name} 处接过（{reason}）。",
                        {"scene": item_scene, "item": item_name, "winner": winner_nid, "loser": loser_nid, "tick": world_tick}
                    )
                except Exception:
                    pass
            else:
                # take：强抢夺，保留赢家 take 意图，消灭输家 take 意图
                for e in npc_entries:
                    if e["npc_id"] == winner_nid:
                        new_npc_intents.append(e)
                _wm = (npcs.get(winner_nid) or {}).get("mood") if isinstance((npcs.get(winner_nid) or {}).get("mood"), dict) else {}
                _lm = (npcs.get(loser_nid) or {}).get("mood") if isinstance((npcs.get(loser_nid) or {}).get("mood"), dict) else {}
                npcs_patch[winner_nid] = {"mood": {"current": "得手", "reason": f"强抢「{item_name}」", "since_tick": 1, "stability": _wm.get("stability", "stable")}}
                npcs_patch[loser_nid] = {"mood": {"current": "愤怒", "reason": f"被{winner_name}强抢「{item_name}」", "since_tick": 1, "stability": _lm.get("stability", "stable")}}
                # NPC 长期记忆：赢家强抢
                try:
                    write_npc_long_term_memory(
                        thread_id, winner_nid, "contest_win",
                        f"我在和{loser_name}抢夺成功，抢到了{item_name}",
                        {"scene": item_scene, "item": item_name, "result": "win", "tick": world_tick}
                    )
                except Exception:
                    pass
                # NPC 长期记忆：输家被抢
                try:
                    write_npc_long_term_memory(
                        thread_id, loser_nid, "contest_lose",
                        f"我在和{winner_name}抢夺失败",
                        {"scene": item_scene, "item": item_name, "result": "lose", "tick": world_tick}
                    )
                except Exception:
                    pass
                ui_events.append({"type": "contest_result", "item": item_name, "winner": "npc", "npc": winner_name, "scene": item_scene})
                # 剧本记忆：NPC 强抢夺
                try:
                    write_world_memory(
                        thread_id, "system", "contest",
                        f"「{item_name}」发生 NPC 强抢夺，{winner_name} 从 {loser_name} 处强抢（{reason}）。",
                        {"scene": item_scene, "item": item_name, "winner": winner_nid, "loser": loser_nid, "tick": world_tick}
                    )
                except Exception:
                    pass

        # -----------------------------------------------------------
        # 3.3 单方 NPC take（没有玩家参与，且只有 1 个 NPC）：不争抢，保留
        # -----------------------------------------------------------
        elif has_npc and not has_player:
            for e in npc_entries:
                new_npc_intents.append(e)
                consumed_npc_entries.add(id(e))

    # ---------------------------------------------------------------
    # 4. 将未参与争抢的 NPC 意图（非 take 类型，或单方 take 已在上面处理）原样保留
    # ---------------------------------------------------------------
    for entry in npc_intents:
        if not isinstance(entry, dict):
            continue
        if id(entry) in consumed_npc_entries:
            continue
        new_npc_intents.append(entry)

    # ---------------------------------------------------------------
    # 5. 构建输出（不直接修改 props / player_items / scenes）
    # ---------------------------------------------------------------
    out = {}
    if new_npc_intents:
        out["npc_intents"] = new_npc_intents
    else:
        out["npc_intents"] = None
    # 玩家败北：直接删除 player_intent，后续节点不处理
    if player_lost:
        out["player_intent"] = None
    if contested_items:
        out["contested_items"] = contested_items
    if npcs_patch:
        out["npcs"] = npcs_patch
    if ui_events:
        out["ui_events"] = ui_events
    return out
