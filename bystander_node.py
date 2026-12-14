"""旁观者 NPC 执行器：bystander_worker

旁观者（bystander_trigger 唤醒的、本轮尚未发言/行动且在场的 NPC）行为约定：
- 先完整看到本场景本轮发生的一切（玩家输入/动作、玩家与 NPC 对话、NPC 台词、
  NPC 间 P2P 交谈、移动/物品/换装/社交等意图、物品争抢、门锁/私密提示），
  并注入世界记忆（RAG）中本场景最近的客观事件。
- 旁观者根据看到的内容三选一：
  1) 一句极短回复（气泡台词），可附带一个标签；
  2) 只产出一个标签（意图 / 自身状态标签 / 关系边标签）；
  3) 不感兴趣：什么都不做（不发 intent、不说话、不写记忆），输出 [intent: idle]。
- 意图白名单按“看到的对象”决定：
  * 只看到玩家 -> VALID_INTENT_KINDS + VALID_NPC_STATE_TAGS；
  * 只看到 NPC -> VALID_SOCIAL_EDGE_TAGS + VALID_SOCIAL_INTENT_KINDS + VALID_INTENT_KINDS；
  * 玩家与 NPC 都看到 -> 以上全部。
- captured 状态进一步禁止物理类意图（move/put_on/take_off/give/take/steal/sabotage）。
- 只要模型回复了有字内容，就通过 write_npc_long_term_memory 存入该 NPC 长期记忆，
  并通过 write_world_memory 写入世界记忆。
"""
import re
from langchain_core.runnables import RunnableConfig
from langchain_core.messages import HumanMessage

from config import actor_llm
from state import AgentState
from memory_store import write_npc_long_term_memory
from world_memory_store import write_world_memory, query_world_memory
from npc_node_tag_parser import parse_npc_tags
from social_network import create_update
from constants import (
    VALID_INTENT_KINDS,
    VALID_NPC_STATE_TAGS,
    VALID_SOCIAL_EDGE_TAGS,
    VALID_SOCIAL_INTENT_KINDS,
)
from prompt_context import build_npc_ctx, npc_persona_block, npc_social_block, world_dynamic_block


# captured（被俘虏/受控）状态下被禁止的物理类意图
CAPTURED_BLOCKED_KINDS = {"move", "put_on", "take_off", "give", "take", "steal", "sabotage"}

# 旁观者明确表示“不感兴趣 / 什么都不做”的台词信号
_DISINTEREST_MARKERS = ("发呆", "无反应", "不感兴趣", "没兴趣", "旁观", "不作声", "沉默")


def _build_dynamic_context(state: AgentState, scene: str, npcs: dict, npc_id: str) -> str:
    """动态注入：门锁/多人进入/抢夺/在场/私密 上下文段落。"""
    lines = []
    # 门锁场景
    scenes = state.get("scenes") or {}
    sdef = scenes.get(scene) if isinstance(scenes, dict) else None
    if isinstance(sdef, dict) and sdef.get("locked"):
        opened = state.get("opened_scenes") or []
        if scene in opened:
            lines.append(f"[门锁] 场景「{scene}」门已打开。")
        else:
            mode = str(sdef.get("lock_mode", "") or "").strip()
            key_name = str(sdef.get("key_name", "") or "").strip()
            bio_holder = str(sdef.get("bio_holder", "") or "").strip()
            lines.append(f"[门锁] 场景「{scene}」已上锁（模式:{mode or '无'}, 钥匙:{key_name or '无'}, 生物识别:{bio_holder or '无'}）。")
    # 多人进入同一门锁场景
    move_intents = []
    for e in (state.get("npc_intents") or []):
        if not isinstance(e, dict):
            continue
        intent = e.get("intent")
        if not isinstance(intent, dict):
            continue
        if str(intent.get("kind", "")).strip().lower() != "move":
            continue
        target = str(intent.get("target", "") or intent.get("scene", "")).strip()
        if target == scene:
            move_intents.append(e.get("npc_id"))
    if len(move_intents) >= 2:
        lines.append(f"[多人进入] {len(move_intents)} 个 NPC 同时试图进入「{scene}」：{move_intents}。")
    # 抢夺
    contested = state.get("contested_items") or []
    scene_contested = [c for c in contested if isinstance(c, dict) and c.get("scene") == scene]
    if scene_contested:
        items = [str(c.get("item", "")).strip() for c in scene_contested if c.get("item")]
        lines.append(f"[抢夺] 场景「{scene}」有物品争抢：{items}。")
    # 私密动作发起者
    private_actors = state.get("private_action_actors") or []
    if private_actors:
        lines.append(f"[私密] 本轮有 NPC 产出了关系修改（edge_delta），其动作不可见：{private_actors}。")
    return "\n".join(lines)


def _is_idle(info: dict) -> bool:
    ci = info.get("current_intent")
    if not isinstance(ci, dict):
        return True
    kind = str(ci.get("kind", "")).strip().lower()
    return kind in ("idle", "")


def _speaker_name(npcs: dict, speaker: str) -> str:
    """把 history 里的 speaker（npc_id / user / system）解析成可读名字。"""
    if speaker == "user":
        return "玩家"
    if speaker == "system":
        return "系统"
    info = npcs.get(speaker)
    if isinstance(info, dict):
        return str(info.get("name", speaker) or speaker).strip()
    return str(speaker)


def build_scene_observation(state: AgentState, scene: str, npc_id: str) -> str:
    """构建旁观者本轮在所在场景看到的完整画面。

    覆盖该场景本轮发生的一切：玩家输入/动作、玩家与 NPC 对话、NPC 台词、
    NPC 间 P2P 交谈、NPC 已结算意图（移动/物品/换装/社交等）、物品争抢、
    门锁/多人进入/私密动作提示，以及世界记忆（RAG）中本场景最近的客观事件。
    """
    npcs = state.get("npcs") or {}
    player_name = str(state.get("player_name", "") or "玩家").strip() or "玩家"
    lines = [f"【你亲眼看到的场景「{scene}」本轮画面】"]

    # 1. 玩家在本场景的输入、物理动作与意图
    if str(state.get("user_msg", "") or "").strip():
        lines.append(f"· 玩家「{player_name}」说/输入：{str(state['user_msg']).strip()}")
    last_action = state.get("last_player_action")
    if isinstance(last_action, dict) and (
        last_action.get("scene") == scene
        or (last_action.get("action") == "move" and last_action.get("target") == scene)
    ):
        action = str(last_action.get("action", "") or "").strip()
        target = str(last_action.get("target", "") or "").strip()
        detail = str(last_action.get("detail", "") or "").strip()
        lines.append(f"· 玩家动作：{action} {target} {detail}".rstrip())
    # 玩家意图不注入旁观画面（避免字段/代码进入记忆）

    # 2. 本轮该场景的对话/旁白历史（bystander_trigger 已按场景过滤）
    scene_history = state.get("history") or []
    if scene_history:
        lines.append("· 场景对话/旁白：")
        for entry in scene_history:
            if not isinstance(entry, dict):
                continue
            speaker = str(entry.get("speaker", "") or "")
            content = str(entry.get("content", "") or "").strip()
            if not content or speaker == npc_id:
                continue
            lines.append(f"    - {_speaker_name(npcs, speaker)}：{content}")

    # 3. NPC 间 P2P 交谈全文
    p2p_tr = str(state.get("p2p_transcript") or "").strip()
    if p2p_tr:
        lines.append("· NPC 之间的交谈：")
        lines.append("    " + p2p_tr.replace("\n", "\n    "))

    # 4. 本场景已结算的 NPC 意图（移动/拿取/给予/偷窃/破坏/换装/社交/计划等）
    scene_intents = []
    for e in (state.get("npc_intents") or []):
        if not isinstance(e, dict) or not isinstance(e.get("intent"), dict):
            continue
        intent = e["intent"]
        if not (e.get("scene") == scene or (
            str(intent.get("kind", "")).strip().lower() == "move"
            and str(intent.get("target", "") or intent.get("scene", "")).strip() == scene
        )):
            continue
        actor_nid = e.get("npc_id", "")
        if actor_nid == npc_id:
            continue
        actor_name = _speaker_name(npcs, actor_nid)
        kind = str(intent.get("kind", "")).strip()
        target = str(intent.get("target", "") or "").strip()
        detail = str(intent.get("detail", "") or "").strip()
        scene_intents.append(
            f"    - {actor_name} 执行 {kind}"
            + (f" -> {target}" if target else "")
            + (f"（{detail}）" if detail else "")
        )
    if scene_intents:
        lines.append("· 其他 NPC 的行动：")
        lines.extend(scene_intents)

    # 5. 物品争抢
    for c in (state.get("contested_items") or []):
        if isinstance(c, dict) and c.get("scene") == scene:
            lines.append(f"· 发生物品争抢：{c}")

    # 6. 门锁 / 多人进入 / 私密动作等动态上下文
    dyn = _build_dynamic_context(state, scene, npcs, npc_id)
    if dyn:
        lines.append(dyn)

    if len(lines) == 1:
        lines.append("· （本场景本轮没有可观察到的明确事件）")
    return "\n".join(lines)


def detect_observed_actors(state: AgentState, scene: str, npc_id: str) -> set:
    """识别旁观者本轮看到的行为主体类型，返回 {'player'} / {'npc'} / {'player','npc'}。

    判定依据是该场景本轮真实可见的事件来源：
    - 玩家输入/玩家动作/玩家意图/玩家对话 -> player
    - 其他 NPC 的台词、P2P 交谈、NPC 行动/争抢 -> npc
    """
    actors = set()
    npcs = state.get("npcs") or {}

    if str(state.get("user_msg", "") or "").strip():
        actors.add("player")
    last_action = state.get("last_player_action")
    if isinstance(last_action, dict) and (
        last_action.get("scene") == scene
        or (last_action.get("action") == "move" and last_action.get("target") == scene)
    ):
        actors.add("player")
    if state.get("player_intent"):
        actors.add("player")
    for entry in (state.get("history") or []):
        if not isinstance(entry, dict) or not str(entry.get("content", "") or "").strip():
            continue
        speaker = str(entry.get("speaker", "") or "")
        if speaker == "user":
            actors.add("player")
        elif speaker and speaker != "system" and speaker != npc_id and speaker in npcs:
            actors.add("npc")

    if str(state.get("p2p_transcript", "") or "").strip():
        actors.add("npc")

    for e in (state.get("npc_intents") or []):
        if not isinstance(e, dict) or not isinstance(e.get("intent"), dict):
            continue
        other_id = e.get("npc_id", "")
        if other_id and other_id != npc_id:
            actors.add("npc")
    for c in (state.get("contested_items") or []):
        if isinstance(c, dict) and c.get("scene") == scene and c.get("npc_id"):
            actors.add("npc")

    if not actors:
        # 触发节点保证只在有事件时唤醒；兜底按 npc 处理，给出最宽的社交池
        actors.add("npc")
    return actors


def build_intent_pool(observed: set, status: str, flags: dict = None) -> dict:
    """按看到的对象构建意图白名单池。

    - 只看到玩家：VALID_INTENT_KINDS + VALID_NPC_STATE_TAGS
    - 只看到 NPC：VALID_SOCIAL_EDGE_TAGS + VALID_SOCIAL_INTENT_KINDS + VALID_INTENT_KINDS
    - 玩家和 NPC 都看到：以上全部
    captured 状态进一步剔除物理类意图（move/put_on/take_off/give/take/steal/sabotage）。
    """
    flags = flags or {}
    pool = {}
    if "player" in observed:
        pool.update(VALID_INTENT_KINDS)
        pool.update(VALID_NPC_STATE_TAGS)
    if "npc" in observed:
        pool.update(VALID_SOCIAL_EDGE_TAGS)
        pool.update(VALID_SOCIAL_INTENT_KINDS)
        pool.update(VALID_INTENT_KINDS)
    if not pool:
        pool.update(VALID_INTENT_KINDS)

    if flags.get("locked_scene") and not flags.get("opened_scene") and "move" in pool:
        pool["move"] = pool["move"] + "（注意：目标场景已上锁，需凭证）"
    if flags.get("contested") and "take" in pool:
        pool["take"] = pool["take"] + "（注意：物品可能被争抢）"

    if str(status or "").strip().lower() == "captured":
        pool = {k: v for k, v in pool.items() if k not in CAPTURED_BLOCKED_KINDS}
    return pool


def _build_intent_pool_text(observed: set, status: str, flags: dict = None) -> str:
    pool = build_intent_pool(observed, status, flags)
    return "\n".join(f"- {k}: {v}" for k, v in sorted(pool.items()))


def _parse_edge_tag(content: str, npcs: dict, npc_id: str) -> list:
    results = []
    for attr in VALID_SOCIAL_EDGE_TAGS:
        pattern = rf'\[{re.escape(attr)}\s*:\s*([^\]|]+?)\s*\|\s*([+-]?\d+\.?\d*)\]'
        for m in re.finditer(pattern, content, re.I):
            target_name = m.group(1).strip()
            delta_str = m.group(2).strip()
            target_id = None
            if target_name in npcs:
                target_id = target_name
            else:
                for nid, info in npcs.items():
                    if isinstance(info, dict) and str(info.get("name", "")).strip() == target_name:
                        target_id = nid
                        break
            if not target_id or target_id == npc_id:
                continue
            try:
                delta = float(delta_str)
            except ValueError:
                continue
            results.append({
                "a": npc_id,
                "b": target_id,
                "attr": attr,
                "delta": delta,
            })
    return results


async def bystander_worker(state: AgentState, config: RunnableConfig) -> dict:
    thread_id = ""
    if isinstance(config, dict):
        thread_id = config.get("configurable", {}).get("thread_id", "") if config.get("configurable") else ""
    else:
        thread_id = getattr(getattr(config, "configurable", {}), "thread_id", "") if hasattr(config, "configurable") else ""

    npc_id = state.get("npc_id", "")
    npcs = state.get("npcs") or {}
    info = npcs.get(npc_id) or {}
    scene = str(info.get("location") or state.get("current_scene") or "未知").strip() or "未知"

    # 已有非 idle 意图（含延迟 chat）的 NPC 不再作为旁观者重复产出
    if not _is_idle(info):
        return {}
    # 私密动作（edge_delta）发起者不旁观
    if npc_id in (state.get("private_action_actors") or []):
        return {}
    # dead / absent 不旁观（触发节点只放 alive/captured，这里再兜底一次）
    raw_status = str(info.get("status", "alive") or "alive").strip().lower()
    if raw_status in ("dead", "absent"):
        return {}

    ctx = build_npc_ctx(
        info, state, scene=scene, npc_id=npc_id, npcs=npcs,
        social_graph=state.get("social_graph"),
        include_rumors="none", include_short_plan=True, recent_n=5, allow_absent=False,
        thread_id=thread_id,
    )
    name = ctx["name"]
    status = ctx["status"]

    # 1) 先看清楚本场景本轮发生的一切（对话/动作/移动/争抢/P2P/意图）
    observation = build_scene_observation(state, scene, npc_id)

    # 2) 世界记忆（RAG）提取：检索本场景最近的客观事件，作为“场景画面”的补充注入
    # 旁观节点不再注入世界记忆 RAG 文本；只基于本场景本轮画面 observation

    # 3) 按看到的对象决定可用意图池：player / npc / 两者都有
    observed = detect_observed_actors(state, scene, npc_id)
    scenes = state.get("scenes") or {}
    sdef = scenes.get(scene) if isinstance(scenes, dict) else None
    flags = {
        "locked_scene": bool(isinstance(sdef, dict) and sdef.get("locked")),
        "opened_scene": scene in (state.get("opened_scenes") or []),
        "contested": any(isinstance(c, dict) and c.get("scene") == scene for c in (state.get("contested_items") or [])),
    }
    allowed_kinds = set(build_intent_pool(observed, status, flags).keys())
    intent_pool_text = _build_intent_pool_text(observed, status, flags)

    actor_hint_lines = []
    if observed == {"player"}:
        actor_hint_lines.append("[观察对象] 你只看到玩家：可用通用意图 + NPC 自身状态标签。")
    elif observed == {"npc"}:
        actor_hint_lines.append("[观察对象] 你只看到其他 NPC：可用社交边标签 + 社交意图 + 通用意图。")
    else:
        actor_hint_lines.append("[观察对象] 你同时看到玩家和其他 NPC：全部标签/意图均可用。")

    captured_hint = ""
    if status == "captured":
        captured_hint = (
            "\n[状态提示] 你处于 captured（被俘虏/受控）：可以开口说话，"
            "但禁止 move/put_on/take_off/give/take/steal/sabotage 等物理类意图，"
            "只能输出社交类意图、关系边标签或自身状态标签。"
        )

    persona_block = npc_persona_block(ctx, include_short_plan=bool(ctx.get("short_plan_txt")))
    social_block = npc_social_block(ctx)
    world_block = world_dynamic_block(ctx)

    prompt = f"""{persona_block}

{social_block}
{world_block}

旁观者模式。
{observation}
{chr(10).join(actor_hint_lines)}

[任务] 你是这场戏的旁观者。基于上面亲眼看到的场景画面，选择其一：
A. 感兴趣：插一句极短的话（≤30字，可带一个动作/神态），并可选在末尾追加一个标签（意图/状态/关系边）；
B. 不感兴趣：什么都不做，只输出 [intent: idle]，不说话、不产出任何标签。
[规则]
1. 台词只能描述你看到的他人行为带来的反应，动作主体锁定为你自己，绝不能把玩家/其他 NPC 的行为说成你的主动行为。
2. 不感兴趣时必须只输出 [intent: idle]，不要编造台词。
3. [intent:] 整轮最多一个，且 kind 必须来自下方[可用意图池]，严禁自造类型。
4. 针对玩家可追加 NPC 状态标签（如 [mood: 焦虑|看到争执]、[affection: +5]）；针对其他 NPC 可追加关系边标签（如 [trust: 张三 | +0.1]）。
[可用意图池]
{intent_pool_text}
{captured_hint}
[输出格式] `(动作/神态) 台词` + 可选换行标签；或仅 `[intent: idle]` 表示不感兴趣。"""
    try:
        resp = await actor_llm.ainvoke([HumanMessage(content=prompt)])
        content = (resp.content or "").strip()
    except Exception:
        return {}

    # 不感兴趣：什么都不做（不发 intent、不说话、不写记忆）
    if not content:
        return {}
    disinterest = (
        any(marker in content for marker in _DISINTEREST_MARKERS)
        # 只有 idle 标签、没有任何实际台词
        or content.replace("[intent: idle]", "").replace("[intent：idle]", "").strip() == ""
    )
    if disinterest:
        return {}

    # 只要有实际台词/标签，就写入该 NPC 的长期记忆与世界记忆
    observed_label = "+".join(sorted(observed))
    memory_content = f"我在「{scene}」旁观到：\n{observation}\n我回应：{content}"
    try:
        write_npc_long_term_memory(
            thread_id, npc_id, "observation",
            memory_content,
            {"scene": scene, "observed": observed_label,
             "tick": int(state.get("world_tick") or 0)}
        )
    except Exception:
        pass
    try:
        write_world_memory(
            thread_id, npc_id, "observation",
            f"{name}在「{scene}」旁观后回应：{content}",
            {"scene": scene, "observed": observed_label,
             "tick": int(state.get("world_tick") or 0)}
        )
    except Exception:
        pass

    # 台词里可能含标签，history 只保留去掉标签后的纯台词
    parsed = parse_npc_tags(content)
    clean_content = parsed.get("content") or content
    if clean_content == "（没有说话。）":
        clean_content = content
    out = {
        "history": [{"speaker": npc_id, "content": clean_content}],
        "ui_events": [{"type": "npc_bubble", "npc_id": npc_id, "npc_name": name, "text": clean_content}],
    }

    npc_patch = {}
    social_updates = []
    intent = parsed.get("intent")
    state_tags = parsed.get("state_tags") or {}

    # ---- 意图：必须落在“按观察对象生成的白名单”内；captured 再做一次硬过滤 ----
    if intent and isinstance(intent, dict):
        kind = str(intent.get("kind", "")).strip().lower()
        if kind not in allowed_kinds:
            kind = "idle"
        if status == "captured" and kind in CAPTURED_BLOCKED_KINDS:
            kind = "idle"
        npc_patch["current_intent"] = {
            "kind": kind,
            "target": str(intent.get("target", "") or "").strip(),
            "detail": str(intent.get("detail", "") or "").strip(),
        }
        out["round_intent_ids"] = [npc_id]

    # ---- 针对玩家：NPC 自身状态标签（仅当观察对象包含玩家时才允许）----
    if "player" in observed and state_tags:
        for key, val in state_tags.items():
            if val is None:
                continue
            if isinstance(val, list) and not val:
                continue
            if isinstance(val, str) and not val.strip():
                continue
            if key == "mood" and isinstance(val, str):
                _mp = val.split("|", 1)
                _nm = _mp[0].strip()
                _mr = _mp[1].strip() if len(_mp) > 1 else "旁观影响"
                _cur_mood = info.get("mood") if isinstance(info.get("mood"), dict) else {}
                if _nm and _nm == _cur_mood.get("current"):
                    val = {"current": _nm, "reason": _mr, "since_tick": _cur_mood.get("since_tick", 1), "stability": _cur_mood.get("stability", "stable")}
                else:
                    val = {"current": _nm or _cur_mood.get("current", "平静"), "reason": _mr, "since_tick": 1, "stability": _cur_mood.get("stability", "stable")}
            npc_patch[key] = val

    # ---- 针对其他 NPC：关系边标签 -> social_updates（edge_delta）----
    if "npc" in observed:
        edge_tags = _parse_edge_tag(content, npcs, npc_id)
        if edge_tags:
            npc_patch["_produced_edge_delta"] = True
        for et in edge_tags:
            social_updates.append(create_update(
                "edge_delta",
                a=et["a"],
                b=et["b"],
                attr=et["attr"],
                delta=et["delta"],
            ))

    if npc_patch:
        out["npcs"] = {npc_id: npc_patch}
    if social_updates:
        out["social_updates"] = social_updates

    return out
