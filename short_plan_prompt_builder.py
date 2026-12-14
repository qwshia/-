"""Short-plan prompt builder: NPC subjective perspective prompt assembly.

All prompt text generation for short_plan_node is centralized here.
short_plan_node.py only does data preparation and post-processing.
"""
from constants import ACTIONS_PER_TIME_PHASE, VALID_TIME_PHASES as TIME_PHASES
from prompt_context import npc_persona_block, npc_social_block, world_dynamic_block, build_npc_ctx


def build_short_plan_prompt(
    *,
    nid,
    info,
    npcs,
    scenes,
    props,
    target,
    detail,
    current_phase,
    social_graph,
    thread_id="",
):
    location = str(info.get("location", "") or "").strip()

    ctx = build_npc_ctx(
        info, {"npcs": npcs, "scenes": scenes, "props": props, "available_scenes": list((scenes or {}).keys()),
               "time_phase": current_phase, "player_name": "", "world_tick": 0},
        scene=location, npc_id=nid, npcs=npcs, social_graph=social_graph,
        include_rumors="none", include_short_plan=False, recent_n=5, allow_absent=False,
        thread_id=thread_id,
    )
    # short_plan 需要 recent_life 为 5 轮（已由 recent_n=5 保证）

    sections = []
    sections.append(npc_persona_block(ctx, include_short_plan=False))
    if ctx["social_ctx"].strip():
        sections.append(npc_social_block(ctx))
    sections.append(world_dynamic_block(ctx))

    sections.append("你刚刚定下了一件想做的事:")
    sections.append(f"- 想要: {target}")
    if detail:
        sections.append(f"- 原因: {detail}")
    sections.append("请从你自己的主观视角,把这件想做的事补充,完善,落地成一个具体的定时事件。")
    sections.append("所有字段都是可选的:你不想改的就留空;你只能使用剧本中已有的人物/场景/物品,不能凭空造新东西。")
    sections.append("你不能移动任何人类的位置,也不能修改人类的私人物品。")

    scene_lines = []
    for sname, sdef in (scenes or {}).items():
        if not isinstance(sdef, dict):
            continue
        desc = str(sdef.get("desc", "") or "").strip()
        locked = bool(sdef.get("locked"))
        lock_mode = str(sdef.get("lock_mode", "") or "").strip()
        key_name = str(sdef.get("key_name", "") or "").strip()
        bio_holder = str(sdef.get("bio_holder", "") or "").strip()
        items = sdef.get("items") or []
        item_names = [str(it.get("name", "")).strip() for it in items
                      if isinstance(it, dict) and it.get("name")]
        scene_lines.append(
            f"{sname}: {desc} | 门禁: {'locked' if locked else 'open'}"
            f"(mode={lock_mode or 'none'}, key={key_name or 'none'}, bio={bio_holder or 'none'})"
            f" | 物品: {', '.join(item_names) if item_names else '(无)'}"
        )
    if scene_lines:
        sections.append("[场景与物品]\n" + "\n".join(scene_lines))

    npc_lines = []
    for nid2, info2 in (npcs or {}).items():
        if not isinstance(info2, dict):
            continue
        npc_lines.append(f"{nid2} {info2.get('name', nid2)} {info2.get('location', '')} {info2.get('status', 'alive')}")
    if npc_lines:
        sections.append("[人物]\n" + "\n".join(npc_lines))

    sections.append("[你可以修改的内容(全部可选,不输出即为空)]")
    sections.append("统一入口: effects 数组。成功(success.effects)与失败(failure.effects)分别填写需要修改的内容;未写的保持世界动态。")
    sections.append("effect 类型: scene_desc_change(scene,desc), npc_status_change(npc_id,status), item_move(item,to), item_remove(item), item_add(item,to), item_modify(item,fields), lock_break(scene), scene_lock_change(scene,lock_mode)")
    sections.append("trigger.conditions 可为空数组(无条件),也可含多个条件对象(全部满足才触发): npc_id, at_scene, has_items, player_has_items, npc_goal_contains")
    sections.append("executors 可含 NPC id 与 \"player\",可多个人; targets 可为多个 NPC id,也可以为空")
    sections.append("hint 为玩家视角模糊感知; time_pressure_hint 为时间压力文案; deadline_phase 是唯一触发/判定时段")

    sections.append("[触发条件]")
    sections.append("请设计 trigger.conditions: 到达 deadline_phase 时,检查世界快照是否满足这些条件。可要求谁在某地、持有某物、玩家持有某物,或某 NPC 目标包含关键词。可以为空数组。")

    sections.append("[执行者]")
    sections.append("请决定由谁执行/受影响: executors 可含任意已登记 NPC id 与 \"player\",可多个人。请根据你的社交网络与意图自行判断。")

    sections.append("[截止时间]")
    phases_txt = ", ".join(TIME_PHASES)
    sections.append(f"时段白名单: {phases_txt}")
    current_index = TIME_PHASES.index(current_phase) if current_phase in TIME_PHASES else 0
    deadline_phases = TIME_PHASES[current_index + 1:] + TIME_PHASES[:current_index]
    sections.append(
        f"每 {ACTIONS_PER_TIME_PHASE} 个世界回合推进一个时段。当前时段: {current_phase}。"
        f"可选的未来截止时段: {', '.join(deadline_phases)}"
    )

    sections.append("[规则]")
    sections.append("1. 只生成 1 个事件; scene 必须是已登记场景。")
    sections.append("2. deadline_phase 必须从可选的未来截止时段中选择;不得使用当前时段。")
    sections.append("3. trigger.conditions 反映触发所需状态; 可为空数组。")
    sections.append("4. effects 仅使用允许的类型; item 目标仅 npc:/scene:。")
    sections.append("5. 不得引入不存在的 NPC/场景/物品。")
    sections.append("6. success/failure 的 effects 与 outcome 必须能从你的短期意图推理得出(因果链)。")
    sections.append("7. 可修改场景描述,场景物品,门禁,NPC 状态,但只改达成目的所需的字段;未写的保持世界动态。")
    sections.append("8. deadline_phase 到达时只检查一次当前世界快照;满足 conditions 执行 success,否则执行 failure。")
    sections.append("9. hint 为玩家视角的模糊感知,不泄露内部细节。")
    sections.append("10. success.outcome 与 failure.outcome 各一句话。")
    sections.append("11. executors 可含 \"player\" 与多个 NPC id。")
    sections.append("12. targets 可为多个 NPC id,也可以为空。")

    sections.append("[输出格式]")
    sections.append(
        "{\n"
        '  "timed_events": [\n'
        "    {\n"
        '      "id": "sp_1",\n'
        '      "deadline_phase": "",\n'
        '      "scene": "",\n'
        '      "trigger": {\n'
        '        "conditions": [\n'
        '          {"npc_id": "", "at_scene": "", "has_items": [], "player_has_items": [], "npc_goal_contains": ""}\n'
        "        ]\n"
        "      },\n"
        '      "success": {\n'
        '        "effects": [\n'
        '          {"type": "scene_desc_change", "scene": "", "desc": ""},\n'
        '          {"type": "npc_status_change", "npc_id": "", "status": ""},\n'
        '          {"type": "item_move", "item": "", "to": ""},\n'
        '          {"type": "item_remove", "item": ""},\n'
        '          {"type": "item_add", "item": "", "to": ""},\n'
        '          {"type": "item_modify", "item": "", "fields": {}},\n'
        '          {"type": "lock_break", "scene": ""},\n'
        '          {"type": "scene_lock_change", "scene": "", "lock_mode": ""}\n'
        "        ],\n"
        '        "outcome": ""\n'
        "      },\n"
        '      "failure": {\n'
        '        "effects": [\n'
        '          {"type": "scene_desc_change", "scene": "", "desc": ""},\n'
        '          {"type": "npc_status_change", "npc_id": "", "status": ""},\n'
        '          {"type": "item_move", "item": "", "to": ""},\n'
        '          {"type": "item_remove", "item": ""},\n'
        '          {"type": "item_add", "item": "", "to": ""},\n'
        '          {"type": "item_modify", "item": "", "fields": {}},\n'
        '          {"type": "lock_break", "scene": ""},\n'
        '          {"type": "scene_lock_change", "scene": "", "lock_mode": ""}\n'
        "        ],\n"
        '        "outcome": ""\n'
        "      },\n"
        '      "executors": [],\n'
        '      "targets": [],\n'
        '      "hint": "",\n'
        '      "time_pressure_hint": ""\n'
        "    }\n"
        "  ]\n"
        "}"
    )

    return "\n\n".join(s for s in sections if s)
