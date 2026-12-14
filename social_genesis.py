"""社交网络生成节点：social_genesis

在 NPC 血肉生成之后运行，读取剧本大纲与 NPC 名单，生成初始社交网络：
- 关系边（含多种连接类型）
- 共识区域
- 阵营
- 恩怨 / 债务
- 舆论种子

NPC 间关系与阵营全部由模型生成，代码不做自动推断。
"""
import json
import sys
from typing import Any, Dict, List

from langchain_core.messages import HumanMessage

from config import world_llm
from state import AgentState
from utils import _parse_json
from social_network import empty_social_graph


async def social_genesis(state: AgentState) -> dict:
    npcs = state.get("npcs") or {}
    if not npcs or len(npcs) <= 1:
        return {}

    backstory = state.get("backstory", "")
    global_truth = state.get("global_truth", "")
    ending_goal = state.get("ending_goal", "")

    from constants import (
        VALID_CONNECTION_TYPES, VALID_FACTION_RELATION_TYPES,
        VALID_EDGE_ATTRS, CONNECTION_TYPE_DESCRIPTIONS,
    )
    conn_types_txt = "/".join(
        f"{k}({CONNECTION_TYPE_DESCRIPTIONS.get(k, k)})" for k in sorted(VALID_CONNECTION_TYPES)
    )
    faction_rel_txt = "/".join(sorted(VALID_FACTION_RELATION_TYPES))
    edge_attrs_txt = "/".join(sorted(VALID_EDGE_ATTRS))

    # 提取 NPC 认知/血肉摘要供 LLM 参考
    npc_cog_lines = []
    for nid, info in npcs.items():
        info = info or {}
        cog = info.get("cognition") or []
        cog_txt = "; ".join(
            f"{c.get('type')}:{c.get('content')}" for c in cog if isinstance(c, dict) and c.get("content")
        )
        core_drive = info.get("core_drive") or []
        drive_txt = "; ".join(
            str(cd.get("goal", "")).strip() for cd in core_drive if isinstance(cd, dict) and str(cd.get("goal", "")).strip()
        )
        fears = info.get("fears") or []
        desires = info.get("desires") or []
        npc_cog_lines.append(
            f"- {nid}({info.get('name', nid)}) | role={info.get('role', '')} | "
            f"personality={info.get('personality', '')} | "
            f"core_drive={drive_txt or '无'} | "
            f"self_interest={info.get('self_interest', '')} | moral_boundary={info.get('moral_boundary', '')} | attachment={info.get('attachment', '')} | "
            f"fears={','.join(str(x).strip() for x in fears if str(x).strip()) or '无'} | "
            f"desires={','.join(str(x).strip() for x in desires if str(x).strip()) or '无'} | "
            f"cognition={cog_txt or '无'}"
        )

    prompt = f"""你是社交网络设计师.给定剧本与 NPC 名单,生成初始社交网络 JSON.

[铁律] 只输出严格 JSON,不要任何额外文字/说明/markdown 标记. JSON 必须合法: 双引号,无尾逗号,无注释.

[剧本背景]
backstory: {backstory}
global_truth: {global_truth}
ending_goal: {ending_goal}

[NPC认知摘要]
{chr(10).join(npc_cog_lines) if npc_cog_lines else "(无)"}

[任务]
基于剧本背景,真相,目标与 NPC 人设信息, 生成初始社交网络. NPC之间关系建立和阵营生成必须依靠剧本事实推断, 依据连接类型白名单中的现有类型.

[字段定义]
- relationships: 数组,每项表示一对 NPC 的一条有向关系边.由于关系有向,同一对 NPC 需输出两条边(a->b 与 b->a),各自描述对应方向的态度.字段:
  a: 发起方 npc_id; b: 接收方 npc_id
  edge attrs取值来自白名单 {edge_attrs_txt}: 0-1 浮点,越大表示程度越强, 可多选或单选. 
   connection_type: 连接类型（单个），取值来自白名单 {conn_types_txt}
  note: 简短说明
- factions: 数组,每项表示一个阵营(至少三个有共同点的NPC).字段:
  id: 阵营唯一 id; name: 阵营名; goal: 目标
  members: 成员 npc_id 列表
  relations: 数组,每项 {{"type":"{faction_rel_txt}","faction":"faction_id"}}, 表示与其它阵营的关系类型+阵营id, 有就写,没有就空数组
- rumors: 数组,每项表示一条舆论种子.字段:
  content: 内容; source: 来源 npc_id; credibility: 0-1 可信度,越大越可信
  targets: 初始传播目标 npc_id 列表

[规则]
1. 并不是每一个 NPC 都有关系,阵营或舆论. 只生成有依据的部分,没有依据的字段输出空数组.
2. familiarity/trust/credibility 为 0-1 浮点,越大表示程度越强.
3. 同一对 NPC 需输出两条有向边(a->b 与 b->a), 各自描述对应方向; 两方向的属性与链接类型可不同, 不要对称/镜像.
4. 要挟/被要挟 关系: 要挟/被要挟必须两两出现 不能一个a->b是要挟而b->a不是要挟, 要挟关系必须符合要挟者知道被要挟者的秘密, 并且被要挟者不知道这个事情. 其他关系类型不受此限制.
5. 一个阵营至少三个成员, 成员可以在不同阵营. 舆论, 名誉种子可选.
6. secret_leverage / secret_leveraged 必须成对且仅限同一对 NPC：A→B 为 secret_leverage，B→A 为 secret_leveraged，描述同一秘密；不得出现跨 NPC 配对。
7. info_channel 表示经第三人牵线，模型仅输出 connection_type=info_channel；via 由系统填入，无需输出。

[输出格式-严格JSON,无其他文字]
{{
  \"relationships\": [{{\"a\":\"npc_1\",\"b\":\"npc_2\",\"familiarity\":0.5,\"trust\":0.4,\"affinity\":0.3,\"fear\":0.1,\"resentment\":0.0,\"dependency\":0.2,\"connection_type\":\"alliance\",\"note\":\"简短说明\"}},{{\"a\":\"npc_2\",\"b\":\"npc_1\",\"familiarity\":0.3,\"trust\":0.2,\"affinity\":0.2,\"fear\":0.0,\"resentment\":0.0,\"dependency\":0.1,\"connection_type\":\"alliance\",\"note\":\"简短说明\"}}],
  "factions": [{{"id":"faction_1","name":"阵营名","goal":"目标","members":["npc_1"],"relations":[{{"type":"ally","faction":"faction_2"}}]}}],
  "rumors": [{{"content":"内容","source":"npc_1","credibility":0.5,"targets":["npc_2"]}}],
}}

[输出前内部自检(不输出)]
请重新阅读整个json,确定社交网络和阵营是否符合基本要求? NPC之间的关系和阵营成员信息是否按照规则的约定来形成? """

    try:
        response = await world_llm.ainvoke([HumanMessage(content=prompt)])
        parsed = _parse_json(response.content)
    except Exception as e:
        import traceback
        print(f"[social_genesis 生成失败] {type(e).__name__}: {str(e)[:300]}", file=sys.stderr)
        traceback.print_exc()
        parsed = {}

    if not isinstance(parsed, dict):
        parsed = {}

    graph = empty_social_graph(npcs)

    # relationships
    for r in (parsed.get("relationships") or []):
        if not isinstance(r, dict):
            continue
        a = str(r.get("a", "") or "").strip()
        b = str(r.get("b", "") or "").strip()
        if a not in npcs or b not in npcs or a == b:
            continue
        from social_network import set_relationship, record_interaction
        graph = record_interaction(
            graph, a, b, tick=0,
            note=str(r.get("note", "") or "").strip(),
            connection_type=None,
        )
        ct_raw = r.get("connection_type", r.get("connection_types"))
        if isinstance(ct_raw, list):
            ct = [str(x).strip() for x in ct_raw if str(x).strip() and str(x).strip() in VALID_CONNECTION_TYPES][:1]
        elif isinstance(ct_raw, str) and ct_raw.strip() and ct_raw.strip() in VALID_CONNECTION_TYPES:
            ct = [ct_raw.strip()]
        else:
            ct = []
        if ct:
            graph = set_relationship(graph, a, b, connection_types=ct)
        # 覆盖初始值为 LLM 建议值
        attrs = {}
        for attr in ("familiarity", "trust", "affinity", "fear", "resentment", "dependency"):
            if attr in r:
                try:
                    attrs[attr] = float(r.get(attr))
                except (TypeError, ValueError):
                    pass
        if attrs:
            graph = set_relationship(graph, a, b, **attrs)

    # factions
    for f in (parsed.get("factions") or []):
        if not isinstance(f, dict):
            continue
        members = [str(x).strip() for x in (f.get("members") or []) if str(x).strip() in npcs]
        # 阵营至少 3 个成员，不足则自动废弃
        if len(members) < 3:
            continue
        fid = str(f.get("id", "") or "").strip()
        if not fid:
            fid = f"faction_{len(graph.get('factions', {})) + 1}"
        name = str(f.get("name", fid) or fid).strip()
        goal = str(f.get("goal", "") or "").strip()
        relations = []
        for rel in (f.get("relations") or []):
            if not isinstance(rel, dict):
                continue
            rtype = str(rel.get("type", "")).strip()
            rfaction = str(rel.get("faction", "")).strip()
            if rtype and rfaction and rtype in VALID_FACTION_RELATION_TYPES:
                relations.append({"type": rtype, "faction": rfaction})
        from social_network import add_faction
        graph = add_faction(graph, fid, name, goal=goal, members=members, relations=relations, tick=0)

    # rumors
    for r in (parsed.get("rumors") or []):
        if not isinstance(r, dict):
            continue
        content = str(r.get("content", "") or "").strip()
        source = str(r.get("source", "") or "").strip()
        if not content or source not in npcs:
            continue
        targets = [str(x).strip() for x in (r.get("targets") or []) if str(x).strip() in npcs]
        from social_network import create_rumor
        graph, _ = create_rumor(graph, content, source, tick=0,
                               credibility=float(r.get("credibility", 0.5)),
                               targets=targets)

    return {"social_graph": graph}