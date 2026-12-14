"""NPC 对玩家回话提示词构建器：模块化拼装 npc_node 的 prompt.

所有 prompt 文本生成集中于此, npc_node.py 只做逻辑与数据准备.
"""
from typing import Any, Dict, List, Optional

from constants import VALID_NPC_STATE_TAGS, VALID_INTENT_KINDS, TAIL_RULES_COMMON, INTENT_CATEGORY
from prompt_context import npc_persona_block, npc_social_block, world_dynamic_block


def _weakness_list(weakness) -> List[dict]:
    if isinstance(weakness, list):
        return [w for w in weakness if isinstance(w, dict)]
    if isinstance(weakness, dict) and weakness:
        return [weakness]
    return []


def filter_intent_pool(intent_kinds, available_scenes=None, has_items=False):
    """按场景/物品条件过滤意图池，供 npc_node 与未来 p2p 节点复用。

    - move 类意图仅在可去场景 >1 时保留
    - item 类意图仅在 has_items 时保留
    过滤依据 INTENT_CATEGORY 元数据，新增意图时自动跟随。
    """
    pool = set(intent_kinds)
    _avail = [s for s in str(available_scenes or "").split("、") if s.strip() and s.strip() != "（无）"]
    if len(_avail) <= 1:
        pool -= {k for k, v in INTENT_CATEGORY.items() if v == "move"}
    if not has_items:
        pool -= {k for k, v in INTENT_CATEGORY.items() if v == "item"}
    return pool


def build_npc_reply_prompt(
    *,
    # identity
    name: str,
    role: str,
    attire_text: str,
    personality: str,
    appearance: str,
    background: str,
    # values
    core_drive_txt: str,
    self_interest: float = 0.5,
    moral_boundary: float = 0.5,
    attachment: float = 0.5,
    impulsivity: float = 0.5,
    social_initiative: float = 0.4,
    # state
    mood_txt: str,
    status: str,
    # traits
    fears_txt: str,
    desires_txt: str,
    contradictions_txt: str,
    perspective: str,
    # cognition (common prompt fields, sourced from build_npc_ctx)
    facts_txt: str = "(无)",
    secrets_txt: str = "(无)",
    beliefs_txt: str = "(无)",
    forbidden_txt: str = "(无)",
    # weakness
    weakness: Any = None,
    weakness_trigger: str = "",
    weakness_state: str = "closed",
    # memory / impression
    aff: int = 100,
    memory_key: str = "",
    social_ctx: str = "",
    recent_life: str = "",
    private_txt: str = "",
    # world
    user_msg: str,
    scene: str,
    player_name: str = "",
    time_phase: str = "",
    available_txt: str = "",
    present_txt: str = "",
    scene_items_txt: str = "",
    # instructions (structured)
    cmd_parts: List[str] = None,
    intent_type: str = "chat",
    lookup_lines: List[str] = None,
    rag_history: str = "",
    tone: str = "",
    tail_mode: str = "chat",
    # secrets
    available_secrets: List[dict] = None,
    player_name_for_secret: str = "",
    serves_player: bool = False,
    has_items: bool = False,
    has_offered_items: bool = False,
    short_plan_txt: str = "",
) -> str:
    cmd_parts = cmd_parts or []
    lookup_lines = lookup_lines or []
    available_secrets = available_secrets or []

    # ---- instruction_section (统一出口：指令 + 意图类型) ----
    instruction_section = ""
    if cmd_parts:
        instruction_section += (
            "\n[本轮指令]\n"
            "玩家正在对你下达以下指令:\n" + "\n".join(cmd_parts) + "\n"
            "请针对每一项指令单独做出判断.\n"
            "[指令处理规则] 系统只读取 [intent:] 标签, 自然语言不算数!\n"
            "1. 无论你在对话里说什么, 系统只认 [intent: 类型 | 目标 | 细节] 标签.\n"
            "2. 只要本轮涉及以下任意一项, 你必须输出对应 intent:\n"
            "   - 玩家索要你的物品(NPC->玩家): 同意输出 [intent: give | 物品名 | 玩家索要]; 拒绝输出 [intent: idle].\n"
            "   - 玩家给你物品(玩家->NPC): 同意输出 [intent: take | 物品名 | 玩家给予]; 拒绝输出 [intent: idle].\n"
            "   - 玩家要你脱衣: 同意输出 [intent: take_off | 衣物名 | 玩家要求]; 拒绝输出 [intent: idle].\n"
            "   - 玩家要你穿衣: 同意输出 [intent: put_on | 衣物名 | 玩家要求]; 拒绝输出 [intent: idle].\n"
            "   - 玩家让你移动: 同意输出 [intent: move | 场景名 | 玩家要求]; 拒绝输出 [intent: idle].\n"
            "3. 即使你嘴上说了(好/收下/行/可以), 也必须同时输出 [intent:] 标签; 即使你说(不要/免了/心领了/不需要), 也必须输出 [intent: idle].\n"
            "4. 移动同意只能用 [intent: move | 场景名], 绝对不能把地点名字写进其他 intent.\n"
            "5. 若有多项指令, 仅对接受的那项输出对应 intent; 未接受的视为拒绝(输出 [intent: idle])\n"
        )
    if intent_type == "mixed":
        instruction_section += "玩家的话里既有情绪也有指令, 请先回应情绪, 再根据人设决定是否执行指令.\n"
    elif intent_type == "command":
        instruction_section += (
            "[本轮为指令执行模式] 玩家下达了明确的指令. 主响应必须极简: "
            "只输出一句 25 字以内的简短应答(可带一个轻动作/神态), "
            "禁止展开剧情对话, 禁止长篇解释, 禁止反问(若拒绝也要极简如「(摇头)我不去.」).\n"
        )

    # ---- lookup_section ----
    if lookup_lines:
        lookup_section = "[本次检索结果]\n" + "\n".join(lookup_lines)
    else:
        lookup_section = ""

    # ---- rag_section ----
    rag_section = "\n[RAG 相关历史记忆]\n" + rag_history + "\n" if rag_history else ""

    # ---- tail_rules ----
    _filtered_intents = filter_intent_pool(VALID_INTENT_KINDS.keys(), available_txt, has_items)
    _intent_pool_txt = "\n".join(f"- {k}: {VALID_INTENT_KINDS[k]}" for k in sorted(_filtered_intents))
    if tail_mode == "cmd":
        _cmd_intent_list = "idle|move|put_on|take_off|give|take"
        tail_rules = (
            "[尾部标签区-指令模式]\n"
            "主响应写完, 另起一行, 只输出以下标签:\n"
            f"[intent: {_cmd_intent_list} | 目标 | 细节]\n"
            "[禁令] 严禁 其他标签. 不得缺少 [intent:] 标签.\n"
            + TAIL_RULES_COMMON + "\n"
        )
    else:
        tail_rules = (
            "[尾部标签区-普通对话]\n"
            "主响应写完, 另起一行, 输出:\n"
            "[intent: 类型 | 场景名/物品名/人物名 | 细节]\n"
            "[禁令] 严禁 其他标签. 不得缺少 [intent:] 标签.\n"
            "[意图池]\n" + _intent_pool_txt + "\n"
            + TAIL_RULES_COMMON + "\n"
            "无明确推动一律 idle; \n"
            "即使本轮未识别出玩家指令, 若玩家话语暗示你做某事, 你可自主输出对应 [intent:] (如 [intent: 类型 | 目标 | 玩家暗示]).\n"
            )

    # 统一出口：instruction_section 吸收 tail_rules
    instruction_section = instruction_section.strip() + "\n\n" + tail_rules.strip() if instruction_section.strip() else tail_rules.strip()

    # ---- weak lines ----
    wlist = _weakness_list(weakness)
    if wlist:
        if weakness_state == "broken":
            weakness_block = (
                "\n[心理状态:已破防]\n"
                f"你的软肋({weakness_trigger})已经被玩家击穿.你无法再嘴硬或隐瞒,只能主动示弱,坦白,配合玩家.\n"
            )
        else:
            weakness_block = (
                "\n[心理状态:防线完整]\n"
                f"你极力维护的软肋是:{weakness_trigger}.玩家一旦精准命中,你会动摇失态,露出破绽.\n"
                "[标签铁律]若玩家本轮的话精准命中软肋,你必须输出 [weakness: hit]; 若未命中或无施压, 不输出该标签.\n"
                "命中后你可以主动交出底牌,可以是你的物品或者是你的秘密,不同的底牌走不同的处理分支\n"
            )
    else:
        weakness_block = ""

    # ---- secret judge block ----
    secret_judge_block = ""
    if available_secrets:
        factors = []
        factors.append(f"好感度 {aff}")
        factors.append(f"自利 {self_interest:.2f}(高->守口/要价)")
        factors.append(f"道德 {moral_boundary:.2f}(高->不愿 betray)")
        factors.append(f"依恋 {attachment:.2f}(高->倾诉)")
        if weakness_state == "broken":
            factors.append("软肋已破防(极易松口)")
        if has_offered_items:
            factors.append("玩家给物(+松口)")
        _player_related = any(player_name_for_secret and player_name_for_secret in str(s.get("content", "")) for s in available_secrets) or any("玩家" in str(s.get("content", "")) for s in available_secrets)
        if _player_related:
            factors.append("秘密与玩家直接相关(更守口如瓶,除非 serves=player)")
        if serves_player:
            factors.append("你的服务对象是玩家(更愿意透露)")
        secret_judge_block = (
            "\n[秘密判断-你自行决定是否透露]\n"
            "你手上有未透露的秘密.请根据你的人设与当前状态自行判断本轮是否透露.\n"
            "参考因素:" + "; ".join(factors) + ".\n"
            "若决定透露,把秘密核心信息直接说进本轮台词(第一人称,事实准确),并输出标签 [reveal: 秘密内容摘要].\n"
            "若不透露,正常对话,不输出 [reveal:].\n"
        )

    # ---- dynamic tags block ----
    dyn_lines = []
    for tag in sorted(VALID_NPC_STATE_TAGS):
        desc = VALID_NPC_STATE_TAGS.get(tag, tag)
        dyn_lines.append(f"- {tag}: {desc}")
    dynamic_tags_block = (
        "\n[动态更新标签-自身状态变化, 可单选,可多选, 仅在本轮确实发生变化时输出]\n"
        + "\n".join(dyn_lines)
        + "\n以上为自身状态变化标签; 意图请用尾部 [intent:] 标签. 不要为了输出而输出; 无变化则不输出这些标签.\n"
        "[规则] 每个标签只表达一个变更; 多变更必须拆成多个独立标签.\n"
    )

    # ---- red lines ----
    red_lines = (
        "[交互红线]\n"
        "1. 严禁编造未登记的人物/物品/地点. 动作只能发生在当前场景.\n"
        "2. 严禁复读上一轮句式/神态, 严禁连续使用万能词, 必须换新角度.\n"
        "3. 动作必须基于当前真实衣着.\n"
    )

    # ---- 查表规则 ----
    lookup_rules = (
        "[查表规则]\n"
        "1. 只能依据[本次检索结果]里的事实回答. 没查到的一律回\"不知道/没听过\", 绝不瞎编.\n"
        "2. 询问物品用途: 在你身上且无锁可说明; 有锁则说打不开.\n"
        "3. 若玩家要的是场景物品且上了锁, 请告知需要什么钥匙才能打开.\n"
        "4. 可对比初始随身物品快照与当前随身物品, 判断自己的物品是否发生变化; 对变化如实说明."
    )

    # ---- assemble ----
    _ctx = {
        "name": name, "role": role, "attire_text": attire_text, "personality": personality,
        "appearance": appearance, "background": background,
        "core_drive_txt": core_drive_txt, "self_interest": self_interest,
        "moral_boundary": moral_boundary, "attachment": attachment,
        "impulsivity": impulsivity, "social_initiative": social_initiative,
        "mood_txt": mood_txt, "status": status,
        "fears_txt": fears_txt, "desires_txt": desires_txt,
        "contradictions_txt": contradictions_txt, "perspective": perspective,
        "facts_txt": facts_txt, "secrets_txt": secrets_txt,
        "beliefs_txt": beliefs_txt, "forbidden_txt": forbidden_txt,
        "memory_key": memory_key, "recent_life": recent_life if (recent_life and recent_life.strip() and recent_life.strip() != "(无)") else "",
        "short_plan_txt": short_plan_txt,
        "social_ctx": social_ctx, "aff": aff,
        "time_phase": time_phase, "player_name": player_name,
        "scene": scene, "present_txt": present_txt,
        "available_txt": available_txt, "private_txt": private_txt,
        "scene_items_txt": scene_items_txt or "",
    }

    sections = []
    sections.append(npc_persona_block(_ctx, include_short_plan=True))
    sections.append(npc_social_block(_ctx))
    sections.append(world_dynamic_block(_ctx))
    if rag_section:
        sections.append(rag_section.strip())
    if str(status).strip().lower() == 'captured':
        sections.append('[被捕提示] 你当前处于被捕/被控状态, 可开口说话, 但无法进行 move/put_on/take_off/give/take/steal/sabotage 等物理类意图, 请只输出社交类或状态类标签.')
    affection_block = (
        "[好感度说明]\n"
        f"你对玩家的好感度为 {aff}（范围 -100~500）。\n"
        "你说话的语气、态度、是否配合玩家要求、是否主动帮助/透露，都应参考该好感度：\n"
        "- 好感高：更友善、耐心、愿意倾诉与配合；\n"
        "- 好感低：更冷淡、防备、拒绝或要求回报。\n"
        "若本轮互动改变你对玩家的印象，可输出 [affection: +N] 或 [affection: -N]（单次不超过 ±20），类似关键记忆一样可修改。"
    )
    sections.append(affection_block)
    sections.append(
        "[关键记忆说明] 关键记忆是 NPC 主观视角的重要事件. 只有对 NPC 有重大影响的事情才记入. "
        "输出 [key_memory: xxx] 将本轮有影响的大事记入关键记忆.\n"
        "[信念说明] belief 是你基于有限信息的推断, 可能错误. 置信度 0-100 由你自行判断. "
        "玩家呈现相反证据时, 你可以降低置信度或修正 belief (输出 [belief: 内容 新置信度]); "
        "若推断被证伪, 输出 [belief: -内容] 移除."
    )
    if weakness_block:
        sections.append("任务: 针对[玩家当前对你说]生成一句符合人设的角色回复 + 尾部标签.")
        sections.append("[禁令] 不要代写玩家; 不要开启新场景; 不要描述其他NPC行为.")
        sections.append(f"[氛围] {tone}")
        sections.append(weakness_block.strip())
    if secret_judge_block:
        sections.append(secret_judge_block.strip())
    if lookup_section:
        sections.append(lookup_section.strip())
    if lookup_section:
        sections.append(lookup_rules)
    if instruction_section:
        sections.append(instruction_section.strip())
    sections.append(dynamic_tags_block.strip())
    sections.append(red_lines.rstrip())
    sections.append(f"[玩家当前对你说]\n{user_msg}")
    sections.append("[输出格式-一段话+尾部标签]\n主响应: 直接说台词,适当刻画动作等细节, 自然口语, 一段话说完, 40-120字.\n[注意] 玩家输入含问题时, 先回答问题再处理指令. 所有标签统一在最后一行, 绝不与台词混排.")
 
    return "\n\n".join(s for s in sections if s)
