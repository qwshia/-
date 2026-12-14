"""NPC 血肉生成节点：npc_genesis

读 world_genesis 输出的 NPC 名单（骨架），为每个 NPC 生成血肉：
- 必填：background / appearance / attire / personality / cognition / mood / core_drive / affection / self_interest / moral_boundary / attachment
- 可选：fears / desires / perspective / contradictions / impulsivity / social_initiative / weakness

一次 LLM 调用生成全部 NPC。独立生成，不互相参照。必填字段缺则报错，不静默兜底。
可选字段缺省时按空值处理。

cognition 为认知字典，条目 type in {fact, secret, belief, forbidden}，运行时可动态增删。
fact: 全部 NPC 都可能知道的公开事实（npc_genesis 可生成，也可置空由运行时补充）。
secret: NPC 的个人秘密（npc_genesis 生成）。
belief: 基于有限信息的推断（npc_genesis 可生成，运行时可追加/修改）。
forbidden: NPC 拒绝谈论的话题（npc_genesis 生成）。
"""
import json
import sys
from typing import Dict, List

from langchain_core.messages import HumanMessage

from config import world_llm
from state import AgentState
from constants import VALID_MOODS, VALID_STABILITY, VALID_COGNITION_TYPES, VALID_SERVES, INITIAL_AFFECTION_MIN, INITIAL_AFFECTION_MAX
from utils import _parse_json
from npc_genesis_prompt_builder import build_npc_prompt
from social_network import normalize_known_by


_VALID_MOODS = VALID_MOODS
_VALID_STABILITY = VALID_STABILITY
_VALID_COGNITION_TYPES = VALID_COGNITION_TYPES
_VALID_SERVES = VALID_SERVES


async def npc_genesis(state: AgentState) -> dict:
    npcs_raw = state.get("npcs") or {}
    if not npcs_raw:
        raise RuntimeError("[npc_genesis] 收到空 NPC 名单，world_genesis 未生成 NPC")

    style_profile = state.get("style_profile") if isinstance(state.get("style_profile"), dict) else {}

    backstory = state.get("backstory", "")
    ending_goal = state.get("ending_goal", "")
    global_truth = state.get("global_truth", "")
    truth_leads = state.get("truth_leads") or []

    # 场景详情（供血肉生成参考）
    scenes_raw = state.get("scenes") or {}
    scenes_detail = []
    if isinstance(scenes_raw, dict):
        for sname, sdef in scenes_raw.items():
            if not isinstance(sdef, dict):
                continue
            desc = str(sdef.get("desc", "") or "").strip()
            scenes_detail.append(f"{sname}: {desc}" if desc else sname)

    # 物品详情（供 secrets/weakness 引用校验）
    props_raw = state.get("props") or []
    props_detail = []
    if isinstance(scenes_raw, dict):
        for sname, sdef in scenes_raw.items():
            if not isinstance(sdef, dict):
                continue
            for it in (sdef.get("items") or []):
                if isinstance(it, dict) and it.get("name"):
                    nm = str(it["name"]).strip()
                    desc = str(it.get("desc", "") or "").strip()
                    locked = "locked" if it.get("locked") else "unlocked"
                    props_detail.append(f"{nm} [场景:{sname}, {locked}]: {desc}" if desc else f"{nm} [场景:{sname}, {locked}]")
    if isinstance(props_raw, list):
        for p in props_raw:
            if not isinstance(p, dict) or not p.get("name"):
                continue
            nm = str(p["name"]).strip()
            holder = str(p.get("holder", "") or "").strip()
            loc = str(p.get("location", "") or "").strip()
            carried = bool(p.get("carried", False))
            desc = str(p.get("desc", "") or "").strip()
            lock = "locked" if p.get("locked") else "unlocked"
            holder_txt = f"holder={holder}" if holder else "无主"
            loc_txt = f"location={loc}" if loc else "无位置"
            carry_txt = "随身" if carried else "非随身"
            props_detail.append(f"{nm} [prop, {holder_txt}, {loc_txt}, {carry_txt}, {lock}]: {desc}" if desc else f"{nm} [prop, {holder_txt}, {loc_txt}, {carry_txt}, {lock}]")

    time_start = state.get("time_start", "")

    roster = []
    for nid, info in npcs_raw.items():
        roster.append({
            "id": nid,
            "name": info.get("name", ""),
            "role": info.get("role", ""),
            "location": info.get("location", ""),
        })

    BATCH_SIZE = 7
    npcs_parsed_all: List[dict] = []
    # 分批生成血肉，避免单次输出过多 NPC 导致 token 截断
    for _start in range(0, len(roster), BATCH_SIZE):
        _chunk = roster[_start:_start + BATCH_SIZE]
        prompt = build_npc_prompt(
        backstory=backstory,
        global_truth=global_truth,
        roster=_chunk,
        style_profile=style_profile,
        scenes_detail=scenes_detail,
        props_detail=props_detail,
        time_start=time_start,
        truth_leads=truth_leads,
    )

        try:
            response = await world_llm.ainvoke([HumanMessage(content=prompt)])
            parsed = _parse_json(response.content)
        except Exception as e:
            import traceback
            print(f"[npc_genesis 生成失败] {type(e).__name__}: {str(e)[:300]}", file=sys.stderr)
            traceback.print_exc()
            raise RuntimeError(f"[npc_genesis] 血肉生成失败：{e}")

        npcs_parsed = None
        if isinstance(parsed, dict):
            if "npcs" in parsed and isinstance(parsed["npcs"], list):
                npcs_parsed = parsed["npcs"]
            elif "id" in parsed:
                npcs_parsed = [parsed]
        elif isinstance(parsed, list):
            npcs_parsed = parsed

        if not isinstance(npcs_parsed, list) or not npcs_parsed:
            print(f"[npc_genesis 解析失败] 原始输出: {str(parsed)[:500]}", file=sys.stderr)
            raise RuntimeError("[npc_genesis] 血肉生成返回为空或格式错误")

        npcs_parsed_all.extend(npcs_parsed)

    flesh_by_id: Dict[str, dict] = {}
    for item in npcs_parsed_all:
        if isinstance(item, dict) and item.get("id"):
            flesh_by_id[str(item["id"])] = item

    npc_patches: Dict[str, dict] = {}
    missing = []

    for nid, info in npcs_raw.items():
        flesh = flesh_by_id.get(nid) or {}
        if not flesh:
            missing.append(nid)

        # ---- 必填：background ----
        _background = str(flesh.get("background", "") or "").strip()
        if not _background:
            _background = "（无）"

        # ---- 必填：appearance ----
        _appearance = str(flesh.get("appearance", "") or "").strip()
        if not _appearance:
            _appearance = "普通"

        # ---- 必填：attire ----
        _attire_raw = flesh.get("attire")
        _attire = []
        if isinstance(_attire_raw, list):
            _attire = [str(x).strip() for x in _attire_raw if str(x).strip() and str(x).strip() != "无"]
        elif isinstance(_attire_raw, dict):
            _attire = [str(v).strip() for v in _attire_raw.values() if str(v).strip() and str(v).strip() != "无"]
        elif isinstance(_attire_raw, str) and _attire_raw.strip() and _attire_raw.strip() != "无":
            _attire = [_attire_raw.strip()]
        if not _attire:
            _attire = ["便服"]

        # ---- 必填：personality ----
        _personality = str(flesh.get("personality", "") or "").strip()
        if not _personality:
            _personality = "普通"

        # ---- 必填：cognition ----
        _cognition_raw = flesh.get("cognition")
        _cognition = []
        if isinstance(_cognition_raw, list):
            for entry in _cognition_raw:
                if not isinstance(entry, dict):
                    continue
                content = str(entry.get("content", "") or "").strip()
                ctype = str(entry.get("type", "") or "").strip().lower()
                if not content or ctype not in _VALID_COGNITION_TYPES:
                    continue
                cleaned = {"content": content, "type": ctype}
                if ctype == "secret":
                    rc = str(entry.get("reveal_condition", "") or "").strip()
                    if rc:
                        cleaned["reveal_condition"] = rc
                    cleaned["known_by"] = normalize_known_by(entry.get("known_by"), valid_npc_ids=list(npcs_raw.keys()), exclude=[nid])
                elif ctype == "belief":
                    try:
                        conf = int(entry.get("confidence", 50))
                    except (TypeError, ValueError):
                        conf = 50
                    cleaned["confidence"] = max(0, min(100, conf))
                elif ctype == "forbidden":
                    reason = str(entry.get("reason", "") or "").strip()
                    if reason:
                        cleaned["reason"] = reason
                _cognition.append(cleaned)

        # ---- 必填：mood ----
        _mood_raw = flesh.get("mood") if isinstance(flesh.get("mood"), dict) else {}
        _mood_current = str(_mood_raw.get("current", "") or "").strip()
        if _mood_current not in _VALID_MOODS:
            _mood_current = "平静"
        _mood_stability = str(_mood_raw.get("stability", "stable") or "stable").strip().lower()
        if _mood_stability not in _VALID_STABILITY:
            _mood_stability = "stable"
        _mood = {
            "current": _mood_current,
            "reason": str(_mood_raw.get("reason", "开局") or "开局").strip(),
            "since_tick": 0,
            "stability": _mood_stability,
        }

        # ---- 必填：status ----
        _status = str(flesh.get("status", "alive") or "alive").strip().lower()
        if _status not in ("alive", "captured"):
            _status = "alive"

        # ---- 必填：core_drive ----
        _cg_raw = flesh.get("core_drive")
        if isinstance(_cg_raw, dict):
            _cg_raw = [_cg_raw]
        if not (isinstance(_cg_raw, list) and _cg_raw and all(isinstance(x, dict) and str(x.get("goal", "")).strip() for x in _cg_raw)):
            _core_drive = [{"goal": "生存", "priority": 100, "serves": "self"}]
        else:
            _core_drive = []
            for _cg in _cg_raw:
                try:
                    _priority = int(_cg.get("priority", 100))
                except (TypeError, ValueError):
                    _priority = 100
                _serves = str(_cg.get("serves", "self") or "self").strip().lower()
                if _serves not in _VALID_SERVES:
                    _serves = "self"
                _core_drive.append({
                    "goal": str(_cg["goal"]).strip(),
                    "priority": _priority,
                    "serves": _serves,
                })

        # ---- 必填：affection ----
        try:
            _affection = int(flesh.get("affection", 100))
        except (TypeError, ValueError):
            _affection = 50
        _affection = max(INITIAL_AFFECTION_MIN, min(INITIAL_AFFECTION_MAX, _affection))

        # ---- 必填：self_interest ----
        try:
            _self_interest = float(flesh.get("self_interest", 0.5))
        except (TypeError, ValueError):
            _self_interest = 0.5
        _self_interest = max(0.0, min(1.0, _self_interest))

        # ---- 必填：moral_boundary ----
        try:
            _moral_boundary = float(flesh.get("moral_boundary", 0.5))
        except (TypeError, ValueError):
            _moral_boundary = 0.5
        _moral_boundary = max(0.0, min(1.0, _moral_boundary))

        # ---- 必填：attachment ----
        try:
            _attachment = float(flesh.get("attachment", 0.5))
        except (TypeError, ValueError):
            _attachment = 0.5
        _attachment = max(0.0, min(1.0, _attachment))

        # ---- 可选：fears ----
        _fears = []
        if isinstance(flesh.get("fears"), list):
            _fears = [str(f).strip() for f in flesh["fears"] if str(f).strip()]

        # ---- 可选：desires ----
        _desires = []
        if isinstance(flesh.get("desires"), list):
            _desires = [str(d).strip() for d in flesh["desires"] if str(d).strip()]

        # ---- 可选：perspective ----
        _perspective = str(flesh.get("perspective", "") or "").strip()

        # ---- 可选：contradictions ----
        _contradictions = []
        if isinstance(flesh.get("contradictions"), list):
            _contradictions = [str(c).strip() for c in flesh["contradictions"] if str(c).strip()]

        # ---- 可选：impulsivity ----
        try:
            _impulsivity = float(flesh.get("impulsivity", 0.5))
        except (TypeError, ValueError):
            _impulsivity = 0.5
        _impulsivity = max(0.0, min(1.0, _impulsivity))

        # ---- 可选：weakness（数组，每项 {trigger, state}）----
        _w_raw = flesh.get("weakness", [])
        if isinstance(_w_raw, dict):
            _w_raw = [_w_raw] if _w_raw else []
        _weakness = []
        if isinstance(_w_raw, list):
            for _w_item in _w_raw:
                if not isinstance(_w_item, dict):
                    continue
                if not _w_item.get("trigger"):
                    continue
                _weakness.append({
                    "trigger": str(_w_item["trigger"]).strip(),
                    "state": "closed",
                })

        # ---- 可选：social_initiative ----
        try:
            _social_initiative = float(flesh.get("social_initiative", 0.4))
        except (TypeError, ValueError):
            _social_initiative = 0.4
        _social_initiative = max(0.0, min(1.0, _social_initiative))

        # ---- 组装 patch ----
        npc_patch = {
            "name": str(info.get("name", nid) or nid).strip() or str(nid),
            "role": str(info.get("role", "路人") or "路人").strip(),
            "location": str(info.get("location", "") or "").strip(),
            "background": _background,
            "appearance": _appearance,
            "attire": _attire,
            "personality": _personality,
            "cognition": _cognition,
            "mood": _mood,
            "status": _status,
            "core_drive": _core_drive,
            "affection": _affection,
            "self_interest": _self_interest,
            "moral_boundary": _moral_boundary,
            "attachment": _attachment,
        }

        # 可选字段：有值才写入
        if _fears:
            npc_patch["fears"] = _fears
        if _desires:
            npc_patch["desires"] = _desires
        if _perspective:
            npc_patch["perspective"] = _perspective
        if _contradictions:
            npc_patch["contradictions"] = _contradictions
        npc_patch["impulsivity"] = _impulsivity
        npc_patch["social_initiative"] = _social_initiative
        if _weakness:
            npc_patch["weakness"] = _weakness
        else:
            npc_patch["weakness"] = []

        npc_patches[nid] = npc_patch

    if missing:
        print(f"[npc_genesis 警告] 以下 NPC 必填字段缺失，已用默认值补齐：{missing}", file=sys.stderr)

    return {"npcs": npc_patches}
