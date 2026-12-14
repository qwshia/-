# 世界架构

## 设计约束

- 模型节点按各自的输出契约生成内容；图只在生成阶段、意图阶段和结算阶段之间传递明确的状态。
- 状态修改由确定性节点负责。并行 NPC 写入通过 `merge_npc` 按 NPC id 合并；意图消费使用串行流水线，避免一个节点读取未完成的上游修改。
- 主动交互者、旁观者、兜底 NPC 分属三个意图阶段，各阶段共用同一套意图消费节点。
- 世界时段只由玩家进入世界回合推进；提示和结局判定属于元操作，不推进时间。
- 旧 checkpoint 不迁移。时间模型版本不匹配时停止运行，并提示新建世界。

## 一、世界初始化

```text
START → round_start → world_genesis → npc_genesis
                                      ├─ NPC 数量 > 1 → social_genesis ─┐
                                      └─ NPC 数量 ≤ 1 ─────────────────┤
                                                        social_node → story_keeper → END
```

### `world_genesis`

- 输入：玩家任务 `task`、`style_profile`、`player_name`。
- 输出：`backstory`、`ending_goal`、`global_truth`、`truth_leads`、`endings`、场景库 `scenes`、开局道具 `props`、NPC 骨架、`time_start`。
- 运行时建立 `time_phase = time_start`、`world_tick = 0`、空的 `timed_events`/`fired_time_events`，并写入 `time_model_version = 2`。
- `time_start` 必须来自 `VALID_TIME_PHASES`。世界生成后不再使用全局 `time_limit` 或浮点时间进度。

### `npc_genesis`

- 输入：世界节点生成的 NPC 骨架及其背景、真相、线索、场景和道具。
- 输出：按 `npc_id` 键控的 NPC 详细人设，包括认知、情绪、动机、社交倾向、状态与记忆初值。
- 只负责 NPC 人设；不重写世界、时间或结局字段。

### `social_genesis`

- 输入：NPC 人设、`backstory`、`global_truth`、`endings`。
- 输出：初始 `social_graph`（关系、阵营、传闻、玩家声誉）。
- 仅在 NPC 数量大于 1 时运行。

### `social_node` / `story_keeper`

- `social_node` 消费尚未处理的 `social_updates`，更新社交图并记录关系变化。
- `story_keeper` 汇总当前世界历史，更新玩家线索、公开事实与世界动态。
- 初始化完成后执行一次；每个正常世界回合也在时间事件结算后执行。

## 二、玩家回合入口与时钟

```text
round_start
  ├─ 无世界 → world_genesis
  ├─ !提示 → hint_node → END
  ├─ !结局是… → judge_ending → END
  ├─ 有上一轮延迟 chat → p2p_node → player_turn_start
  └─ 其他世界输入 → player_turn_start
                           ↓
                    输入类型路由
```

### `round_start`

- 清空本轮临时数据：`npc_intents`、`round_intent_ids`、`contested_items`、活动场景、玩家意图和上轮动作记录。
- 保留 NPC 的 `current_intent`，因为 `chat` 意图要在本轮入口被消费。
- 记录本轮开始时的 NPC 位置和历史窗口起点。
- 若已有 NPC 但 `time_model_version != 2`，明确报错并要求新建世界；不把旧的进度值静默解释成新时钟。

### `p2p_node`

- 在玩家本轮动作前消费上一轮留下的 NPC `chat` 意图。
- 双方须在同一场景；处理互聊或单向问答，写入对话、记忆、社交更新及本轮意图。
- 只读取进入本轮时的已保存世界状态；本轮玩家输入尚未处理，也不会影响这次对话生成。
- 不推进世界时钟。P2P 产生的非 chat 意图写入本轮队列；当前玩家动作节点不得清空该队列，由随后第一个意图消费阶段处理。

### `player_turn_start`

- 对每个正常世界输入只执行一次：`world_tick += 1`。
- 每 `ACTIONS_PER_TIME_PHASE = 5` 个世界回合推进一个白名单时段，按 `time_start` 为起点循环计算 `time_phase`。
- 包含对话、调查、移动、物品操作及失败尝试；不包含提示和结局判定。
- 先于当前玩家动作与 NPC 响应运行，因此本轮 NPC 能看到本轮已推进后的 `time_phase`。

### 玩家输入节点

| 节点 | 输入 | 输出 / 责任 |
|---|---|---|
| `record_input` | `user_msg`、`npcs`、`current_scene` | 解析 `@npc_N` 目标；写用户历史、`active_targets`、活动场景。目标不在场时只写系统反馈。 |
| `intent_engine` | 玩家原话、唯一主动目标、场景/背包/道具清单 | 仅生成 `player_intent`：闲聊，或经过候选白名单约束的移动、物品、换装命令。 |
| `action_engine` | 玩家物理命令、场景和门禁数据 | 执行玩家移动/调查等动作，记录 `last_player_action` 和活动场景。 |
| `item_node` | 玩家物品意图、`props`、玩家背包及场景 | 处理玩家拿取、给予、偷窃等物品结果；之后进入主动意图消费链。 |

`!调查`、`!打开`、`!去` 进入 `action_engine`；偷窃指令进入 `item_node`；其他输入进入 `record_input`。物理动作不会提前唤醒旁观者，旁观统一在主动意图结算后触发。

## 三、三阶段意图处理

```text
主动 NPC 生成 → 意图消费 ─┐
                         ├→ 旁观者生成 → 同一意图消费 ─┐
                         │                            ├→ 全体兜底生成 → 同一意图消费 → time_node
```

图中只定义一套消费链，按 `intent_phase` 在同一轮中重复调用三次：

```text
arbiter_node → contest_node → scene_transfer_node → npc_move_node → npc_item_node
                                                                          ├→ npc_attire_node ─┐
                                                                          ├→ social_intent_node ├→ intent_merge_node
                                                                          └→ short_plan_node ─┘
```

`npc_attire_node`、`social_intent_node`、`short_plan_node` 可并行运行；`intent_merge_node` 使用显式汇合边，等待三者全部完成后才继续。

### 阶段 1：主动 NPC

- `record_input` 只唤醒玩家明确指定的 `active_targets`；非目标 NPC 不混入主动响应批次。
- `npc_worker` 读取目标 NPC 人设、当前玩家输入、玩家意图、历史、当前场景、社交图、物品、线索、短期计划、风格及时间等上下文，输出 NPC 回应、状态变化和一个意图标签。
- 物理玩家动作没有直接对话目标时，先处理玩家动作结果，再经过此阶段的空/已有意图结算。
- P2P 产生的意图也在本阶段收集。`arbiter_node` 保留合法的 `chat` 意图供下一轮处理，其余意图转成 `npc_intents` 并清空 NPC 的 `current_intent`。

### 意图消费节点契约

| 节点 | 读取 | 处理与写入 |
|---|---|---|
| `arbiter_node` | NPC `current_intent`、NPC 位置、`round_intent_ids` | 汇总非 chat 意图到 `npc_intents`，记录来源场景及本轮活动；合法 chat 留待下轮。 |
| `contest_node` | NPC 意图、玩家输入、场景物品和在场者 | 仲裁同一物品的争抢；移除失败方的冲突意图，写记忆和争抢记录。 |
| `scene_transfer_node` | move 意图、场景门禁、钥匙/生物凭证 | 统一判定目标场景门禁，记录本轮已打开的场景。 |
| `npc_move_node` | 通过仲裁的 move 意图、场景与门禁结果 | 验证并更新 NPC 位置，写记忆、UI 事件和活动场景。 |
| `npc_item_node` | take/give/steal/sabotage 意图、`props`、玩家物品 | 更新物品归属和相关记忆/UI 事件。 |
| `npc_attire_node` | put_on/take_off 意图、NPC 当前 attire | 更新穿着并写交互/UI 事件。 |
| `social_intent_node` | 社交意图、`social_graph`、NPC 状态 | 更新关系/阵营/传闻，追加 `social_updates`，记录发起者记忆。 |
| `short_plan_node` | short_plan 意图、当前世界快照、当前时段、NPC 与物品 | 生成一个截止时段事件，保存至 `timed_events`，并写入发起者/执行者的 `short_term_plan`。 |
| `intent_merge_node` | 当前 `npc_intents` | 保存为 `last_npc_intents` 供旁观者筛选，清空当前批次；不修改世界实体。 |

### 阶段 2：旁观者

- `bystander_trigger` 在主动意图完成后，按本轮历史、动作、移动、物品争抢和 P2P transcript 确认发生活动的场景。
- 只唤醒在活动场景、尚未发言/行动且非私密动作发起者的 NPC；无旁观者时直接进入兜底阶段。
- `bystander_worker` 读取旁观 NPC 人设、场景活动、世界快照、`social_graph`、`world_tick` 等字段，按对应可见事件生成一个意图，不重复主动对话。
- `bystander_worker` 完成后回到同一套意图消费链；此轮消费完后转入兜底阶段。

### 阶段 3：全体 NPC 兜底

- `fallback_node` 遍历全体 NPC，跳过 `round_intent_ids` 中已产出意图的 NPC，以及已留存的 chat 意图。
- 尚未产生意图的 NPC 只生成一个意图标签；无法行动的状态输出 idle，其他按状态限制可选意图。
- 兜底意图回到同一套意图消费链；最终消费完成后进入时间事件结算。

## 四、时间事件结算

### 短期计划事件

- `short_plan_node` 使用意图发起时的 `time_phase`、时段白名单和每段 5 个世界回合的步长生成 `deadline_phase`。
- 截止时段必须在当前时段之后的白名单范围内；一个事件只保留一个截止时段，不再生成独立的 `at_phase` 和二级危机截止。
- 事件包含 `trigger.conditions`、`success.effects/outcome`、`failure.effects/outcome`、`scene`、`hint`、执行者和目标。
- `time_node` 不推进 `world_tick` 或 `time_phase`。它只比较当前 `time_phase` 与未处理事件的 `deadline_phase`：
  - 不相等：不触碰该事件。
  - 相等：读取结算时的完整世界快照；条件全部满足则执行 success，否则执行 failure。
  - 无论成功或失败，都记录到 `fired_time_events`、清除相关短期计划，并写世界记忆和全体 NPC 可知的事实。

### 回合收尾

```text
time_node → social_node → story_keeper → END
```

提示与结局判定是入口处分流的元操作，不执行意图消费、时钟推进或回合收尾。

## 五、状态字段边界

- **世界持久状态**：`task`、`style_profile`、真相/结局字段、`scenes`、`available_scenes`、`npcs`、`props`、玩家背包、`social_graph`。
- **时钟与计划**：`time_start`、`time_phase`、`world_tick`、`time_model_version`、`timed_events`、`fired_time_events`。
- **本轮输入/意图**：`user_msg`、`active_targets`、`player_intent`、`npc_intents`、`last_npc_intents`、`intent_phase`、`round_intent_ids`。
- **旁观与活动快照**：`round_history_start`、`round_npc_locations`、`round_activity_scenes`、`player_activity_scenes`、`p2p_scene_transcripts`、`contested_items`、`private_action_actors`、`bystander_triggered`、`bystander_observed_scene`（旁观者节点记录的“看到的场景”）。
- **输出/审计**：`history`、`ui_events`、`social_updates`、已处理社交更新、线索、NPC 记忆和世界记忆。

已移除无实际工作的 `sync_status`，以及重复定义的 `late_*` 消费节点和与三阶段流程冲突的 `fan_out_action`。原全局 `time_limit`、浮点 `time_progress`、动态 `time_step_delta`、`total_rounds` 与 `active_crisis` 不再参与新世界流程。
