"""Fallback node: fallback_node

Position: after bystander_trigger, before time_node.
Duty: give NPCs that produced no intent this round a fallback intent.
npc_intents is cleared (None) on exit.
"""
import re

from langchain_core.messages import HumanMessage

from config import actor_llm
from state import AgentState
from constants import VALID_INTENT_KINDS, VALID_SOCIAL_INTENT_KINDS
from prompt_context import npc_persona_block, npc_social_block, world_dynamic_block, build_npc_ctx


def _build_pool(status: str) -> set:
    removed = {"protect", "betray", "comfort", "warn", "accuse"}
    if status in {"dead"}:
        return {"idle"} - removed
    if status == "absent":
        return {"idle", "short_plan"} - removed
    if status == "captured":
        physical = {"move", "put_on", "take_off", "take", "steal", "sabotage"}
        return (set(VALID_INTENT_KINDS) | set(VALID_SOCIAL_INTENT_KINDS)) - physical - removed
    # alive: 不允许使用 short_plan
    return (set(VALID_INTENT_KINDS) | set(VALID_SOCIAL_INTENT_KINDS)) - {"short_plan"} - removed


def _parse_intent(text: str, pool: set) -> dict | None:
    m = re.search(r"\[intent\s*[:：]\s*([^\]]+)\]", text, re.I)
    if not m:
        return None
    body = m.group(1).strip()
    parts = [p.strip() for p in body.split("|")]
    kind = parts[0].strip().lower() if parts else ""
    if kind not in pool:
        return None
    target = ""
    detail = ""
    for p in parts[1:]:
        if "=" in p:
            k, v = p.split("=", 1)
            kl = k.strip().lower()
            if kl in ("target", "\u76ee\u6807"):
                target = v.strip()
            elif kl in ("detail", "\u63cf\u8ff0", "desc"):
                detail = v.strip()
        elif not target and ":" not in p:
            target = p.strip()
    return {"kind": kind, "target": target, "detail": detail}


def _parse_status_tag(text: str) -> str | None:
    m = re.search(r"\[status\s*[:：]\s*([^\]]+)\]", text, re.I)
    if not m:
        return None
    v = m.group(1).strip().lower()
    if v in {"alive", "captured"}:
        return v
    return None


def _build_prompt(info: dict, nid: str, scene: str, pool: set, state: dict, thread_id: str = "") -> str:
    npcs = state.get("npcs") or {}
    ctx = build_npc_ctx(
        info, state, scene=scene, npc_id=nid, npcs=npcs,
        social_graph=state.get("social_graph"),
        include_rumors="none", include_short_plan=True, recent_n=5, allow_absent=True,
        thread_id=thread_id,
    )
    name = ctx["name"]
    status = ctx["status"]

    absent_block = ""
    if status == "absent":
        absent_block = (
            "\n[absent 原因推断]\n"
            "你当前处于 absent（缺席/不在场）状态。请基于你的背景、认知、记忆，判断你为什么 absent"
            "（被囚禁/受伤躲藏/逃亡/失踪/被控制…），然后产出 short_plan 意图描述如何恢复，"
            "并输出 [status: alive] 或 [status: captured]（被俘/囚禁→captured，逃亡/躲藏/受伤→alive）。\n"
        )
    captured_block = ""
    if status == "captured":
        captured_block = "\n[状态提示] 你处于 captured，只能输出社交/状态类意图（idle/give/chat/short_plan/spread_rumor），不可物理移动/换装/物品。\n"

    pool_txt = "\n".join(f"- {k}: {(VALID_INTENT_KINDS if k in VALID_INTENT_KINDS else VALID_SOCIAL_INTENT_KINDS).get(k, '')}" for k in sorted(pool))

    # 用 prompt_context 块渲染 persona/social/world
    persona_block = npc_persona_block(ctx, include_short_plan=True)
    social_block = npc_social_block(ctx)
    world_block = world_dynamic_block(ctx)

    return (
        f"{persona_block}\n"
        f"{social_block}\n"
        f"{world_block}\n"
        f"{absent_block}{captured_block}\n"
        f"本轮你尚未产出意图。请基于你的身份/状态/计划/场景，从下方意图池中选择一个个人意图，\n"
        f"只输出尾部 [intent: kind | target=... | detail=...] 标签，不要说话。\n"
        f"无法决定时输出 [intent: idle]。\n"
        f"[意图池]\n{pool_txt}\n"
        f"[输出格式] 只输出尾部 [intent:] 标签,不要台词。\n"
        f"不知道时必须输出 [intent: idle].\n"
    )


async def fallback_node(state: AgentState, config=None) -> dict:
    npcs = state.get("npcs") or {}

    thread_id = ""
    if isinstance(config, dict):
        thread_id = (config.get("configurable") or {}).get("thread_id", "")
    else:
        try:
            thread_id = getattr(getattr(config, "configurable", None), "thread_id", "") or ""
        except Exception:
            thread_id = ""

    produced_ids = set(state.get("round_intent_ids") or [])
    produced_ids |= {e.get("npc_id") for e in (state.get("npc_intents") or []) if isinstance(e, dict)}

    # chat 意图保留到下一轮，跳过 fallback
    for nid, info in npcs.items():
        if not isinstance(info, dict):
            continue
        ci = info.get("current_intent")
        if isinstance(ci, dict) and str(ci.get("kind", "")).strip().lower() == "chat":
            produced_ids.add(nid)

    # 旁观/其他节点已产出意图的 NPC（current_intent 非空）跳过 fallback
    for nid, info in npcs.items():
        if not isinstance(info, dict):
            continue
        ci = info.get("current_intent")
        if isinstance(ci, dict) and str(ci.get("kind", "")).strip():
            produced_ids.add(nid)

    produced_ids |= set(state.get("private_action_actors") or [])

    patch = {}
    sys_msgs = []

    for nid, info in npcs.items():
        if not isinstance(info, dict):
            continue
        if nid in produced_ids:
            continue
        status = str(info.get("status", "alive") or "alive").strip().lower()
        scene = str(info.get("location") or "未知").strip() or "未知"

        pool = _build_pool(status)
        text = ""
        if status not in {"alive", "captured"}:
            intent = {"kind": "idle", "target": "", "detail": ""}
            new_status = None
        else:
            prompt = _build_prompt(info, nid, scene, pool, state, thread_id)
            try:
                resp = await actor_llm.ainvoke([HumanMessage(content=prompt)])
                text = (resp.content or "").strip() if hasattr(resp, "content") else str(resp).strip()
            except Exception:
                pass
            intent = _parse_intent(text, pool)
            new_status = _parse_status_tag(text) if status == "absent" else None

            patch[nid] = {"current_intent": intent}
            if new_status:
                patch[nid]["status"] = new_status
        produced_ids.add(nid)
        if intent["kind"] != "idle":
            sys_msgs.append(f"\u3010\u7cfb\u7edf\u3011{info.get('name', nid)}\u6697\u4e2d\u5b9a\u4e86\u4e2a\u4e3b\u610f。")

    out = {}
    if patch:
        out["npcs"] = patch
    if sys_msgs:
        out["history"] = [{"speaker": "system", "content": m} for m in sys_msgs]
    out["npc_intents"] = None
    out["player_intent"] = {}
    out["round_intent_ids"] = list(produced_ids)
    out["intent_phase"] = "fallback"
    return out
