"""多智能体互动叙事游戏 · 世界引擎版 CLI"""
import os
import sys
import json
import asyncio

for stream in (sys.stdin, sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8")
    except Exception:
        pass

from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

from graph import build_graph, load_checkpointer
from stream_bus import set_done, reset as reset_stream, _get as _sb_queue
from utils import _format_attire
from world_prompt_builder import TONES, SETTINGS, get_style_choices, register_style

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "checkpoints.db")

C_GRAY = "\033[90m"
C_CYAN = "\033[96m"
C_YELLOW = "\033[93m"
C_GREEN = "\033[92m"
C_RESET = "\033[0m"

LAST_OPTIONS = []


def _npc_name(npcs: dict, npc_id: str) -> str:
    return (npcs or {}).get(npc_id, {}).get("name", npc_id)


def _print_status(result: dict) -> None:
    print(f"\n{C_CYAN}========== 状态面板 =========={C_RESET}")
    print(f"{C_CYAN}[当前场景]{C_RESET}", result.get("current_scene", "未知"))
    if result.get("player_name"):
        print(f"{C_CYAN}[你的名字]{C_RESET}", result.get("player_name"))
    if result.get("time_phase"):
        print(f"{C_CYAN}[当前时间]{C_RESET}", result.get("time_phase"))
    avail = result.get("available_scenes") or []
    if avail:
        print(f"{C_CYAN}[可去场景]{C_RESET}", "、".join(avail))
    npcs = result.get("npcs") or {}
    scene = result.get("current_scene", "")
    present = [(nid, info) for nid, info in npcs.items() if info.get("location") == scene]
    if present:
        names = "、".join(f"{info.get('name','')}（{info.get('role','')}）" for _, info in present)
        print(f"{C_CYAN}[场景人物]{C_RESET}", names)
    else:
        print(f"{C_CYAN}[场景人物]{C_RESET}", "（这里没有其他人）")

    items = result.get("player_items") or []
    if items:
        desc_map = result.get("item_desc_map") or {}
        bag_lines = []
        for item in items:
            if isinstance(item, dict):
                _name = str(item.get("name", "") or "").strip()
                _desc = desc_map.get(_name) or item.get("desc") or '用途不明'
            else:
                _name = str(item).strip()
                _desc = desc_map.get(_name, '用途不明')
            bag_lines.append(f"{_name}（{_desc}）")
        bag = "；\n".join(bag_lines)
        print(f"{C_CYAN}[背包]{C_RESET}\n{bag}")
    else:
        print(f"{C_CYAN}[背包]{C_RESET}（空）")
    print(f"{C_CYAN}[对话轮数]{C_RESET}", result.get("analysis_counter", 0))
    clues = result.get("player_revealed_clues") or []
    if clues:
        print(f"{C_CYAN}[已知线索]{C_RESET}", "；".join(clues[-5:]))
    affs = {nid: info.get("affection", 0) for nid, info in npcs.items()}
    if affs:
        print(f"{C_CYAN}[好感度]{C_RESET}", {_npc_name(npcs, k): v for k, v in affs.items()})




def _print_roster(result: dict) -> None:
    print("\n" + "=" * 40)
    print("【人物名单】")
    npcs = result.get("npcs") or {}
    for npc_id, info in npcs.items():
        print(f"  - {info.get('name','')}（{npc_id}）：{info.get('role','')} | 性格{info.get('personality','?')} | "
              f"外貌{info.get('appearance','?')} | 在 {info.get('location','?')} | 穿 {_format_attire(info.get('attire', []))}")
    print("=" * 40)


async def _stream_player(names: dict, silent: bool = False) -> None:
    """消费 stream_bus 队列，按 NPC 排队流式播放。silent=True 时不打印文本。"""
    import stream_bus

    q = _sb_queue()
    current: str | None = None
    buffers: dict[str, dict] = {}

    def _header(nid: str) -> None:
        if silent:
            return
        display = names.get(nid, nid)
        color = C_YELLOW if str(nid).endswith("1") else C_CYAN
        print(f"\n{color}[{display}]{C_RESET} ", end="", flush=True)

    def _try_play() -> None:
        nonlocal current
        if current is not None:
            return
        for nid, buf in list(buffers.items()):
            if buf["chunks"]:
                if not buf["header_shown"]:
                    buf["header_shown"] = True
                    _header(nid)
                current = nid
                while buf["chunks"]:
                    if not silent:
                        print(buf["chunks"].pop(0), end="", flush=True)
                    else:
                        buf["chunks"].pop(0)
                if buf["ended"]:
                    if not silent:
                        print()
                    current = None
                    _try_play()
                return

    while True:
        if (current is None and stream_bus.is_finished()
                and q.empty() and all(b["ended"] for b in buffers.values())):
            break
        try:
            item = await asyncio.wait_for(q.get(), timeout=0.3)
        except asyncio.TimeoutError:
            continue
        kind = item[0]
        if kind == "start":
            nid = item[1]
            buffers.setdefault(nid, {"chunks": [], "ended": False, "header_shown": False})
            if current is None:
                _try_play()
        elif kind == "chunk":
            _, nid, text = item
            buf = buffers.setdefault(nid, {"chunks": [], "ended": False, "header_shown": False})
            if nid == current:
                if not silent:
                    print(text, end="", flush=True)
            else:
                buf["chunks"].append(text)
                if current is None:
                    _try_play()
        elif kind == "end":
            nid = item[1]
            buf = buffers.setdefault(nid, {"chunks": [], "ended": False, "header_shown": False})
            buf["ended"] = True
            if nid == current and not buf["chunks"]:
                print()
                current = None
                _try_play()
            elif current is None:
                _try_play()
    print()


async def _stream_round(app, msg, config, names: dict) -> dict:
    global LAST_OPTIONS
    LAST_OPTIONS = []
    reset_stream()
    print(f"{C_GRAY}（思考中……）{C_RESET}", flush=True)

    player = None
    is_multi = False

    async for item in app.astream({"user_msg": msg}, config, stream_mode="updates"):
        for node_name, update in (item.items() if isinstance(item, dict) else []):
            if not isinstance(update, dict):
                continue
                
            # 在流式事件中捕获准确的 active_targets 并启动播放器
            if node_name == "record_input" and player is None:
                targets = update.get("active_targets") or []
                is_multi = len(targets) > 1
                # 彻底关闭流式打印，交由下方全量输出，防止半截截断重复
                player = asyncio.create_task(_stream_player(names, silent=True))
            elif player is None:
                # 如果走的是指令路径，同样静音
                is_multi = False
                player = asyncio.create_task(_stream_player(names, silent=True))
            if node_name == "time_node":
                ui_events = update.get("ui_events") or []
                for ev in ui_events:
                    if ev.get("type") == "pending_expired":
                        print(f"\n{C_GRAY}【放弃】{ev.get('npc_name')} 最终没能做成（{ev.get('kind')}）{C_RESET}", flush=True)
                    elif ev.get("type") == "npc_move":
                        print(f"\n{C_GRAY}【系统】{ev.get('npc')} 悄悄去了 {ev.get('target_scene')}。{C_RESET}", flush=True)
                    elif ev.get("type") in ("item_transfer", "item_acquired", "item_given"):
                        print(f"\n{C_GRAY}【物品】{ev.get('item')} {ev.get('type')} {ev}{C_RESET}", flush=True)
                continue
            if node_name == "npc_worker":
                # 多并发时不打印单人台词（台词已由 npc_worker 直接写入 history）
                if not is_multi:
                    ui_events = update.get("ui_events") or []
                    is_bystander = any(ev.get("type") == "npc_bubble" for ev in ui_events)
                    hist = update.get("history") or []
                    for e in hist:
                        sp = e.get("speaker")
                        content = e.get("content")
                        if not content:
                            continue
                        if sp == "system":
                            print(f"\n{C_GRAY}{content}{C_RESET}", flush=True)
                        else:
                            # 终端改为全量文本直出，彻底规避流式截断吞字
                            npc_name = names.get(sp, sp)
                            if is_bystander:
                                print(f"\n{C_GRAY}【旁观】[{npc_name}]{C_RESET} {content}", flush=True)
                            else:
                                print(f"\n{C_YELLOW}[{npc_name}]{C_RESET} {content}", flush=True)
                    for ev in ui_events:
                        if ev.get("type") == "npc_bubble":
                            continue
                        if ev.get("type") == "show_options":
                            opts = ev.get("options") or []
                            if opts:
                                print(f"\n{C_CYAN}[选项]{C_RESET} " + "  ".join(f"{i+1}.{o}" for i, o in enumerate(opts)), flush=True)
                                LAST_OPTIONS[:] = opts
                            else:
                                LAST_OPTIONS.clear()
                        elif ev.get("type") == "ripple":
                            print(f"{C_GRAY}（{ev.get('npc_name','')}：{ev.get('text','')}）{C_RESET}", flush=True)
                        elif ev.get("type") == "observer_reaction":
                            print(f"{C_GRAY}【旁观】{ev.get('npc_name','')}：{ev.get('text')}{C_RESET}", flush=True)
                continue
            elif node_name == "arbiter_node":
                hist = update.get("history") or []
                for e in hist:
                    if e.get("speaker") == "system" and e.get("content"):
                        print(f"\n{C_GRAY}{e['content']}{C_RESET}", flush=True)
                ui_events = update.get("ui_events") or []
                for ev in ui_events:
                    if ev.get("type") == "npc_move":
                        print(f"\n{C_GRAY}【系统】{ev.get('npc')} 悄悄去了 {ev.get('target_scene')}。{C_RESET}", flush=True)
                continue
            elif node_name == "npc_move_node":
                ui_events = update.get("ui_events") or []
                for ev in ui_events:
                    if ev.get("type") == "npc_move":
                        print(f"\n{C_GRAY}【系统】{ev.get('npc')} 去了 {ev.get('target_scene')}。{C_RESET}", flush=True)
                continue
                hist = update.get("history") or []
                for e in hist:
                    if e.get("speaker") == "system" and e.get("content"):
                        print(f"\n{C_GRAY}{e['content']}{C_RESET}", flush=True)
            elif node_name == "item_node":
                hist = update.get("history") or []
                for e in hist:
                    if e.get("speaker") != "user" and e.get("content"):
                        print(f"\n{C_GRAY}{e['content']}{C_RESET}", flush=True)
                continue
            elif node_name == "record_input":
                hist = update.get("history") or []
                for e in hist:
                    if e.get("speaker") == "system" and e.get("content"):
                        print(f"\n{C_GRAY}{e['content']}{C_RESET}", flush=True)
            elif node_name == "p2p_node":
                # 把 p2p_node 前置拦截的报错打印出来
                hist = update.get("history") or []
                for e in hist:
                    if e.get("speaker") == "system" and e.get("content"):
                        print(f"\n{C_GRAY}{e['content']}{C_RESET}", flush=True)
                if update.get("p2p_transcript"):
                    print(f"\n{C_GRAY}【旁听】{C_RESET}{update['p2p_transcript']}", flush=True)
                ui_events = update.get("ui_events") or []
                for ev in ui_events:
                    if ev.get("type") == "pending_expired":
                        print(f"\n{C_GRAY}【放弃】{ev.get('npc_name')} 最终没能做成（{ev.get('kind')}）{C_RESET}", flush=True)
                    elif ev.get("type") == "npc_move":
                        print(f"\n{C_GRAY}【系统】{ev.get('npc')} 悄悄去了 {ev.get('target_scene')}。{C_RESET}", flush=True)
                continue
            elif node_name == "hint_node":
                hist = update.get("history") or []
                for e in hist:
                    if e.get("speaker") == "system" and e.get("content"):
                        print(f"\n{C_GREEN}[导演提示]{C_RESET} {e['content']}", flush=True)
            elif node_name == "judge_ending":
                hist = update.get("history") or []
                for e in hist:
                    if e.get("speaker") == "system" and e.get("content"):
                        print("\n" + "=" * 50)
                        print(e.get("content"))
                        print("=" * 50)
                        print(f"{C_GRAY}（结局已揭晓，你仍可继续探索与对话）{C_RESET}", flush=True)

    set_done()
    await player
    print("\n")
    final_state = (await app.aget_state(config)).values
    return final_state


# 主入口：初始化图，循环读取输入并执行
async def main() -> None:
    async with load_checkpointer(DB_PATH) as (checkpointer, ckpt_type):
        app = build_graph(checkpointer=checkpointer)

        thread_id = input("会话 ID（默认 script-design-session；开始新任务请换一个）：\n> ").strip()
        if not thread_id:
            thread_id = "script-design-session"
        config = {"configurable": {"thread_id": thread_id}, "recursion_limit": 100}

        print("=" * 60)
        print("剧本设计游戏 · 世界引擎版（动态 NPC + 调查 + 确定性解锁）")
        print("=" * 60)

        snapshot = await app.aget_state(config)
        result = snapshot.values

        if result.get("npcs") and not result.get("game_over"):
            print("\n[恢复] 该会话已有剧本，直接继续：")
            print("  背景：", (result.get("backstory") or "无")[:120])
            _print_roster(result)
            _print_status(result)
        else:
            # tone
            print("\n可选风格 tone：")
            tone_choices = get_style_choices("tone")
            for i, (k, cn) in enumerate(tone_choices, 1):
                print(f"  {i}. {cn}")
            print(f"  {len(tone_choices) + 1}. 自定义")
            tone_input = input("选择风格编号或名称：").strip()
            tone = ""
            if tone_input.isdigit():
                idx = int(tone_input) - 1
                if 0 <= idx < len(tone_choices):
                    tone = tone_choices[idx][0]
                elif idx == len(tone_choices):
                    cn = input("自定义风格中文名：").strip()
                    if cn:
                        tone = register_style("tone", cn)
            elif tone_input:
                for k, cn in tone_choices:
                    if tone_input.lower() == k or tone_input == cn:
                        tone = k
                        break
                if not tone:
                    cn = tone_input
                    tone = register_style("tone", cn)

            # setting
            print("\n可选类型 setting：")
            setting_choices = get_style_choices("setting")
            for i, (k, cn) in enumerate(setting_choices, 1):
                print(f"  {i}. {cn}")
            print(f"  {len(setting_choices) + 1}. 自定义")
            setting_input = input("选择类型编号或名称：").strip()
            setting = ""
            if setting_input.isdigit():
                idx = int(setting_input) - 1
                if 0 <= idx < len(setting_choices):
                    setting = setting_choices[idx][0]
                elif idx == len(setting_choices):
                    cn = input("自定义类型中文名：").strip()
                    if cn:
                        setting = register_style("setting", cn)
            elif setting_input:
                for k, cn in setting_choices:
                    if setting_input.lower() == k or setting_input == cn:
                        setting = k
                        break
                if not setting:
                    cn = setting_input
                    setting = register_style("setting", cn)

            # scale
            print("\n可选规模 scale：")
            print("  1. small (NPC 1-3人, 场景 2-4个)")
            print("  2. medium (NPC 3-8人, 场景 5-7个)")
            print("  3. large (NPC 8+人, 场景 10+个)")
            print("  4. 自定义 (输入 NPC 人数与场景数)")
            scale_input = input("选择规模编号：").strip()
            scale = "medium"
            if scale_input == "1":
                scale = "small"
            elif scale_input == "2":
                scale = "medium"
            elif scale_input == "3":
                scale = "large"
            elif scale_input == "4":
                n = input("NPC 人数：").strip()
                m = input("场景数：").strip()
                scale = f"NPC {n}人, 场景 {m}个"

            # difficulty
            print("\n可选难度 difficulty：")
            print("  1. easy")
            print("  2. normal")
            print("  3. hard")
            diff_input = input("选择难度编号：").strip()
            difficulty = "normal"
            if diff_input == "1":
                difficulty = "easy"
            elif diff_input == "2":
                difficulty = "normal"
            elif diff_input == "3":
                difficulty = "hard"

            # playability
            print("\n可选可玩性 playability：")
            print("  1. basic")
            print("  2. enhanced")
            play_input = input("选择可玩性编号：").strip()
            playability = "enhanced"
            if play_input == "1":
                playability = "basic"
            elif play_input == "2":
                playability = "enhanced"

            style_profile = {
                "tone": tone,
                "setting": setting,
                "scale": scale,
                "difficulty": difficulty,
                "playability": playability,
            }
            player_name = input("\n请输入你的名字（默认：玩家）：").strip()
            if not player_name:
                player_name = "玩家"
            task = input(
                "\n请给导演一句话的剧本要求（可指定NPC人数，如“两个嫌疑人”）。\n"
                "提示：可指定NPC名字与风格（如“女主叫周砚，民国风”）；不指定则由导演自行生成。\n> "
            ).strip()
            result = await app.ainvoke({"task": task, "style_profile": style_profile, "player_name": player_name}, config)

            print("\n" + "=" * 40)
            print("【剧本背景】")
            print(result.get("backstory", "无"))
            print("\n【主线目标】")
            print(result.get("ending_goal", "无"))
            sc = (result.get("scenes") or {}).get(result.get("current_scene", ""), {})
            if sc.get("desc"):
                print(f"\n【{result.get('current_scene')}】{sc['desc']}")
            init_items = result.get("player_items") or []
            if init_items:
                desc_map = result.get("item_desc_map") or {}
                print("\n【你随身携带】")
                for it in init_items:
                    if isinstance(it, dict):
                        _name = str(it.get("name", "") or "").strip()
                        _desc = it.get("desc") or desc_map.get(_name, '用途不明')
                    else:
                        _name = str(it).strip()
                        _desc = desc_map.get(_name, '用途不明')
                    print(f"  - {_name}：{_desc}")
            print("=" * 40 + "\n")

            _print_roster(result)
            _print_status(result)

        while True:
            # 主循环：读取玩家输入，路由到图，打印状态面板
            if result.get("game_over"):
                print("\n[系统] 剧本已结束。输入 quit 退出。")
                break

            try:
                msg = input(
                    "\n[行动]（@数字 对话 | !去 地点 | !调查 物品 | !打开 物品 | !提示 | !偷 NPC | !结局是 推理 | quit退出）：\n> "
                ).strip()
            except EOFError:
                break
            if msg.lower() in ("quit", "exit", "退出") or msg.lstrip().lstrip("!！").lower() in ("quit", "exit", "退出"):
                print("\n[系统] 已退出。")
                break
            if not msg:
                continue

            if msg.isdigit() and LAST_OPTIONS:
                idx = int(msg) - 1
                if 0 <= idx < len(LAST_OPTIONS):
                    msg = LAST_OPTIONS[idx]

            npcs = result.get("npcs") or {}
            names = {nid: info.get("name", nid) for nid, info in npcs.items()}
            result = await _stream_round(app, msg, config, names)
            _print_status(result)


if __name__ == "__main__":
    asyncio.run(main())
