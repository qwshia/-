"""意图汇合节点：intent_merge_node

五个意图消费节点（move/item/attire/social/short_plan）执行完毕后，
合并 npcs patch、清空 npc_intents，作为汇合点。无副作用、不调 LLM。
保留上一轮意图快照 last_npc_intents 供 bystander_trigger 等节点扫描。
"""
from state import AgentState


async def intent_merge_node(state: AgentState) -> dict:
    # 合并已在 reducer 层完成；此节点仅显式清空 npc_intents，保证当轮无残余
    # 保留快照，避免 bystander_trigger 在清空后无法扫描本轮意图
    snapshot = state.get("npc_intents")
    return {"npc_intents": None, "last_npc_intents": list(snapshot) if isinstance(snapshot, list) else []}
