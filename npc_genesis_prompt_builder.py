"""NPC 提示词构建器:模块化拼装 npc_genesis 的提示词.

按 style_profile 动态注入风格插槽,决定 NPC 血肉的「量」与「质」:
- tone(主风格/基调):决定 NPC 的性格倾向,秘密类型,恐惧来源,矛盾设计.
- setting(主类型/场景):决定 NPC 的身份,外貌,衣着,日常动作倾向.
- playability:basic / enhanced,控制 NPC 血肉丰富度.
- difficulty:easy / normal / hard,控制秘密推理步数,belief 可信度.
- scale:small / medium / large,控制 NPC 数量与血肉量.
- boundaries:玩家禁用项,NPC 的 appearance/attire/cognition/weakness 中不得违反.
"""
from typing import Any, Dict, List, Optional

from constants import (VALID_MOODS, VALID_STABILITY, VALID_COGNITION_TYPES, VALID_SERVES,
                      TONES, SETTINGS)
from world_prompt_builder import _get_profile


# ============================================================
# 通用 NPC 生成约束
# ============================================================
NPC_GENERAL_RULES = f"""[NPC 生成约束-通用]
1. 每个NPC都需要通过自己的角度来完成自身的血肉生成, 不同NPC的角度不同.
2. 每个 NPC 独立生成,禁止互相参照. NPC 是活生生的人,有自己的记忆, 动机, 偏见等信息, 玩家只是众多变量之一.
3. core_drive 为 NPC 的长期执念列表, 每条执念说明想要什么与怎么达成. NPC 不是服务主线剧本, 他也有自己的生活追求.
4. cognition 中的 secret 必须第一人称(如"我藏了..."), belief 是基于有限信息的推断(可能错误), forbidden 是拒绝谈论的话题+原因. fact 是全部 NPC 都可能知道的公开事实. 
5. secrets 的 known_by 制造信息不对称: 不同 NPC 知道不同的秘密, 玩家需要从多处拼凑. 建议 paired 设计: A 的 secret 为"我做了X"(known_by 为空), B 的 secret 为"我看到 A 做了X"(known_by 为空), 形成信息不对称与 leverage 条件.
6. contradictions 是不一致性的来源: NPC 可以前后言行不完全统一, 只要符合其矛盾设定, 反而更真实.
7. perspective 是 NPC 的解读滤镜: 描述该 NPC 如何理解世界, 他人与事件. 它是 NPC 的主观认知框架, 用于生成对话与决策时的语气与倾向.
8. weakness 是初始值, 运行时可变. NPC 破防后反应由 NPC 根据 trigger 自行设计. weakness 可为空对象, 交由后续节点动态补充.
9. mood.current 只能取: {"/".join(sorted(VALID_MOODS))}. mood.stability 只能取: {"/".join(sorted(VALID_STABILITY))}.
10. secrets/weakness 中提及的具名物品必须已登记于 props 或 scenes.items.
11. 两 NPC 的 personality 或 core_drive goals 高度相似时, 重写其中一个.
12. affection 为初始好感度, 根据 NPC 性格/role/与玩家的关系确定(友善/亲人→高, 冷漠/陌生人→中, 敌对/嫌疑人→低).
13. self_interest/moral_boundary/attachment 为 0.0-1.0 浮点数, 分别表示自利倾向/道德边界/依恋深情程度. impulsivity/social_initiative 为 0.0-1.0 浮点数, 分别表示冲动性/社交主动性.
14. NPC 的 secrets/beliefs/weakness 应依据 truth_leads 线索链设计: secret 对应线索事实, weakness.trigger 为可触发该 secret 的自然短语, 形成玩家可通过对话/物品触发真相的破防点.
"""


# ============================================================
# 字段说明(输出 schema)
# ============================================================
NPC_FIELD_SPEC = f"""[NPC 字段说明]
background: [必填] 字符串, 一句话 NPC 背景.
appearance: [必填] 字符串, 一句话外貌, 详细描述, 禁空话.
attire: [必填] 数组, 服装列表, 值为名词短语(服装/配饰名称), 禁止句子或动宾短语. 详细描述, 不输出部位, 禁止空数组, 禁止使用已有物品.
personality: [必填] 字符串, 一句话概括性格, 禁空话.
cognition: [必填] 数组, 以下字段没有则置空, NPC 的认知库(动态, 可增删):
  - {{content, type:"fact"}}  // 全部 NPC 知道的公开事实,没有则置空, 注意和个人秘密区分, 如果有公开事实, 全体npc都应该知道.
  - {{content, type:"secret", reveal_condition:"...", known_by:["npc_id"]}}  // 个人秘密, content 中内嵌来源(如"我做了XX"/"我听到了XX"). known_by 必须是合法 npc_id 字符串数组（来自 NPC 名单）,空数组表示无人知晓.
  - {{content, type:"belief", confidence:0-100}}  // 基于有限信息的推断
  - {{content, type:"forbidden", reason:"..."}}  // 拒绝谈论的话题
mood: [必填] 对象{{current, reason, since_tick, stability}}. current 白名单: {"/".join(sorted(VALID_MOODS))}. stability 白名单: {"/".join(sorted(VALID_STABILITY))}.
status: [必填] 字符串, NPC 的生存状态, 取值只能是 "alive" 或 "captured"。默认 "alive".
core_drive: [必填] 数组, NPC 的长期执念列表(可多条). 每条 {{goal, priority, serves}}. serves 建议值: {"/".join(sorted(VALID_SERVES))}.
affection: [必填] 整数, 初始好感度(根据 NPC 性格/role/与玩家的关系确定, 运行时动态变化).
self_interest: [必填] 浮点数 0.0-1.0, 表示NPC的自利倾向,数值越大,自利性越强.
moral_boundary: [必填] 浮点数 0.0-1.0, 表示NPC的道德边界,数值越大,道德性越强.
attachment: [必填] 浮点数 0.0-1.0, 表示NPC的依恋/深情倾向,数值越大,依恋性越强.
fears: [可选] 数组[字符串], NPC 的恐惧列表.
desires: [可选] 数组[字符串], NPC 的渴望列表.
perspective: [可选] 字符串, NPC 的解读滤镜(多疑/友善/偏见描述).
contradictions: [可选] 数组[字符串], NPC 的内在矛盾(不一致性来源).
impulsivity: [可选] 浮点数 0.0-1.0, 数值越大,冲动性越高(默认 0.5).
weakness: [可选] 数组[对象{{trigger, state}}] 或 []. trigger 为作为NPC的软肋, 自然短语. state 初始 "closed". 可多项,运行时可增删.
social_initiative: [可选] 浮点数 0.0-1.0, 社交主动性表示NPC在社交互动中的主动程度,数值越大,主动性越强.

[字段关联-通用]
personality 影响: impulsivity, social_initiative, perspective, affection
self_interest 影响: perspective, social_initiative, affection, fears, desires, contradictions
moral_boundary 影响: perspective, fears, desires, contradictions
attachment 影响: perspective, fears, desires, contradictions
core_drive 影响: weakness, fears, desires, contradictions
perspective 影响: cognition(belief confidence), affection
tone 影响: mood.current 
global_truth + role 影响: cognition (secret/belief)"""


# ============================================================
# 输出格式
# ============================================================
NPC_OUTPUT_FORMAT = """[输出格式-严格JSON, 无其他文字]
{
  "npcs": [
    {
      "id": "npc_1",
      "background": "...",
      "appearance": "...",
      "attire": ["衣物"],
      "personality": "...",
      "cognition": [
        {"content": "...", "type": "fact"},
        {"content": "...", "type": "secret", "reveal_condition": "...", "known_by": []},
        {"content": "...", "type": "belief", "confidence": 70},
        {"content": "...", "type": "forbidden", "reason": "..."}
      ],
      "mood": {"current": "平静", "reason": "开局", "since_tick": 0, "stability": "stable"},
      "status": "alive",
      "core_drive": [{"goal": "...", "priority": 100, "serves": "self"}],
      "affection": 100,
      "self_interest": 0.5,
      "moral_boundary": 0.5,
      "attachment": 0.5,
      "fears": ["..."],
      "desires": ["..."],
      "perspective": "...",
      "contradictions": ["..."],
      "impulsivity": 0.5,
      "social_initiative": 0.4,
      "weakness": [{"trigger": "...", "state": "closed"}]
    }
  ]
}"""


# ============================================================
# 内部自检
# ============================================================
NPC_SELF_CHECK = """[输出前内部自检(不输出)]
请重新阅读整个json,确定每个字段和全部npc血肉是否符合基本要求? 每个字段是否按照上面的影响关系来生成?"""


def _normalize_genre_list(raw, valid_set) -> List[str]:
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    out = []
    seen = set()
    for g in raw:
        g = str(g or "").strip().lower()
        if g and g in valid_set and g not in seen:
            out.append(g)
            seen.add(g)
    return out


def build_npc_prompt(
    backstory: str,
    global_truth: str,
    roster: List[Dict[str, Any]],
    style_profile: Optional[Dict[str, Any]] = None,
    scenes_detail: Optional[List[str]] = None,
    props_detail: Optional[List[str]] = None,
    time_start: str = "",
    truth_leads: Optional[List[Any]] = None,
) -> str:
    profile = _get_profile(style_profile)
    tone = profile["tone"]
    setting = profile["setting"]
    scale = profile["scale"]
    playability = profile["playability"]
    difficulty = profile["difficulty"]

    try:
        from world_prompt_builder import TONES, SETTINGS
        tone_cn = TONES.get(tone, {}).get("cn", tone) if tone else ""
        setting_cn = SETTINGS.get(setting, {}).get("cn", setting) if setting else ""
    except Exception:
        tone_cn = tone
        setting_cn = setting

    if not playability:
        playability = "basic"

    scenes_hint = ""
    if scenes_detail:
        scenes_hint = "已登记场景(含描述):\n" + "\n".join(scenes_detail)
    props_hint = ""
    if props_detail:
        props_hint = "已登记物品(含描述/归属/位置):\n" + "\n".join(props_detail)

    sections = []
    sections.append("你是角色铸造师. 给定NPC名单, 为每个NPC生成血肉.")
    sections.append("[铁律] 只输出严格JSON, 不要任何额外文字/说明/markdown标记. JSON必须合法: 双引号,无尾逗号,无注释.")
    sections.append(f"[剧本背景]\nbackstory: {backstory}\nglobal_truth: {global_truth}")
    sections.append(f"[NPC名单]\n{__import__('json').dumps(roster, ensure_ascii=False, indent=2)}")
    if scenes_hint:
        sections.append(f"[场景列表]\n{scenes_hint}")
    if props_hint:
        sections.append(f"[物品列表]\n{props_hint}")
    if time_start:
        sections.append(f"[开局时间]\n{time_start}")
    sections.append("[玩家选择]")
    if tone:
        sections.append(f"tone: {tone_cn}")
        sections.append("这个NPC应该营造什么感觉?")
    if setting:
        sections.append(f"setting: {setting_cn}")
        sections.append(f"这个NPC应该体现什么样的{setting_cn}特色?")
    sections.append(f"scale: {scale}")
    sections.append(f"difficulty: {difficulty}")
    sections.append(f"playability: {playability}")
    if truth_leads:
        try:
            tl_txt = __import__('json').dumps(truth_leads, ensure_ascii=False, indent=2)
        except Exception:
            tl_txt = str(truth_leads)
        sections.append(f"[线索链 truth_leads]\n{tl_txt}")
    sections.append(NPC_GENERAL_RULES)
    sections.append(NPC_FIELD_SPEC)
    sections.append(NPC_OUTPUT_FORMAT)
    sections.append(NPC_SELF_CHECK)

    return "\n\n".join(s for s in sections if s)



def get_tone_list() -> List[str]:
    try:
        return sorted(TONES.keys())
    except Exception:
        return []


def get_setting_list() -> List[str]:
    try:
        return sorted(SETTINGS.keys())
    except Exception:
        return []


def get_tone_info(tone: str) -> Optional[Dict[str, Any]]:
    try:
        return TONES.get(str(tone or "").strip().lower())
    except Exception:
        return None


def get_setting_info(setting: str) -> Optional[Dict[str, Any]]:
    try:
        return SETTINGS.get(str(setting or "").strip().lower())
    except Exception:
        return None
