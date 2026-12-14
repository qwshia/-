"""共享提示词上下文块：NPC 人设 / 社交 / 世界动态。

统一 npc_node_prompt_builder、p2p_node、bystander_node 等节点的注入字段与措辞，
其它提示词节点以此为参考，按需裁剪字段。
"""
from typing import Any, Dict, List, Optional


def _fmt(v, default=""):
    if v is None:
        return default
    if isinstance(v, str):
        return v.strip() or default
    return v


def npc_persona_block(ctx: Dict[str, Any], *, include_short_plan: bool = True) -> str:
    """NPC 人设块：角色 + 价值观 + 状态 + 特质 + 认知 + 关键/近期记忆 + 短期计划。"""
    name = _fmt(ctx.get("name"), "")
    role = _fmt(ctx.get("role"), "路人")
    attire_text = _fmt(ctx.get("attire_text"), "无")
    personality = _fmt(ctx.get("personality"), "普通")
    appearance = _fmt(ctx.get("appearance"), "普通")
    background = _fmt(ctx.get("background"), "（无）")
    core_drive_txt = _fmt(ctx.get("core_drive_txt"), "(无长期执念)")
    self_interest = float(ctx.get("self_interest", 0.5) or 0.5)
    moral_boundary = float(ctx.get("moral_boundary", 0.5) or 0.5)
    attachment = float(ctx.get("attachment", 0.5) or 0.5)
    impulsivity = float(ctx.get("impulsivity", 0.5) or 0.5)
    social_initiative = float(ctx.get("social_initiative", 0.4) or 0.4)
    mood_txt = _fmt(ctx.get("mood_txt"), "当前情绪：平静")
    status = _fmt(ctx.get("status"), "alive")
    fears_txt = _fmt(ctx.get("fears_txt"), "（无）")
    desires_txt = _fmt(ctx.get("desires_txt"), "（无）")
    contradictions_txt = _fmt(ctx.get("contradictions_txt"), "（无）")
    perspective = _fmt(ctx.get("perspective"), "")
    facts_txt = _fmt(ctx.get("facts_txt"), "(无)")
    secrets_txt = _fmt(ctx.get("secrets_txt"), "(无)")
    beliefs_txt = _fmt(ctx.get("beliefs_txt"), "(无)")
    forbidden_txt = _fmt(ctx.get("forbidden_txt"), "(无)")
    memory_key = _fmt(ctx.get("memory_key"), "")
    recent_life = _fmt(ctx.get("recent_life"), "")
    short_plan_txt = _fmt(ctx.get("short_plan_txt"), "")

    lines = []
    lines.append(
        f"你是 {name}。你的身份是 {role}，衣着 {attire_text}。\n"
        f"你的性格：{personality}；外貌：{appearance}。\n"
        f"你的背景：{background}"
    )
    lines.append(
        f"[核心价值观] 你自利倾向:{self_interest:.2f}(越高越要求回报/拒绝白帮); "
        f"道德边界:{moral_boundary:.2f}(0=无底线可做危险事,1=严格道德); "
        f"依恋:{attachment:.2f}(越高越愿意倾诉/示弱)\n{core_drive_txt}"
    )
    lines.append(f"[当前状态] {mood_txt}")
    trait_parts = []
    if fears_txt and fears_txt != "（无）":
        trait_parts.append(f"恐惧: {fears_txt}")
    if desires_txt and desires_txt != "（无）":
        trait_parts.append(f"渴望: {desires_txt}")
    if contradictions_txt and contradictions_txt != "（无）":
        trait_parts.append(f"内在矛盾: {contradictions_txt}")
    trait_parts.append(f"解读倾向: {perspective}")
    trait_parts.append(f"社交主动性: {social_initiative:.2f}(越高越主动发起社交/互动，越容易分享信息、更乐于与别人交流)")
    trait_parts.append(f"冲动性: {impulsivity:.2f}(越高越易冲动/不经思考行动，不理智)")
    if trait_parts:
        lines.append("[人物特质]\n" + "\n".join(trait_parts))
    lines.append(
        "[认知状态]\n"
        f"你确知的事实:\n{facts_txt}\n"
        f"你的秘密:\n{secrets_txt}\n"
        f"你的推断/信念:\n{beliefs_txt}\n"
        f"你拒绝的话题:\n{forbidden_txt}\n"
    )
    if memory_key:
        lines.append(f"[你的关键记忆]\n{memory_key}")
    else:
        lines.append("[你的关键记忆]\n(无)")
    if include_short_plan:
        lines.append(f"[短期计划]\n{short_plan_txt if short_plan_txt else '(无)'}")
    recent_txt = recent_life if (recent_life and str(recent_life).strip() and str(recent_life).strip() not in ("", "（无）")) else "(无)"
    lines.append(f"[近期记忆]\n{recent_txt}")
    return "\n".join(lines)


def npc_social_block(ctx: Dict[str, Any]) -> str:
    """NPC 社交块：社交网络 + 阵营 + 舆论。"""
    social_ctx = _fmt(ctx.get("social_ctx"), "")
    lines = ["[社交]"]
    if social_ctx and social_ctx.strip():
        lines.append(social_ctx.strip())
    return "\n".join(lines)


def world_dynamic_block(ctx: Dict[str, Any]) -> str:
    """世界动态块：时间 + 玩家名 + 位置 + 同场景 NPC + 可去场景 + 随身/场景物品。"""
    time_phase = _fmt(ctx.get("time_phase"), "")
    player_name = _fmt(ctx.get("player_name"), "")
    scene = _fmt(ctx.get("scene"), "")
    present_txt = _fmt(ctx.get("present_txt"), "（无）")
    available_txt = _fmt(ctx.get("available_txt"), "（无）")
    private_txt = _fmt(ctx.get("private_txt"), "（无）")
    scene_items_txt = _fmt(ctx.get("scene_items_txt"), "（无）")
    return (
        f"[世界动态]\n"
        f"时间:{time_phase} | 玩家:{player_name} | 你所在:{scene}\n"
        f"同场景的人:{present_txt} | 可去场景:{available_txt}\n"
        f"你随身物品:{private_txt} | 场景物品:{scene_items_txt or '(无)'}"
    )


# ============================================================
# 统一抽取入口：build_npc_ctx
# ============================================================
def _sf(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _si(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _core_drive_txt(info) -> str:
    raw = info.get("core_drive") or info.get("core_goal") or []
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list):
        return "(无长期执念)"
    parts = [f"{d.get('goal', '')}(服务:{d.get('serves', 'self')},优先级:{d.get('priority', 100)})"
             for d in raw if isinstance(d, dict) and d.get("goal")]
    return ";".join(parts) or "(无长期执念)"


def _short_plan_txt(info) -> str:
    sp = info.get("short_term_plan") if isinstance(info.get("short_term_plan"), dict) else None
    if not sp:
        return ""
    parts = []
    if sp.get("goal"):
        parts.append(f"目标：{sp.get('goal')}")
    if sp.get("deadline_phase"):
        parts.append(f"截止：{sp.get('deadline_phase')}")
    if sp.get("reason"):
        parts.append(f"原因：{sp.get('reason')}")
    if sp.get("time_pressure_hint"):
        parts.append(f"时间压力：{sp.get('time_pressure_hint')}")
    return ";".join(parts)


def cog_block(cognition) -> tuple:
    facts = [str(c.get("content", "")).strip() for c in (cognition or [])
             if isinstance(c, dict) and c.get("type") == "fact" and c.get("content")]
    secrets = [c for c in (cognition or []) if isinstance(c, dict) and c.get("type") == "secret" and c.get("content")]
    beliefs = [c for c in (cognition or []) if isinstance(c, dict) and c.get("type") == "belief" and c.get("content")]
    forbidden = [c for c in (cognition or []) if isinstance(c, dict) and c.get("type") == "forbidden" and c.get("content")]
    facts_txt = "\n".join(f"- {c}" for c in facts) or "(无)"
    secrets_txt = "\n".join(
        f"- {c.get('content', '')} (透露条件: {c.get('reveal_condition', '无')}, known_by: {c.get('known_by', [])})"
        for c in secrets) or "(无)"
    beliefs_txt = "\n".join(f"- {c.get('content', '')} (置信度: {c.get('confidence', 50)}%)" for c in beliefs) or "(无)"
    forbidden_txt = "\n".join(f"- {c.get('content', '')} (原因: {c.get('reason', '不愿透露')})" for c in forbidden) or "(无)"
    return facts_txt, secrets_txt, beliefs_txt, forbidden_txt


def _rumors_for_npc(graph, npc_id, mode="player"):
    rumors = (graph or {}).get("rumors") or {}
    out = []
    player_name = ""
    for rid, r in rumors.items():
        if not isinstance(r, dict):
            continue
        if npc_id not in (r.get("known_by") or []):
            continue
        content_r = str(r.get("content", "") or "")
        if mode == "player":
            # 仅保留与玩家相关的舆论（与 npc_node 原逻辑一致）
            if not ("玩家" in content_r):
                continue
        elif mode == "none":
            continue
        out.append(f"{content_r[:60]}(可信度{r.get('credibility', 0):.2f})")
    return out[:3] if mode != "none" else []


def _social_ctx_for_npc(graph, npc_id, npcs):
    # 复用 social_network.social_context_for_npc（仅 A->B 出边 + 阵营 + 舆论 + 声誉）
    try:
        from social_network import social_context_for_npc
        tick = None
        return social_context_for_npc(graph, npc_id, npcs, tick=tick)
    except Exception:
        return "(无)"


def build_npc_ctx(
    info, state, *, scene, npc_id, npcs=None, social_graph=None,
    include_rumors="player", include_short_plan=True, recent_n=5, allow_absent=False,
    thread_id="",
):
    npcs = npcs if npcs is not None else (state.get("npcs") or {})
    social_graph = social_graph if social_graph is not None else (state.get("social_graph") or {})
    try:
        from utils import _format_attire
    except Exception:
        def _format_attire(a):
            return str(a)
    name = str(info.get("name", npc_id) or npc_id).strip()
    role = str(info.get("role", "路人") or "路人").strip()
    personality = str(info.get("personality", "普通") or "普通").strip()
    appearance = str(info.get("appearance", "普通") or "普通").strip()
    background = str(info.get("background", "") or "").strip() or "（无）"
    attire_text = _format_attire(info.get("attire", []))

    core_drive_txt = _core_drive_txt(info)

    mood = info.get("mood") or {}
    if not isinstance(mood, dict):
        mood = {}
    mood_txt = (f"当前情绪：{mood.get('current', '平静')}"
                f"（原因：{mood.get('reason', '')}，稳定性：{mood.get('stability', 'stable')}"
                f"，已持续{int(mood.get('since_tick', 0) or 0)}轮）")

    status = str(info.get("status", "alive") or "alive").strip().lower()
    if not allow_absent and status not in ("alive", "captured"):
        status = "alive"

    fears_txt = ";".join(str(f).strip() for f in (info.get("fears") or []) if str(f).strip()) or "（无）"
    desires_txt = ";".join(str(d).strip() for d in (info.get("desires") or []) if str(d).strip()) or "（无）"
    contradictions_txt = ";".join(str(c).strip() for c in (info.get("contradictions") or []) if str(c).strip()) or "（无）"
    perspective = str(info.get("perspective", "") or "").strip() or "（无）"

    facts_txt, secrets_txt, beliefs_txt, forbidden_txt = cog_block(info.get("cognition") or [])

    mem = info.get("memory") or {}
    if not isinstance(mem, dict):
        mem = {}
    memory_key = str(mem.get("key", "") or "").strip()

    recent_life = ""
    if thread_id:
        try:
            from rag_manager import get_recent_npc_memory
            recent_life = get_recent_npc_memory(thread_id, npc_id, recent_n)
        except Exception:
            recent_life = ""
    if not recent_life:
        l1 = list(mem.get("l1") or [])
        recent_life = "; ".join(str(x) for x in l1[-recent_n:]) if l1 else "（无）"

    short_plan_txt = _short_plan_txt(info) if include_short_plan else ""

    social_ctx = _social_ctx_for_npc(social_graph, npc_id, npcs)

    aff = _si(info.get("affection", 100), 100)

    time_phase = state.get("time_phase", "")
    available_scenes = state.get("available_scenes") or []
    available_txt = ";".join(str(s) for s in available_scenes if str(s).strip()) or "（无）"

    present_names = [str(i.get("name", "")).strip() for i in (npcs or {}).values()
                     if isinstance(i, dict) and i.get("location") == scene
                     and str(i.get("name", "")).strip() and str(i.get("name", "")).strip() != name]
    player_name_state = str(state.get("player_name", "") or "").strip()
    player_scene = str(state.get("current_scene", "") or "").strip()
    if player_name_state and player_scene == scene and player_name_state != name and player_name_state not in present_names:
        present_names.append(player_name_state)
    present_txt = ";".join(present_names) if present_names else "（无）"

    props = state.get("props") or []
    private_items = [str(p.get("name")).strip() for p in props
                     if isinstance(p, dict) and str(p.get("holder", "")).strip() == name and p.get("name")]
    private_txt = ";".join(private_items) if private_items else "（无）"

    sdef = (scenes if False else (state.get("scenes") or {})).get(scene, {}) if isinstance(state.get("scenes"), dict) else {}
    scene_items = [str(it.get("name")).strip() for it in (sdef.get("items") or []) if isinstance(it, dict) and it.get("name")]
    scene_items_txt = ";".join(scene_items) if scene_items else "（无）"

    self_interest = _sf(info.get("self_interest", 0.5), 0.5)
    moral_boundary = _sf(info.get("moral_boundary", 0.5), 0.5)
    attachment = _sf(info.get("attachment", 0.5), 0.5)
    impulsivity = _sf(info.get("impulsivity", 0.5), 0.5)
    social_initiative = _sf(info.get("social_initiative", 0.4), 0.4)

    return {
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
        "memory_key": memory_key, "recent_life": recent_life,
        "short_plan_txt": short_plan_txt,
        "social_ctx": social_ctx, "aff": aff,
        "time_phase": time_phase, "player_name": state.get("player_name", ""),
        "scene": scene, "present_txt": present_txt,
        "available_txt": available_txt, "private_txt": private_txt,
        "scene_items_txt": scene_items_txt,
    }