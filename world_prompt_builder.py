"""世界提示词构建器：模块化拼装 world_genesis 的提示词。

按 style_profile 动态注入风格(tone)与类型(setting)插槽:
- tone: 主风格，决定基调感受
- setting: 主类型，决定场景/人物/道具特色
- playability: basic / enhanced (玩家交互/线索收集丰富度)
- difficulty: easy / normal / hard (推理链长度: 2 / 3-6 / 7+)
- scale: small / medium / large (NPC 1-3 / 3-8 / 8+, 场景 2-4 / 5-7 / 10+) 或自定义人数/场景数
"""
import json
import os
from constants import VALID_DIFFICULTIES, VALID_PLAYABILITIES, VALID_SCALES, VALID_TIME_PHASES, VALID_LOCK_MODES
from typing import Any, Dict, List, Optional
from constants import TONES, SETTINGS


# (removed DIFFICULTY_RULES and PLAYABILITY_RULES)


# ============================================================
# 通用总原则
# ============================================================
GENERAL_PRINCIPLES = """[总原则]
1. 随机性: 解析玩家要求和玩家选择; 风格适配题材, 不套固定模板.
2. 逻辑性: global_truth 每个可获取的关键事实必须在 truth_leads 有玩家可执行的获取路径.
3. 自洽性: 人物动机/时间/位置/物品归属/获取链必须自洽.
4. 规模性: 结合规模选择 + 玩家要求 + 题材复杂度 + 推理链长度决定.
5. 唯一性: 物品只能登记在 scenes.items/props/initial_items 三者之一; 场景名/物品名/NPC 名全局唯一.
6. 真实感: 世界应有不可知信息, 冗余细节, 环境一致性, 允许无剧情日常, 允许摆烂.
7. 可玩性: 允许生成一些虚假的道具/场景, 错误的引导玩家方向, 但是主线不能被破坏, 虚假道具/场景根据难度生成."""


# ============================================================
# 通用硬规则
# ============================================================
GENERAL_HARD_RULES = f"""[硬规则]
1. 所有关于姓名的内容都必须用姓名, 玩家没名字就用玩家准确指示, 不能用"你"这些指示代词.
2. truth_leads 每条 via 必须写成玩家可执行路径: 地点+对象(或二选一, 两者均已完成登记)+动作+玩家可获取的信息.
3. scenes[].locked = true时必须写必要信息, 钥匙必须在门禁外有明确获取途径.
4. 影响胜负/关键分支的机制, 必须在desc/NPC身份中有玩家可接触的落点.
5. ending_goal 中凡需做某件事, 场景或物品中必须有对应可操作落点.
6. 对话线索必须写清: 玩家在某地(也可以没有) + 玩家做什么 + npc会透漏什么.
7. 适当设伪线索链,根据难度选择. 伪线索或者可疑细节不用必须与 truth_leads 相关.
8. 剧本出现的地点必须是 scenes[].name 中已登记的场景名. key_name 必须是已登记的物品, bio_holder 必须是已登记的 NPC. 
9. 如果某场景 locked=true, 持有其解锁凭证的 NPC 初始 location 不能是该场景.
10. 同一物品不能在 props 或 scenes.items 或 initial_items 中同时出现.
11. 适当增加与主线无关的日常物品, 用于混淆视听, 增加调查难度. 这些物品desc中不应包含真相相关线索, 但是不提示玩家是无用物品.
12. 场景 desc 应包含"冗余细节", 单场景不要增加太多的无关物品.
13. 场景及其描述和物品生成应与 NPC 角色(可以伪装)对应, 风格统一, 不强行放违和物品埋线索.
14. 允许"无线索"的日常场景, 不是每个场景都要埋伏笔.
15. endings如果剧本需要多结局, 可以根据玩家要求来随机生成不同结局.
16. locked=true时lock_mode指定解锁方式: physical=物理锁(已注册物品); bio_holder填=NPC名; both=双重锁; either=二选一锁.
17. 钥匙/工具类物品自身不得设locked.生物锁=NPC本人姓名, 不生成凭证物品. bio_holder填写需要在场验证的NPC名(表示该NPC本人必须在场并同意帮忙)."""


# ============================================================
# 字段说明
# ============================================================
FIELD_SPEC = """[字段说明]
backstory: 200-300字开场白, 交代玩家身份/处境/为何在此, 结尾给1-2句开局可尝试的方向.
ending_goal: 玩家看到的目标. 只写要达成什么, 不写判定方法, 不泄露答案.
endings: 数组[{"id":"","condition":""}]. id结局编号, condition达成条件. 如果剧本需要多结局, 是否符合剧本多样性? 可玩性? 真实性? 等等.
global_truth: 玩家需推理出的完整事实, 后台判定用, 不向玩家明示. 
truth_leads: 数组[{"fact":"确定事实","via":"玩家可执行获取路径"}]. 线索链, 覆盖global_truth的全部事实, 完整推理链.
initial_scene: 开局场景名, 必须在scenes[].name中.
initial_items: 数组[{"name":"","desc":""}]. 只放玩家开局已持有或可立即使用的无锁小物品. 
scenes: 数组[{"name":"","desc":"","locked":false,"lock_mode":"","key_name":"","bio_holder":"","items":[]}].
  desc: 场景描述, 适当包含"冗余细节", 填充生活感, 真实感. 
  items: 数组[{"name":"","desc":"","locked":false,"lock_mode":"","key_name":"","bio_holder":""}].
    只生成能被玩家拾取的实体小物品. 严禁不可拾取的大型物体.
    平铺生成, 物品的额外信息写入desc. desc必须包含物品的空间位置描述.
npcs: 数组[{"id":"npc_1","name":"","role":"","location":""}]. id严格npc_1/npc_2连续. name全局唯一. role直指主线职能( 可伪装 ). location必须是scenes[].name.
props: 数组[{"name":"","holder":"","location":"","carried":true,"desc":"","locked":false,"lock_mode":"","key_name":"","bio_holder":""}].
  holder必须是npcs[].name之一, 无主物品降级为场景物品. location等于holder的location.desc: 物品描述. 
time_start根据剧本选择具体时段.时段只能取__TIME_PHASES__.</"""
FIELD_SPEC = FIELD_SPEC.replace("__TIME_PHASES__", "/".join(VALID_TIME_PHASES))


# ============================================================
# 输出格式
# ============================================================
OUTPUT_FORMAT = """[输出格式-严格JSON]
{
  "backstory": "",
  "ending_goal": "",
  "global_truth": "",
  "truth_leads": [{"fact": "", "via": ""}],
  "endings": [{"id": "ending_1", "condition": ""}],
  "initial_scene": "",
  "initial_items": [{"name": "", "desc": ""}],
  "scenes": [{"name": "", "desc": "", "locked": false, "lock_mode": "", "key_name": "", "bio_holder": "", "items": [{"name": "", "desc": "", "locked": false, "lock_mode": "", "key_name": "", "bio_holder": ""}]}],
  "props": [{"name": "", "holder": "", "location": "", "carried": true, "desc": "", "locked": false, "lock_mode": "", "key_name": "", "bio_holder": ""}],
  "time_start": "",
  "npcs": [{"id": "npc_1", "name": "", "role": "", "location": ""}]
}"""


# ============================================================
# 内部自检
# ============================================================
SELF_CHECK = """[输出前内部自检(不输出)]
请重新阅读整个json,确定每个字段和整体剧本架构是否符合基本要求? 剧本内容是否符合玩家选择? 整个剧本是否符合硬规则要求?"""


# ============================================================
# 辅助函数
# ============================================================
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


def _get_profile(style_profile: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    sp = style_profile if isinstance(style_profile, dict) else {}
    tone = str(sp.get("tone", "") or "").strip().lower()
    if tone not in TONES:
        tone = tone if tone else ""
    setting = str(sp.get("setting", "") or "").strip().lower()
    if setting not in SETTINGS:
        setting = setting if setting else ""
    scale = str(sp.get("scale", "") or "").strip()
    if not scale:
        scale = "medium"
    playability = str(sp.get("playability", "") or "").strip().lower()
    if playability not in VALID_PLAYABILITIES:
        playability = "basic"
    difficulty = str(sp.get("difficulty", "") or "").strip().lower()
    if difficulty not in VALID_DIFFICULTIES:
        difficulty = "normal"
    return {
        "tone": tone,
        "setting": setting,
        "scale": scale,
        "playability": playability,
        "difficulty": difficulty,
    }


def _scale_hint(scale: str) -> str:
    if scale == "small":
        return "规模: small (NPC 1-3人, 场景 2-4个)"
    if scale == "large":
        return "规模: large (NPC 8+人, 场景 10+个)"
    if scale in ("medium", ""):
        return "规模: medium (NPC 3-8人, 场景 5-7个)"
    return f"规模: {scale}"


def _style_section(profile: Dict[str, Any]) -> str:
    tone = profile.get("tone", "")
    setting = profile.get("setting", "")
    parts = []
    if tone:
        cn = TONES.get(tone, {}).get("cn", tone)
        parts.append(f"[主风格: {cn}]")
    if setting:
        cn = SETTINGS.get(setting, {}).get("cn", setting)
        parts.append(f"[主类型: {cn}]")
    if not parts:
        parts.append("[风格/类型: 未指定, 由导演根据玩家要求自行适配]")
    return "\n".join(parts)


def build_world_prompt(task: str, style_profile: Optional[Dict[str, Any]] = None, player_name: str = "") -> str:
    profile = _get_profile(style_profile)

    sections = []
    sections.append("你是互动叙事导演. 按玩家要求直接生成剧本世界.")
    sections.append("[铁律] 只输出纯净JSON, 其他都不要.JSON必须合法: 双引号、无尾逗号、无注释.")
    sections.append(f"[玩家要求] {task}")
    sections.append("[玩家选择]")
    if player_name:
        sections.append(f"player_name: {player_name}")
    tone_cn = TONES.get(profile["tone"], {}).get("cn", profile["tone"])
    sections.append(f"tone: {tone_cn}")
    sections.append("这个剧本的场景、背景、真相应该营造什么感觉？")
    setting_cn = SETTINGS.get(profile["setting"], {}).get("cn", profile["setting"])
    sections.append(f"setting: {setting_cn}")
    sections.append(f"这个剧本的场景、人物、道具应该体现什么样的{setting_cn}特色？")
    scale = profile["scale"]
    if scale == "small":
        sections.append("scale: small (NPC 1-3人, 场景 2-4个)")
    elif scale == "medium":
        sections.append("scale: medium (NPC 3-8人, 场景 5-7个)")
    elif scale == "large":
        sections.append("scale: large (NPC 8+人, 场景 10+个)")
    else:
        sections.append(f"scale: {scale}")
    sections.append(f"difficulty: {profile['difficulty']}")
    sections.append(f"playability: {profile['playability']}")
    sections.append(GENERAL_PRINCIPLES)
    sections.append(GENERAL_HARD_RULES)
    sections.append(FIELD_SPEC)
    sections.append(OUTPUT_FORMAT)
    sections.append(SELF_CHECK)

    return "\n\n".join(s for s in sections if s)


def get_tone_list() -> List[str]:
    return sorted(TONES.keys())


def get_setting_list() -> List[str]:
    return sorted(SETTINGS.keys())


def get_tone_info(tone: str) -> Optional[Dict[str, Any]]:
    return TONES.get(str(tone or "").strip().lower())


_STYLE_REGISTRY_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "style_registry.json")


def _load_style_registry() -> dict:
    try:
        if os.path.exists(_STYLE_REGISTRY_PATH):
            with open(_STYLE_REGISTRY_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                data.setdefault("tone", {})
                data.setdefault("setting", {})
                return data
    except Exception:
        pass
    return {"tone": {}, "setting": {}}


def _save_style_registry(data: dict) -> None:
    try:
        with open(_STYLE_REGISTRY_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def merge_style_registry() -> None:
    reg = _load_style_registry()
    for kind, store in (("tone", TONES), ("setting", SETTINGS)):
        for key, entry in (reg.get(kind) or {}).items():
            if isinstance(entry, dict) and key not in store:
                store[key] = {"cn": entry.get("cn", key)}


def get_style_choices(kind: str):
    store = TONES if kind == "tone" else SETTINGS
    return [(k, (v.get("cn") if isinstance(v, dict) else k)) for k, v in store.items()]


_CN_TO_EN: Dict[str, str] = {
    "悬疑": "mystery", "温馨": "cozy", "恐怖": "horror", "浪漫": "romance",
    "惊悚": "thriller", "喜剧": "comedy", "悲剧": "tragedy", "黑色": "noir",
    "心理": "psychological", "冒险": "adventure", "超自然": "supernatural", "生存": "survival",
    "校园": "school", "职场": "workplace", "医疗": "medical", "法律": "legal",
    "历史": "historical", "奇幻": "fantasy", "科幻": "sci_fi", "赛博": "cyberpunk",
    "家庭": "family", "西部": "western", "末日": "doomsday", "武侠": "wuxia",
    "仙侠": "xianxia", "军事": "military", "体育": "sports", "侦探": "detective",
    "谍战": "espionage",
}


def _make_style_key(text: str, kind: str = None) -> str:
    text = str(text or "").strip()
    if not text:
        return "custom"
    if text.isascii():
        base = "".join(ch for ch in text.lower() if ch.isalnum())
        if base:
            return base
    store = TONES if kind == "tone" else (SETTINGS if kind == "setting" else None)
    if store is not None:
        for k, v in store.items():
            if isinstance(v, dict) and str(v.get("cn", "")).strip() == text:
                return k
    if text in _CN_TO_EN:
        return _CN_TO_EN[text]
    for st in (TONES, SETTINGS):
        for k, v in st.items():
            if isinstance(v, dict) and str(v.get("cn", "")).strip() == text:
                return k
    base = "".join(ch for ch in text.lower() if ch.isalnum() and ch.isascii())
    return base or "custom"
def register_style(kind: str, cn_name: str) -> str:
    store = TONES if kind == "tone" else SETTINGS
    key = _make_style_key(cn_name, kind)
    suffix = 1
    while key in store:
        suffix += 1
        key = f"{_make_style_key(cn_name, kind)}_{suffix}"
    entry = {
        "cn": cn_name.strip() or key,
    }
    store[key] = entry
    reg = _load_style_registry()
    reg.setdefault(kind, {})
    reg[kind][key] = entry
    _save_style_registry(reg)
    return key


merge_style_registry()

merge_style_registry()
