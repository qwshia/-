"""全局常量表:白名单、枚举、数值范围等,供所有节点查询.

放数据的就放数据,做逻辑的就做逻辑.
不要把常量放在 utils.py 或 world.py 中(utils.py 负责通用工具函数,world.py 负责世界生成逻辑).
新增内容只需在此文件中添加,消费方自动生效.
"""

from typing import Any, Dict, List, Optional

# ============================================================
# World 相关白名单
# ============================================================
VALID_LOCK_MODES = {"physical", "bio", "both", "either"}
VALID_DIFFICULTIES = {"easy", "normal", "hard"}
VALID_PLAYABILITIES = {"basic", "enhanced"}
VALID_SCALES = {"small", "medium", "large"}
VALID_PACES = {"slow", "medium", "fast"}

# 无钥匙词(world 专用,用于校验 key_name)
NO_KEY_WORDS = {"拉链", "直接拉开", "拉开", "无需钥匙", "无钥匙", "直接打开", "直接掀开"}

# ============================================================
# 跨模块共享白名单
# ============================================================
VALID_TIME_PHASES = ["清晨", "上午", "正午", "午后", "黄昏", "夜晚", "深夜", "凌晨"]
ACTIONS_PER_TIME_PHASE = 5

# ============================================================
# NPC 相关白名单
# ============================================================
VALID_MOODS = {"平静", "焦虑", "烦躁", "愉悦", "恐惧", "压抑"}
VALID_STABILITY = {"stable", "volatile", "fragile"}
VALID_STATUSES = {"alive", "absent", "dead", "captured"}
VALID_COGNITION_TYPES = {"fact", "secret", "belief", "forbidden"}
VALID_SERVES = {"self", "other", "faction", "group", "player"}

# ============================================================
# 意图池白名单（供 arbiter_node / npc_node / p2p_node 等查询）
# 拆分为 npc 侧与 social 侧，按使用场景引用
# ============================================================
VALID_INTENT_KINDS = {
    "idle": "发呆/拒绝,无动作(target/detail 可空)",
    "move": "移动到某场景(target=场景名)",
    "take": "拿取物品(target=物品名,可来自同场景/NPC/玩家)",
    "give": "给予物品(target=物品名,接收方为玩家或NPC, 必须是随身携带的物品)",
    "put_on": "穿上衣物(target=衣物名)",
    "take_off": "脱下衣物(target=衣物名)",
    "chat": "想与某人交流, 不能是玩家(target=对方NPC名,需同场景)",
    "steal": "偷窃物品(target=同场景人物名)",
    "sabotage": "破坏物品(target=同场景物品名,同场景)",
    "short_plan": "短期计划(target=事件描述).触发难度高, 当直接意图无法完成时可用此标签, 几乎能完成你想做的所有事. 需要是非常重要的大事",
    "spread_rumor": "传播舆论(target=rumor内容摘要; detail 必须 mode=create|spread; to=目标NPC; credibility=0-1)",
}

VALID_SOCIAL_INTENT_KINDS = {
    "protect": "保护某人, 不能是玩家(target=NPC名,需同场景;可附带属性变化,单选或多选)",
    "betray": "背叛/出卖某人, 不能是玩家(target=NPC名,需同场景;可附带属性变化,单选或多选)",
    "comfort": "安慰某人, 不能是玩家(target=NPC名,需同场景;可附带属性变化,单选或多选)",
    "warn": "警告某人危险, 不能是玩家(target=NPC名,需同场景;可附带属性变化,单选或多选)",
    "accuse": "指控某人, 不能是玩家(target=NPC名,需同场景;可附带属性变化,单选或多选)",
    "info_channel": "引荐两人认识/信息渠道(target=两个被介绍者NPC名,发起者为via)",
    "secret_shared": "泄密:主动分享自己的秘密(target=NPC名,需同场景;)",
    "secret_leverage": "要挟:利用对方秘密(target=NPC名)",
    "secret_leveraged": "被要挟:记录/回应被对方要挟(target=NPC名)",
    "alliance": "结盟(target=NPC名)",
    "rivalry": "敌对(target=NPC名)",
    "kinship": "亲属关系(target=NPC名)",
    "disconnect": "断开两人关系(target=NPC名)",
    "faction_join": "本人加入阵营(target=阵营)",
    "faction_leave": "本人退出阵营(target=阵营)",
    "spread_rumor": "传播舆论(target=rumor内容摘要; detail 可含 mode=create|spread; to=目标NPC; credibility=0-1)",
}

# 合并集合，供 arbiter / parser 校验时使用
ALL_INTENT_KINDS = set(VALID_INTENT_KINDS) | set(VALID_SOCIAL_INTENT_KINDS)

# 复合意图（可附带属性变化），由描述文本派生，供 p2p prompt 分组与 social 节点参考
SOCIAL_COMPOSITE_INTENTS = {k for k, v in VALID_SOCIAL_INTENT_KINDS.items() if "可附带" in v}

# 意图能力元数据（非白名单；供 prompt 过滤与下游节点分派使用）
INTENT_CATEGORY = {
    "move": "move",
    "take": "item", "give": "item", "steal": "item", "sabotage": "item",
    "put_on": "attire", "take_off": "attire",
}

# ============================================================
# 社交边属性标签白名单（供 social_node / p2p prompt 使用）
# ============================================================
VALID_SOCIAL_EDGE_TAGS = {
    "trust": "目标 | ±数值  修改对目标的信任度(0-1)",
    "affinity": "目标 | ±数值  修改对目标的亲和度(0-1)",
    "fear": "目标 | ±数值  修改对目标的畏惧度(0-1)",
    "resentment": "目标 | ±数值  修改对目标的怨恨度(0-1)",
    "dependency": "目标 | ±数值  修改对目标的依赖度(0-1)",
    "familiarity": "目标 | ±数值  修改对目标的熟悉度(0-1)",
}

# ============================================================
# 公共提示词片段（供 npc_node_prompt_builder / p2p 等复用）
# ============================================================
TAIL_RULES_COMMON = (
    "[规则] 每个标签只表达一个变更; 多变更必须拆成多个独立标签; [intent:] 整轮最多一个.\n"
    "[白名单] [intent:] 的类型必须来自当前意图池, 严禁自造类型.\n"
    "[场景] 带'需同场景'的意图仅在目标与你同场景时输出.\n"
    "[未知] 无法确定时必须输出 [intent: idle].\n"
    "[输出] 如果你输出了 [intent:] 标签，台词中必须体现该意图的内容.\n"
)

# 社交侧约束（供 p2p / social 节点 prompt 使用）
TAIL_RULES_SOCIAL = (
    "[频率] 非NPC侧意图(包括short_plan和spread_rumor)每3轮最多触发1次(特殊情况除外), 且 detail 必须说明触发原因,无理由不得输出.\n"
    "[社交] 复合意图必须指定目标 NPC; 属性变化写入 detail, 格式 属性:+/-数值(如 trust:+0.1, fear:+0.05), 可多属性.\n"
    "[关系] 社交边属性标签修改对某 NPC 的关系数值, 格式 [属性名: 目标NPC名 | +/-数值](如 [trust: 张三 | +0.1]), 每次只改一个属性.\n"
    "[冗余] 若本轮已输出 composite 意图并附带了属性变化, 则不要再单独输出对应的 [属性名:] 标签.\n"
    "[同步] 输出 composite 意图 (描述含\"可附带\"的 social 意图) 时, 对方 NPC 必须在同一轮同步输出对应的单属性标签修改意图, 以建立反向有向边.\n"
    "[同步] 创建有向边 (除 info_channel 外) 时, 目标 NPC 必须在同一轮同步输出反向创建意图, 确保双方数据同步下发, 不依赖兜底.\n"
    "[舆论] spread_rumor 格式: [intent: spread_rumor | 内容摘要 | mode=create|spread; to=目标NPC; credibility=0-1]. create 时 source=发出者, spread 时 source 不变.\n"
)

# ============================================================
# NPC 状态标签白名单（npc_node prompt + 解析器共用）
# dict: key = 标签名, value = 描述（含难易/条件提示）
# 意图池由 VALID_INTENT_KINDS 负责, 不在此白名单
# 分隔符约定：上下文列表多值用半角 ";"；单标签内复合子字段用 "|"（belief/secret/forbidden/core_drive/weakness_add）
# ============================================================
VALID_NPC_STATE_TAGS = {
    "affection": "N  好感度变化值(单次 <= +-20, 易, 随互动)",
    "mood": "情绪|原因  NPC 自身情绪变化(易, 参考 stability 节奏, 不必每轮变; 可选:" + "/".join(sorted(VALID_MOODS)) + ")",

    "fears": "+内容 / -内容  新增/移除恐惧(中, 需明确触发, 参考短期目标/其他状态连锁)",
    "desires": "+内容 / -内容  新增/移除渴望(中, 需明确触发, 参考短期目标/其他状态连锁)",
    "contradictions": "+内容 / -内容  新增/移除内在矛盾(中, 参考已有认知)",
    "perspective": "内容 修正解读倾向(中, 参考已有认知)",
    "belief": "+内容 / -内容|置信度  新增/修正信念(中, 同内容已存在则更新置信度; 基于已有内容推断)",
    "fact": "+内容 / -内容  NPC 获知/遗忘事实(全体NPC共知的公开事实, 不会因一两句话就变, 慎重输出)",
    "secret": "+内容 / -内容 | reveal_condition | known_by 新增/移除秘密(中; 新增必须给 reveal_condition, known_by 默认 [])",
    "forbidden": "+内容 / -内容| reason / 新增/移除拒绝话题(中; reason 默认 不愿透露)",
    "weakness": "hit  软肋被击穿(仅 hit)",
    "weakness_add": "trigger  新增弱肋(中, 依世界事实动态修改)",
    "weakness_remove": "trigger  移除弱肋(中, 依世界事实动态修改)",
    "reveal": "秘密内容摘要  决定透露秘密(触发条件 = 秘密的 reveal_condition 被命中)",
    "key_memory": "内容  将本轮有影响的大事记入关键记忆(自由文本, NPC 主观视角)",
    "self_interest": "+N / -N  自利倾向变化(难, 仅重大事件/崩溃, 0-1 钳制)",
    "moral_boundary": "+N / -N  道德边界变化(难, 仅重大事件/崩溃, 0-1 钳制)",
    "attachment": "+N / -N  依恋变化(难, 仅重大事件/崩溃, 0-1 钳制)",
    "core_drive": "+内容/-内容|服务|优先级  新增/删除核心驱动力(中; 新增必须给目标、服务对象(self/player/other)和优先级数值; 可多条)",
}

# ============================================================
# NPC 输出标签主白名单（供 npc_node / p2p_node / parser 查询）
# 子表: VALID_NPC_STATE_TAGS (状态变更), VALID_INTENT_KINDS (意图池)
# ============================================================
VALID_NPC_OUTPUT_TAGS = set(VALID_NPC_STATE_TAGS) | {"intent"}

# ============================================================
# 数值范围
# ============================================================
AFFECTION_MIN = -100
AFFECTION_MAX = 500
INITIAL_AFFECTION_MIN = -100
INITIAL_AFFECTION_MAX = 200
FLOAT_FIELD_MIN = 0.0
FLOAT_FIELD_MAX = 1.0

# NPC 间连接类型（一条边上可同时存在多种）——裸 token，供代码校验与运行时使用
VALID_CONNECTION_TYPES = {
    "secret_shared", "secret_leverage", "secret_leveraged", "alliance", "rivalry",
    "kinship", "info_channel",
}
# 仅用于提示词展示的描述（不参与校验）：帮助模型理解每个连接类型含义
CONNECTION_TYPE_DESCRIPTIONS = {
    "secret_shared": "共享秘密:A 与 B 互知同一秘密(双向)",
    "secret_leverage": "要挟:A 知道 B 的秘密(A→B);必须与 B→A 的 secret_leveraged 成对出现",
    "secret_leveraged": "被要挟:B 不知 A 知道 B 的秘密(B→A);与 A→B 的 secret_leverage 成对出现",
    "alliance": "联盟",
    "rivalry": "敌对",
    "kinship": "亲属",
    "info_channel": "第三者牵线：经第三人介绍认识，边的 via=介绍人 id",
}
# 阵营间关系类型
VALID_FACTION_RELATION_TYPES = {"ally", "hostile", "neutral"}
# 社交更新指令操作类型（并发节点追加指令, social_node 统一消费）
VALID_SOCIAL_UPDATE_OPS = {
    "interact", "reveal", "set", "connect", "disconnect", "faction_join",
    "faction_leave", "rumor_create", "rumor_spread", "player_catalyst", "edge_delta",
}
# 关系边数值属性名（0.0-1.0）
VALID_EDGE_ATTRS = {
    "familiarity", "trust", "affinity", "fear", "resentment", "dependency",
}
# 关系边交互类型
# 关系边交互类型（记录互动来源,用于衰减/上下文）
VALID_INTERACTION_TYPES = {
    "dialog", "p2p", "bg_chat", "contest", "help", "betrayal",
    "witness", "introduction",
}

# ============================================================
# 风格/类型白名单（供 world_prompt_builder / npc_genesis 等查询）
# 键为英文标识，值含 cn（中文解释）；支持玩家自定义输入追加
# ============================================================
TONES: Dict[str, Dict[str, Any]] = {
    "mystery": {"cn": "悬疑"},
    "cozy": {"cn": "温馨"},
    "horror": {"cn": "恐怖"},
    "romance": {"cn": "浪漫"},
    "thriller": {"cn": "惊悚"},
    "comedy": {"cn": "喜剧"},
    "tragedy": {"cn": "悲剧"},
    "noir": {"cn": "黑色"},
    "psychological": {"cn": "心理"},
    "adventure": {"cn": "冒险"},
    "supernatural": {"cn": "超自然"},
    "survival": {"cn": "生存"},
}

SETTINGS: Dict[str, Dict[str, Any]] = {
    "school": {"cn": "校园"},
    "workplace": {"cn": "职场"},
    "medical": {"cn": "医疗"},
    "legal": {"cn": "法律"},
    "historical": {"cn": "历史"},
    "fantasy": {"cn": "奇幻"},
    "sci_fi": {"cn": "科幻"},
    "cyberpunk": {"cn": "赛博"},
    "family": {"cn": "家庭"},
    "western": {"cn": "西部"},
    "post_apocalyptic": {"cn": "末日"},
    "wuxia": {"cn": "武侠"},
    "xianxia": {"cn": "仙侠"},
    "military": {"cn": "军事"},
    "sports": {"cn": "体育"},
    "detective": {"cn": "侦探"},
    "espionage": {"cn": "谍战"},
}
