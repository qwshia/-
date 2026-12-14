"""社交网络串行节点：social_node

消费 social_updates 指令，应用到 social_graph；
p2p 交互仅记录计数，不修改属性；舆论衰减。
"""
from social_network import apply_social_updates, empty_social_graph
from social_network import decay_rumors
from state import AgentState


async def social_node(state: AgentState) -> dict:
    npcs = state.get("npcs") or {}
    graph = state.get("social_graph")
    if not isinstance(graph, dict):
        graph = empty_social_graph(npcs)

    tick = int(state.get("world_tick") or 0)
    processed = state.get("processed_social_updates") or []

    # 1) 消费手动更新指令
    graph, new_processed = apply_social_updates(
        graph, state.get("social_updates") or [], npcs=npcs, tick=tick, processed=processed
    )

    # 2) 舆论衰减
    graph = decay_rumors(graph, tick=tick)

    out = {"social_graph": graph}
    if new_processed:
        out["processed_social_updates"] = new_processed

    return out
