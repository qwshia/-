"""动态社交网络核心模块：初始化、更新、查询、Prompt 注入。

设计：
- 图结构独立于 npcs，避免 reducer 冲突。
- NPC 为节点，NPC 间关系为有向边（A→B 与 B→A 各存一份态度），
  共享元数据（交互次数、最近轮次、连接类型）挂在 canonical key 上。
- 秘密知情为有向边：知情者 → 秘密节点。
- 共识区域、阵营、舆论、声誉、恩怨、债务为独立信息对象，沿图传播。
- known_by 单向扩展（秘密一旦透露不可收回）。
- 关系权重单次变化 ≤ ±0.02（阻尼），最终 ∈ [0,1]。
"""
import copy
import hashlib
import uuid
from typing import Any, Dict, List, Optional

from constants import (
    FLOAT_FIELD_MIN, FLOAT_FIELD_MAX,
    VALID_CONNECTION_TYPES, VALID_FACTION_RELATION_TYPES,
    VALID_SOCIAL_UPDATE_OPS,
    VALID_EDGE_ATTRS, VALID_INTERACTION_TYPES,
)


def _clamp(x, lo=FLOAT_FIELD_MIN, hi=FLOAT_FIELD_MAX):
    try:
        return max(lo, min(hi, float(x)))
    except (TypeError, ValueError):
        return lo


def _dirkey(a: str, b: str) -> str:
    return f"{a}->{b}"


def secret_key(owner_id: str, fact: str) -> str:
    return f"{owner_id}::{hashlib.sha1(fact.encode('utf-8')).hexdigest()[:12]}"


def normalize_known_by(kb, valid_npc_ids=None, allow_player=True, exclude=None) -> list:
    """统一 known_by 的清洗：去重、去空、仅保留合法 npc_id（或 player）。

    valid_npc_ids 为合法 NPC id 集合；为空时不做 id 校验（仅去重/去空）。
    allow_player 控制是否允许 "player" 条目。
    exclude 为需排除的 id 集合（如秘密主人自身），避免 owner 出现在自己的 known_by 中。
    """
    out = []
    seen = set()
    valid = set(valid_npc_ids or [])
    excluded = set(exclude or [])
    items = kb if isinstance(kb, list) else ([kb] if kb is not None else [])
    for x in items:
        v = "" if x is None else str(x).strip()
        if not v or v in excluded or v in seen:
            continue
        if v == "player":
            if not allow_player:
                continue
            seen.add(v)
            out.append(v)
            continue
        if valid and v not in valid:
            continue
        seen.add(v)
        out.append(v)
    return out


def _now_tick(state: dict) -> int:
    return int((state or {}).get("world_tick") or 0)


# ============================================================
# 基础结构
# ============================================================
def empty_social_graph(npcs: Optional[Dict[str, dict]] = None) -> dict:
    graph = {
        "schema_version": 1,
        "npcs": {},
        "relationships": {},   # canonical key -> edge dict
        "factions": {},
        "rumors": {},
        "reputation": {"global": 0.5, "factions": {}},
    }
    for nid, info in (npcs or {}).items():
        graph["npcs"][nid] = {"name": (info or {}).get("name", nid), "faction_ids": []}
    return graph


def merge_social_graph(left: Optional[dict], right: Optional[dict]) -> dict:
    """Reducer：深合并社交图，known_by 取并集，权重取 max（单调防覆盖）。"""
    if not left:
        left = {}
    if not right:
        right = {}
    out = copy.deepcopy(left)
    # npcs 索引（含 faction_ids 并集）
    for nid, info in (right.get("npcs") or {}).items():
        out.setdefault("npcs", {}).setdefault(nid, {})
        out["npcs"][nid].update(info or {})
        # faction_ids 取并集
        cur_fids = list(out["npcs"][nid].get("faction_ids") or [])
        for fid in (info or {}).get("faction_ids") or []:
            if fid not in cur_fids:
                cur_fids.append(fid)
        out["npcs"][nid]["faction_ids"] = cur_fids
    # relationships（含 via 并集）
    for key, e in (right.get("relationships") or {}).items():
        cur = out.setdefault("relationships", {}).get(key)
        if cur is None:
            out["relationships"][key] = copy.deepcopy(e)
            continue
        merged = copy.deepcopy(cur)
        for attr in VALID_EDGE_ATTRS:
            if attr in (e or {}):
                merged[attr] = max(float(merged.get(attr, 0.0)), float(e.get(attr, 0.0)))
        for k in ("interactions", "last_tick"):
            if k in (e or {}):
                merged[k] = max(int(merged.get(k, 0)), int(e.get(k, 0)))
        ct = set(merged.get("connection_types") or [])
        ct |= set((e or {}).get("connection_types") or [])
        merged["connection_types"] = sorted(ct)
        if (e or {}).get("via"):
            merged["via"] = (e or {}).get("via")
        if (e or {}).get("last_interaction_type"):
            merged["last_interaction_type"] = (e or {}).get("last_interaction_type")
        hist = list(merged.get("history") or [])
        for h in (e or {}).get("history") or []:
            if h not in hist:
                hist.append(h)
        merged["history"] = hist[-10:]
        out["relationships"][key] = merged
    # factions
    for fid, f in (right.get("factions") or {}).items():
        cur = out.setdefault("factions", {}).get(fid)
        if cur is None:
            out["factions"][fid] = copy.deepcopy(f)
            continue
        merged = copy.deepcopy(cur)
        mems = list(merged.get("members") or [])
        for x in (f or {}).get("members") or []:
            if x not in mems:
                mems.append(x)
        merged["members"] = mems
        # relations union
        rels = list(merged.get("relations") or [])
        for r in (f or {}).get("relations") or []:
            if r not in rels:
                rels.append(copy.deepcopy(r))
        merged["relations"] = rels
        for k in ("goal", "name"):
            if (f or {}).get(k):
                merged[k] = (f or {}).get(k)
        out["factions"][fid] = merged
    # rumors
    for rid, r in (right.get("rumors") or {}).items():
        if rid not in (out.get("rumors") or {}):
            out.setdefault("rumors", {})[rid] = copy.deepcopy(r)
    # reputation
    if isinstance(right.get("reputation"), dict):
        cur_rep = out.setdefault("reputation", {"global": 0.5, "factions": {}})
        if "global" in right["reputation"]:
            cur_rep["global"] = right["reputation"]["global"]
        for fid, v in (right["reputation"].get("factions") or {}).items():
            cur_rep.setdefault("factions", {})[fid] = v
    return out


# ============================================================
# 边操作
# ============================================================
def _edge_default(a, b):
    return {
        "a": a, "b": b,
        "familiarity": 0.1, "trust": 0.2,
        "affinity": 0.15, "fear": 0.0,
        "resentment": 0.0, "dependency": 0.0,
        "interactions": 0, "last_tick": 0, "last_interaction_type": "",
        "connection_types": [], "via": None,
        "history": [],
    }


def get_relationship(graph: dict, a: str, b: str) -> dict:
    key = _dirkey(a, b)
    e = (graph or {}).get("relationships", {}).get(key)
    if e is None:
        return _edge_default(a, b)
    out = _edge_default(a, b)
    out.update(e)
    return out


def record_interaction(graph, a, b, tick=0, df=0.0, dt=0.0,
                      daffinity=0.0, dfear=0.0, dresentment=0.0, ddependency=0.0,
                      interaction_type="", note=None, damping=0.02,
                       connection_type=None, via=None):
    g = copy.deepcopy(graph or {})
    key = _dirkey(a, b)
    rels = g.setdefault("relationships", {})
    e = rels.get(key)
    if e is None:
        e = _edge_default(a, b)
        rels[key] = e
    # 阻尼
    def _d(v):
        return max(-damping, min(damping, v))
    e["familiarity"] = _clamp(e.get("familiarity", 0.1) + _d(df))
    e["trust"] = _clamp(e.get("trust", 0.2) + _d(dt))
    e["affinity"] = _clamp(e.get("affinity", 0.15) + _d(daffinity if daffinity else (df + dt) / 2.0))
    e["fear"] = _clamp(e.get("fear", 0.0) + _d(dfear))
    e["resentment"] = _clamp(e.get("resentment", 0.0) + _d(dresentment))
    e["dependency"] = _clamp(e.get("dependency", 0.0) + _d(ddependency))
    e["interactions"] = int(e.get("interactions", 0)) + 1
    e["last_tick"] = tick
    if interaction_type:
        e["last_interaction_type"] = interaction_type
    if connection_type and connection_type in VALID_CONNECTION_TYPES:
        ct = set(e.get("connection_types") or [])
        ct.add(connection_type)
        e["connection_types"] = sorted(ct)
    if via:
        e["via"] = via
    if note:
        hist = list(e.get("history") or [])
        hist.append(str(note)[:80])
        e["history"] = hist[-10:]
    return g


def set_relationship(graph, a, b, **fields):
    g = copy.deepcopy(graph or {})
    key = _dirkey(a, b)
    e = g.setdefault("relationships", {}).get(key)
    if e is None:
        e = _edge_default(a, b)
        g["relationships"][key] = e
    for k in VALID_EDGE_ATTRS:
        if k in fields:
            e[k] = _clamp(fields[k])
    if "connection_types" in fields:
        ct = set(e.get("connection_types") or [])
        ct |= set(fields["connection_types"] or [])
        e["connection_types"] = sorted(ct)
    if "note" in fields and fields["note"]:
        hist = list(e.get("history") or [])
        hist.append(str(fields["note"])[:80])
        e["history"] = hist[-10:]
    if "last_interaction_type" in fields:
        e["last_interaction_type"] = str(fields["last_interaction_type"])
    if "via" in fields:
        e["via"] = fields["via"]
    return g


def connect(graph, a, b, connection_type, tick=0, strength=0.5, note=None):
    if connection_type not in VALID_CONNECTION_TYPES:
        return graph
    g = record_interaction(graph, a, b, tick=tick, connection_type=connection_type, note=note)
    # 强度写入对应属性（若提供）
    if strength is not None:
        g = set_relationship(g, a, b, **{connection_type if connection_type in VALID_EDGE_ATTRS else "familiarity": _clamp(strength)})
    return g


def disconnect(graph, a, b, tick=0, note=None, dormant=True):
    g = copy.deepcopy(graph or {})
    key = _dirkey(a, b)
    e = g.get("relationships", {}).get(key)
    if e is None:
        return g
    if dormant:
        e["dormant"] = True
        e["last_tick"] = tick
        if note:
            hist = list(e.get("history") or [])
            hist.append(str(note)[:80])
            e["history"] = hist[-10:]
    else:
        g.get("relationships", {}).pop(key, None)
    return g


# ============================================================
# 秘密连接（leverage / shared）
# ============================================================
def add_secret_connection(graph, owner_id, knower_id, shared=False, tick=0, fact=""):
    """建立秘密连接：knower 知道 owner 的秘密。shared=True 表示双方互知。"""
    if owner_id == knower_id:
        return graph
    g = copy.deepcopy(graph or {})
    note = f"秘密:{str(fact)[:40]}" if fact else None
    if shared:
        g = record_interaction(g, owner_id, knower_id, tick=tick,
                              connection_type="secret_shared", note=note)
        g = record_interaction(g, knower_id, owner_id, tick=tick,
                              connection_type="secret_shared", note=note)
    else:
        g = record_interaction(g, owner_id, knower_id, tick=tick,
                              connection_type="secret_leveraged",
                              note=f"被要挟:{str(fact)[:40]}" if fact else None)
        g = record_interaction(g, knower_id, owner_id, tick=tick,
                              connection_type="secret_leverage", note=note)
    return g


def who_knows_secret(graph, owner_id):
    """返回知道 owner 秘密的 NPC 列表（基于连接类型）。"""
    result = []
    for key, e in (graph.get("relationships") or {}).items():
        if e.get("b") != owner_id:
            continue
        if "secret_leverage" in (e.get("connection_types") or []) or "secret_shared" in (e.get("connection_types") or []):
            knower = e.get("a")
            if knower and knower not in result:
                result.append(knower)
    return result


# ============================================================
# 共识区域
# ============================================================
def add_faction(graph, faction_id, name, goal="", members=None, relations=None, tick=0):
    g = copy.deepcopy(graph or {})
    rels = []
    for r in (relations or []):
        if isinstance(r, dict) and r.get("type") and r.get("faction"):
            rels.append({"type": str(r["type"]).strip(), "faction": str(r["faction"]).strip()})
    g.setdefault("factions", {})[faction_id] = {
        "id": faction_id, "name": name, "goal": goal,
        "members": list(dict.fromkeys(members or [])),
        "relations": rels,
        "formed_tick": tick, "history": [],
    }
    return g


def faction_join(graph, npc_id, faction_id, tick=0):
    g = copy.deepcopy(graph or {})
    f = g.get("factions", {}).get(faction_id)
    if f is None:
        return g
    if npc_id not in (f.get("members") or []):
        f.setdefault("members", []).append(npc_id)
    npc_info = g.setdefault("npcs", {}).setdefault(npc_id, {})
    fids = list(npc_info.get("faction_ids") or [])
    if faction_id not in fids:
        fids.append(faction_id)
    npc_info["faction_ids"] = fids
    hist = list(f.get("history") or [])
    hist.append(f"{npc_id} 加入 (tick={tick})")
    f["history"] = hist[-10:]
    return g


def faction_leave(graph, npc_id, faction_id, tick=0, note=None):
    g = copy.deepcopy(graph or {})
    f = g.get("factions", {}).get(faction_id)
    if f is not None:
        f["members"] = [m for m in (f.get("members") or []) if m != npc_id]
    npc_info = g.get("npcs", {}).get(npc_id)
    if npc_info is not None:
        fids = [x for x in (npc_info.get("faction_ids") or []) if x != faction_id]
        npc_info["faction_ids"] = fids
    if f is not None:
        hist = list(f.get("history") or [])
        hist.append(f"{npc_id} 离开 (tick={tick})" + (f": {note}" if note else ""))
        f["history"] = hist[-10:]
    return g


def set_faction_relation(graph, faction_a, faction_b, relation_type, tick=0):
    if relation_type not in VALID_FACTION_RELATION_TYPES:
        return graph
    g = copy.deepcopy(graph or {})
    fa = g.get("factions", {}).get(faction_a)
    fb = g.get("factions", {}).get(faction_b)
    if fa is None or fb is None:
        return g
    if relation_type == "ally":
        if faction_b not in (fa.get("allies") or []):
            fa.setdefault("allies", []).append(faction_b)
        if faction_a not in (fb.get("allies") or []):
            fb.setdefault("allies", []).append(faction_a)
        fa.setdefault("hostiles", []).remove(faction_b) if faction_b in (fa.get("hostiles") or []) else None
        fb.setdefault("hostiles", []).remove(faction_a) if faction_a in (fb.get("hostiles") or []) else None
    elif relation_type == "hostile":
        if faction_b not in (fa.get("hostiles") or []):
            fa.setdefault("hostiles", []).append(faction_b)
        if faction_a not in (fb.get("hostiles") or []):
            fb.setdefault("hostiles", []).append(faction_a)
        fa.setdefault("allies", []).remove(faction_b) if faction_b in (fa.get("allies") or []) else None
        fb.setdefault("allies", []).remove(faction_a) if faction_a in (fb.get("allies") or []) else None
    return g


# ============================================================
# 舆论
# ============================================================
def create_rumor(graph, content, source, tick=0, credibility=0.5, targets=None):
    g = copy.deepcopy(graph or {})
    rid = f"rumor::{uuid.uuid4().hex[:10]}"
    g.setdefault("rumors", {})[rid] = {
        "id": rid, "content": str(content)[:200], "source": source,
        "credibility": _clamp(credibility), "type": "fact",
        "heat": 1.0, "created_tick": tick,
        "known_by": list(dict.fromkeys([source] + (targets or []))),
        "history": [],
    }
    return g, rid


def spread_rumor(graph, rumor_id, from_npc, to_npc, tick=0, distortion=0.0):
    g = copy.deepcopy(graph or {})
    r = g.get("rumors", {}).get(rumor_id)
    if r is None:
        return g
    if to_npc not in (r.get("known_by") or []):
        r["known_by"] = list(r.get("known_by") or []) + [to_npc]
    # 可信度衰减
    r["credibility"] = _clamp(r.get("credibility", 0.5) - 0.05 - abs(distortion) * 0.1)
    r["heat"] = min(1.0, r.get("heat", 0.0) + 0.1)
    hist = list(r.get("history") or [])
    hist.append(f"{from_npc}->{to_npc} (tick={tick})")
    r["history"] = hist[-10:]
    return g


def decay_rumors(graph, tick=0, half_life=5.0):
    g = copy.deepcopy(graph or {})
    for rid, r in (g.get("rumors") or {}).items():
        age = max(0, tick - int(r.get("created_tick", tick)))
        r["heat"] = max(0.0, r.get("heat", 1.0) * (0.5 ** (age / max(1.0, half_life))))
        if r["heat"] < 0.05 and r.get("type") != "archived":
            r["type"] = "archived"
    return g


# ============================================================
# 情绪传染 / 地位层级（图层辅助）
# ============================================================
def emotion_contagion(graph, npcs, tick=0, damping=0.05):
    """基于亲密关系传播 mood，返回 mood patch dict {npc_id: new_mood_str}。"""
    patches = {}
    for nid, info in (npcs or {}).items():
        mems = []
        for key, e in (graph.get("relationships") or {}).items():
            if e.get("a") == nid or e.get("b") == nid:
                other = e["b"] if e.get("a") == nid else e["a"]
                if (e.get("familiarity", 0) >= 0.5 or e.get("trust", 0) >= 0.5):
                    mems.append((other, e))
        # 简化：取最亲密的对方 mood
        if not mems:
            continue
        mems.sort(key=lambda x: (x[1].get("familiarity", 0) + x[1].get("trust", 0)), reverse=True)
        other_id = mems[0][0]
        other_info = (npcs or {}).get(other_id) or {}
        other_mood = (other_info.get("mood") or {}).get("current")
        if other_mood and other_mood != (info.get("mood") or {}).get("current"):
            patches[nid] = other_mood
    return patches


def compute_status(npcs, graph=None):
    """从 role/self_interest/social_initiative 推导地位分数 0-1。"""
    scores = {}
    for nid, info in (npcs or {}).items():
        role = str((info or {}).get("role", "") or "")
        si = float((info or {}).get("self_interest", 0.5) or 0.5)
        si_soc = float((info or {}).get("social_initiative", 0.4) or 0.4)
        att = float((info or {}).get("attachment", 0.5) or 0.5)
        score = (si * 0.3 + si_soc * 0.3 + att * 0.2 + 0.2)
        # role 关键词加成
        if any(w in role for w in ("长官", "主管", "老板", "队长", "首领", "主", "长")):
            score = min(1.0, score + 0.2)
        scores[nid] = _clamp(score)
    return scores


# ============================================================
# 更新指令分发
# ============================================================
def apply_update(graph, update, npcs=None, tick=0):
    if not isinstance(update, dict):
        return graph
    op = str(update.get("op", "")).strip().lower()
    if op not in VALID_SOCIAL_UPDATE_OPS:
        return graph
    npcs = npcs or {}
    if op == "interact":
        return record_interaction(
            graph, update.get("a"), update.get("b"), tick=tick,
            df=float(update.get("df", 0.0)), dt=float(update.get("dt", 0.0)),
            interaction_type=update.get("interaction_type", ""),
            note=update.get("note"), connection_type=update.get("connection_type"),
        )
    if op == "reveal":
        owner = update.get("owner")
        knower = update.get("knower")
        fact = update.get("fact", "")
        shared = bool(update.get("shared", False))
        if knower and knower != "player" and knower != owner:
            return add_secret_connection(graph, owner, knower, shared=shared, tick=tick, fact=fact)
        return graph
    if op == "set":
        return set_relationship(graph, update.get("a"), update.get("b"), **(update.get("fields") or {}))
    if op == "edge_delta":
        attr = str(update.get("attr", "") or "").strip().lower()
        a = str(update.get("a", "") or "").strip()
        b = str(update.get("b", "") or "").strip()
        if attr not in VALID_EDGE_ATTRS or not a or not b or a == b:
            return graph
        rel = get_relationship(graph, a, b)
        try:
            value = float(rel.get(attr, 0.0) or 0.0) + float(update.get("delta", 0.0) or 0.0)
        except (TypeError, ValueError):
            return graph
        return set_relationship(
            graph, a, b,
            **{attr: _clamp(value), "last_interaction_type": "edge_delta"},
        )
    if op == "connect":
        return connect(graph, update.get("a"), update.get("b"), update.get("connection_type"),
                      tick=tick, strength=update.get("strength", 0.5), note=update.get("note"))
    if op == "disconnect":
        return disconnect(graph, update.get("a"), update.get("b"), tick=tick, note=update.get("note"),
                         dormant=update.get("dormant", True))
    if op == "faction_join":
        return faction_join(graph, update.get("npc"), update.get("faction"), tick=tick)
    if op == "faction_leave":
        return faction_leave(graph, update.get("npc"), update.get("faction"), tick=tick, note=update.get("note"))
    if op == "rumor_create":
        g, _ = create_rumor(graph, update.get("content"), update.get("source"), tick=tick,
                           credibility=update.get("credibility", 0.5),
                           targets=update.get("targets"))
        return g
    if op == "rumor_spread":
        return spread_rumor(graph, update.get("rumor_id"), update.get("from"), update.get("to"), tick=tick,
                          distortion=float(update.get("distortion", 0.0)))
    if op == "player_catalyst":
        return record_interaction(graph, update.get("a"), update.get("b"), tick=tick,
                                df=float(update.get("df", 0.05)), dt=float(update.get("dt", 0.03)),
                                note=update.get("note", "玩家催化"), connection_type=update.get("connection_type"))
    return graph


def apply_social_updates(graph, updates, npcs=None, tick=0, processed=None):
    processed = set(processed or [])
    new_processed = []
    g = graph
    for u in (updates or []):
        if not isinstance(u, dict):
            continue
        uid = str(u.get("id", "") or "")
        if uid and uid in processed:
            continue
        g = apply_update(g, u, npcs=npcs, tick=tick)
        if uid:
            new_processed.append(uid)
    return g, new_processed


# ============================================================
# 查询 / Prompt 注入
# ============================================================
def social_context_for_npc(graph, npc_id, npcs, tick=None):
    lines = []
    rels = (graph or {}).get("relationships") or {}
    for key, e in rels.items():
        if e.get("a") != npc_id:
            continue
        other = e.get("b")
        oname = (npcs or {}).get(other, {}).get("name", other)
        ct = ",".join(e.get("connection_types") or []) or "无"
        via_txt = ""
        if e.get("via"):
            via_txt = f"，经{(npcs or {}).get(e['via'], {}).get('name', e['via'])}牵线"
        lines.append(
            f"- {oname}：熟悉{e.get('familiarity',0):.2f}/信任{e.get('trust',0):.2f}"
            f"/亲和{e.get('affinity',0):.2f}/畏惧{e.get('fear',0):.2f}"
            f"/怨恨{e.get('resentment',0):.2f}/依赖{e.get('dependency',0):.2f}"
            f"（互动{e.get('interactions',0)}次，连接：{ct}{via_txt}）"
        )
    out = []
    if lines:
        out.append("[社交网络-你认识的人]\n" + "\n".join(lines))
    # 阵营：筛选 members 含 npc_id 的阵营，提供完整内容
    f_lines = []
    for fid, f in ((graph or {}).get("factions") or {}).items():
        if not isinstance(f, dict):
            continue
        if npc_id not in (f.get("members") or []):
            continue
        rels = f.get("relations") or []
        rel_txt = ", ".join(f"{r.get('type')}:{r.get('faction')}" for r in rels) if rels else "无"
        member_names = [str((npcs or {}).get(m, {}).get("name", m)) for m in members]
        f_lines.append(
            f"- id:{fid}（后台） | 名称:{f.get('name', fid)} | 目标:{f.get('goal', '')} "
            f"| 成员:{'、'.join(member_names) if member_names else '无'} | 关系:{rel_txt}"
        )
    if f_lines:
        out.append("[社交网络-你的阵营]\n" + "\n".join(f_lines))
    # 舆论（该 NPC 已知的）
    rumor_lines = []
    for rid, r in ((graph or {}).get("rumors") or {}).items():
        if npc_id in (r.get("known_by") or []):
            rumor_lines.append(f"- {str(r.get('content',''))[:40]}（可信度{r.get('credibility',0):.2f}，热度{r.get('heat',0):.2f}）")
    if rumor_lines:
        out.append("[社交网络-你听过的舆论]\n" + "\n".join(rumor_lines[:5]))
    return "\n".join(out)


def create_update(op, **kwargs):
    """构造一条社交更新指令，自动分配 id。"""
    u = {"id": f"{op}::{uuid.uuid4().hex[:10]}", "op": op}
    u.update(kwargs)
    return u