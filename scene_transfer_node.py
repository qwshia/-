"""Scene transfer node: scene_transfer_node

位置：arbiter_node / contest_node 之后，npc_move_node 之前。
职责：
- 不处理移动，不消费意图，不写记忆。
- 仅对同一目标门禁场景的多方 move 意图做联合校验：
  若任一 mover（或组合）具备开门凭证，则把目标加入 opened_scenes，
  使下游 npc_move_node / player_action_node 能正常放行并移动所有人。
- 门一旦打开即保留为 opened（不自动关闭）。
"""
from state import AgentState
from item_utils import player_has_item


def _npc_has_key(npc_name, key_name, props):
    if not key_name:
        return False
    for p in props or []:
        if (str(p.get("name", "")).strip() == key_name
                and str(p.get("holder", "")).strip() == npc_name
                and not bool(p.get("locked"))):
            return True
    return False


def _combined_can_unlock(sdef, movers, player_items, props, npcs):
    """联合校验：凭证可跨 mover 组合（both 模式下钥匙与生物可分属不同 mover）。"""
    mode = str(sdef.get("lock_mode") or "").strip().lower()
    key_name = str(sdef.get("key_name") or "").strip()
    bio_holder = str(sdef.get("bio_holder") or "").strip()

    has_key = False
    has_bio = False

    for m in movers:
        if m["kind"] == "player":
            if key_name and player_has_item(key_name, player_items, props):
                has_key = True
        else:
            info = npcs.get(m["nid"]) if isinstance(npcs, dict) else None
            name = str((info or {}).get("name", m["nid"]) or m["nid"]).strip()
            if key_name and _npc_has_key(name, key_name, props):
                has_key = True
            if bio_holder and bio_holder == name:
                has_bio = True

    if mode == "physical":
        if key_name and not has_key:
            return False
        return True
    if mode == "bio":
        if bio_holder and not has_bio:
            return False
        return True
    if mode == "both":
        if key_name and not has_key:
            return False
        if bio_holder and not has_bio:
            return False
        return True
    if mode == "either":
        if not (key_name or bio_holder):
            return True
        return bool(has_key or has_bio)
    # 未知 lock_mode：保守放行
    return True


async def scene_transfer_node(state: AgentState, config=None) -> dict:
    npcs = state.get("npcs") or {}
    scenes = state.get("scenes") or {}
    avail = set(state.get("available_scenes") or [])
    opened = list(state.get("opened_scenes") or [])
    props = state.get("props") or []
    player_items = state.get("player_items") or []

    player_intent = state.get("player_intent") or {}
    npc_intents = state.get("npc_intents") or []

    # 玩家 move 目标
    player_target = None
    if isinstance(player_intent, dict):
        cmd = player_intent.get("command") or {}
        if isinstance(cmd, dict) and str(cmd.get("type", "")).strip().lower() == "move":
            player_target = str(cmd.get("scene") or cmd.get("target") or "").strip()

    # NPC move 目标分组
    npc_by_target = {}
    for entry in npc_intents:
        if not isinstance(entry, dict):
            continue
        intent = entry.get("intent")
        if not isinstance(intent, dict):
            continue
        if str(intent.get("kind", "")).strip().lower() != "move":
            continue
        target = str(intent.get("target") or intent.get("scene") or "").strip()
        if not target:
            continue
        npc_by_target.setdefault(target, []).append(entry.get("npc_id"))

    opened_changed = False

    targets = set()
    if player_target:
        targets.add(player_target)
    targets.update(npc_by_target.keys())

    for target in targets:
        if target not in avail:
            continue
        if target in opened:
            continue

        sdef = scenes.get(target) if isinstance(scenes, dict) else None
        sdef = sdef if isinstance(sdef, dict) else {}
        if not sdef.get("locked"):
            continue

        movers = []
        if player_target == target:
            movers.append({"kind": "player"})
        for nid in npc_by_target.get(target, []):
            movers.append({"kind": "npc", "nid": nid})

        if not movers:
            continue

        if _combined_can_unlock(sdef, movers, player_items, props, npcs):
            opened.append(target)
            opened_changed = True

    out = {}
    if opened_changed:
        out["opened_scenes"] = opened
    return out
