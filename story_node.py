"""剧情判定节点（story_keeper）：世界事件分发、玩家线索、世界动态三路输出。

三路输出规则：
  1. 世界事件（世界认知，NPC 与玩家都能感知的大事）。
     以 fact 类型写入相关 NPC 的 cognition，通过 npcs 字段下发；
     利用 merge_npc Reducer 做深合并，各 NPC 只改自己的认知，互不覆盖。
  2. 玩家线索（玩家私有知觉）：输出 player_revealed_clues（List[str]）。
  3. 世界动态（玩家私有，世界跟着玩家做出的举动）：输出 ui_events，
     type 为 "world_dynamic" 的 dict 列表，与已重构节点兼容。

旧字段兼容：
  - pending_intent：已废弃，本节点不再读取或处理。
  - world_events：已废弃，本节点不再输出此字段；世界事件统一归入 NPC fact 认知。

触发：非“调查/打开/场景移动”指令，analysis_counter > 0，每 5 轮一次（可自行调整步长）。
去重：已发过的线索 / 世界动态 / NPC fact 不再重复下发。
"""

import copy
import re

from langchain_core.messages import HumanMessage

from config import judge_llm
from state import AgentState
from world_memory_store import write_world_memory


def _too_similar(new: str, existing: list) -> bool:
    def _chars(s: str) -> set:
        return set(re.sub(r"[^\u4e00-\u9fa5a-zA-Z0-9]", "", s))
    for old in existing:
        if new == old:
            return True
        if new in old or old in new:
            return True
        a, b = _chars(new), _chars(old)
        if a and b and (len(a & b) / len(a | b)) >= 0.6:
            return True
        if re.search(re.escape(new), old) or re.search(re.escape(old), new):
            return True
    return False


def _dialog_window(history: list, start_idx: int, npcs: dict) -> str:
    lines = []
    for e in history[start_idx:]:
        if not isinstance(e, dict):
            continue
        sp = e.get("speaker")
        if sp == "system":
            continue
        content = e.get("content", "")
        if content == "（对方垂下眼帘，没有说话。）":
            continue
        if sp == "user":
            lines.append(f"玩家：{content}")
        else:
            nname = (npcs.get(sp) or {}).get("name", sp)
            lines.append(f"{nname}：{content}")
    return "\n".join(lines)


def _recent_world_context(thread_id: str, limit: int = 10) -> str:
    """读取最近的世界流程记忆，供 LLM 判断世界最近发生了什么。"""
    if not thread_id:
        return "（无）"
    try:
        from rag_manager import get_world_memory
        return get_world_memory(thread_id, limit) or "（无）"
    except Exception:
        return "（无）"
def _npc_existing_facts(npcs: dict) -> str:
    """读取各 NPC 已有的 fact 认知，用于去重提示。"""
    lines = []
    for nid, info in (npcs or {}).items():
        if not isinstance(info, dict):
            continue
        name = info.get("name", nid)
        cognition = info.get("cognition") or []
        facts = [
            str(c.get("content", "")).strip()
            for c in cognition
            if isinstance(c, dict) and c.get("type") == "fact" and c.get("content")
        ]
        if facts:
            lines.append(f"{name}: " + "；".join(facts))
    return "\n".join(lines) if lines else "（无）"


def _build_prompt(
    window: str,
    existing_clues: list,
    existing_dynamics: list,
    npc_facts: str,
    global_truth: str,
    ending_goal: str,
    recent_history: str,
    truth_leads=None,
    endings=None,
) -> str:
    clues_txt = "\n".join(f"- {c}" for c in (existing_clues or [])[-6:]) or "（无）"
    dynamics_txt = "\n".join(f"- {d}" for d in (existing_dynamics or [])[-6:]) or "（无）"
    truth_leads_txt = "\n".join(f"- {x}" for x in (truth_leads or [])) or "（无）"
    endings_txt = "\n".join(f"- {x}" for x in (endings or [])) or "（无）"
    return (
        "你是剧情判定官。从[近期对话]、[最近世界事件/定时事件]和[NPC已有认知]中，\n"
        "判断本轮应产出的三类内容：\n"
        "[核心铁律]\n"
        "1. 只处理与[主线目标]或[真相]直接相关的重大事件。\n"
        "2. 日常动作/寒暄/进门/身体接触属于无意义交互，不算线索，不算世界动态。\n"
        "3. 无实质进展就输出空数组和空字符串，宁可空也不记废话。\n"
        "4. 查重：与[最近已知线索]、[最近已知世界动态]、[NPC已有认知]比对，\n"
        "   同义/包含/高度相似一律丢弃，不重复下发。\n"
        "[字段定义]\n"
        "world_facts: 世界认知（NPC 与玩家都能感知的大事）。每项 {npc_id, fact}。\n"
        "   fact 为一句 ≤20 字的客观事实，只写真正新增的已知信息（真相/身份/地点/物品用途/机制/约定）。\n"
        "   npc_id 必须是已登记 NPC 的 id。只给确实应知晓此事的 NPC。\n"
        "player_clues: 玩家私有线索。每项一句 ≤15 字，只写真正新增的已知信息。\n"
        "world_dynamics: 玩家私有的世界动态（世界跟着玩家做出的举动）。每项 ≤15 字。\n"
        "[判定参考真相-后台]\n"
        f"{global_truth}\n"
        f"[主线目标] {ending_goal}\n"
        f"[真相线索]\n{truth_leads_txt}\n"
        f"[结局列表]\n{endings_txt}\n"
        f"[最近已知线索]\n{clues_txt}\n"
        f"[最近已知世界动态]\n{dynamics_txt}\n"
        f"[NPC已有认知(fact)]\n{npc_facts}\n"
        f"{recent_history}\n\n"
        "[输出格式-只输出JSON, 不要任何额外文字]\n"
        '{"world_facts": [{"npc_id": "", "fact": ""}], "player_clues": [], "world_dynamics": []}'
    )


async def story_keeper(state: AgentState, config=None) -> dict:
    history = state.get("history", []) or []
    npcs = state.get("npcs") or {}
    counter = int(state.get("analysis_counter") or 0)
    last_idx = int(state.get("last_clue_idx") or 0)
    user_msg = state.get("user_msg", "")

    thread_id = ""
    if isinstance(config, dict):
        thread_id = config.get("configurable", {}).get("thread_id", "")
    else:
        try:
            thread_id = getattr(config, "configurable", {}).get("thread_id", "")
        except Exception:
            thread_id = ""

    _stripped = user_msg.lstrip().lstrip("!").strip()
    is_command = (
        user_msg.lstrip().startswith("!")
        and _stripped.startswith(("调查", "打开", "给", "去", "偷", "提示", "结局是"))
    )

    run = False
    if not is_command:
        counter = int(state.get("analysis_counter") or 0)
        if counter > 0 and counter % 5 == 0:
            run = True

    out = {"analysis_counter": counter, "run_story": False}
    if not run:
        return out

    existing_clues = list(state.get("player_revealed_clues") or [])
    existing_dynamics = [
        str(e.get("content", "")) for e in (state.get("ui_events") or [])
        if isinstance(e, dict) and str(e.get("type", "")) == "world_dynamic"
    ]
    npc_facts = _npc_existing_facts(npcs)
    recent_history = _recent_world_context(thread_id, 5)
    truth_leads = state.get("truth_leads") or []
    endings = state.get("endings") or []

    prompt = _build_prompt(
        "", existing_clues, existing_dynamics, npc_facts,
        state.get("global_truth", ""), state.get("ending_goal", ""), recent_history,
        truth_leads=truth_leads, endings=endings,
    )

    try:
        resp = await judge_llm.ainvoke([HumanMessage(content=prompt)])
        parsed = _parse_json(resp.content)
    except Exception:
        parsed = {}

    raw_facts = parsed.get("world_facts", [])
    if not isinstance(raw_facts, list):
        raw_facts = []
    raw_clues = parsed.get("player_clues", [])
    if not isinstance(raw_clues, list):
        raw_clues = []
    raw_dynamics = parsed.get("world_dynamics", [])
    if not isinstance(raw_dynamics, list):
        raw_dynamics = []

    # =======================================================================
    # 输出 1：世界事件（世界认知）→ 写入 NPC cognition.fact（通过 npcs 字段下发）
    # =======================================================================
    npcs_patch = {}
    all_npc_ids = set(npcs.keys())

    existing_fact_by_npc = {}
    for nid, info in npcs.items():
        if not isinstance(info, dict):
            continue
        cognition = info.get("cognition") or []
        facts = [
            str(c.get("content", "")).strip()
            for c in cognition
            if isinstance(c, dict) and c.get("type") == "fact" and c.get("content")
        ]
        existing_fact_by_npc[nid] = set(facts)

    new_facts = []
    for item in raw_facts:
        if not isinstance(item, dict):
            continue
        nid = str(item.get("npc_id", "")).strip()
        fact = str(item.get("fact", "")).strip()
        if not nid or not fact or nid not in all_npc_ids:
            continue
        if fact in existing_fact_by_npc.get(nid, set()):
            continue
        if _too_similar(fact, list(existing_fact_by_npc.get(nid, set()))):
            continue
        new_facts.append({"npc_id": nid, "fact": fact})
        existing_fact_by_npc.setdefault(nid, set()).add(fact)

    if new_facts:
        for nf in new_facts:
            nid = nf["npc_id"]
            fact_entry = {"type": "fact", "content": nf["fact"]}
            info = npcs.get(nid) or {}
            cog = [copy.deepcopy(c) for c in (info.get("cognition") or []) if isinstance(c, dict)]
            if fact_entry not in cog:
                cog.append(fact_entry)
            npcs_patch.setdefault(nid, {})["cognition"] = cog

    # =======================================================================
    # 输出 2：玩家线索 → player_revealed_clues（玩家私有）
    # =======================================================================
    new_clues = []
    for c in raw_clues:
        if not isinstance(c, str):
            continue
        c = c.strip()
        if not c:
            continue
        if _too_similar(c, existing_clues):
            continue
        new_clues.append(c)

    # =======================================================================
    # 输出 3：世界动态 → ui_events（玩家私有，world_dynamic 类型）
    # =======================================================================
    new_dynamics = []
    for d in raw_dynamics:
        if not isinstance(d, str):
            continue
        d = d.strip()
        if not d:
            continue
        if _too_similar(d, existing_dynamics):
            continue
        new_dynamics.append(d)

    # =======================================================================
    # 组装输出
    # =======================================================================
    if npcs_patch:
        out["npcs"] = npcs_patch
    if new_clues:
        out["player_revealed_clues"] = new_clues

    # 世界动态：线索节点判定的 world_dynamics + world_facts 大事（玩家可见）
    dynamic_list = []
    for d in new_dynamics:
        d = d.strip()
        if d:
            dynamic_list.append(d)
    for nf in new_facts:
        fact = nf["fact"].strip()
        if fact:
            dynamic_list.append(fact)
    if dynamic_list:
        out["ui_events"] = [
            {"type": "world_dynamic", "content": d} for d in dynamic_list
        ]

    if thread_id and (new_facts or new_clues or new_dynamics):
        try:
            parts = []
            for nf in (new_facts or []):
                parts.append(str(nf.get("fact", "")).strip())
            for d in (new_dynamics or []):
                parts.append(str(d).strip())
            for c in (new_clues or []):
                parts.append(str(c).strip())
            summary = "；".join(p for p in parts if p)
            if summary:
                write_world_memory(thread_id, "system", "story_summary", summary, {"tick": int(state.get("world_tick") or 0)})
        except Exception:
            pass

    out["last_clue_idx"] = len(history)
    out["run_story"] = True
    return out