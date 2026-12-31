# 任务、心跳与规划

`agent/task/`、`agent/heartbeat/`、`agent/planning/` 的现状说明。修改任务定义、调度节奏或目标
规划时按需阅读。

## 心跳引擎（HeartbeatEngine）

```text
tick() 单次心跳：
  1. 内置维护：日志合并 + 实体计数持久化 + 记忆健康检查 + 实体画像分析
     + 空闲自动折叠（连续 conversation_fold_idle_beats 个心跳无新消息
     且积压达到整理阈值时，后台折叠并预热。已绑定身份合用最近来信行号，
     每个来源保留独立水位。窗口为 M、保留原文 x 条时，活跃期在 M+x 条触发，
     空闲和主动整理从 max(M−x, x+1) 条触发。空闲扫描在数据库操作之间让路，
     生成前与提交时重新核对来信）
     + 目标停滞概况（updated_at ≥7 天未更新的活跃目标一行事实，呈现给 AI
     决策续期/删除——目标规划适应长期工作，系统不做基于时间的自动清理）
     + cognee 压缩/空会话清扫等按期触发的维护项
  2. 遍历 task_schedules，递增 beat_count
  3. 选取等待最久的到期任务 → TaskExecutor.run() → 结果记入心跳日志
  4. 持久化计数器到 config/heartbeat.json
```

- **心跳间隔单一真源 = `mind.heartbeat_interval`**（mind/core 配置组）：`assistant._heartbeat_loop`
  实际按其休眠，且 sleep 可被 ConfigManager 变更监听唤醒——间隔热更后立即按新值重排休眠。
  heartbeat.json 不存间隔副本（双源写读分离曾是「配置改了不生效 + 两处显示分裂」的根因）；
  引擎态势文案/调度节奏折算/scheduled 跨午夜窗口与 Web 心跳页展示统一读
  `heartbeat/config.current_interval_seconds()`。Web 保存间隔使用与 `PUT /api/config/meta` 相同的类型转换与下限（60s）。
  仅改间隔时写 Mind 文件。同时修改间隔和调度时，先在 heartbeat.json 暂存候选配置，
  再以 Mind 文件的原子替换提交修订。进程中断后按持久化修订恢复对应的调度和计数。
  已保存但引擎应用失败时，调用 `POST /api/config/heartbeat/reload` 单独重试应用。
- **任务过期生命周期**（tick 维护段两级处理）：`_disable_expired_tasks` 过期即停（enabled=false
  写回 + 摘除调度；手动禁用先于过期的存量同样摘除——过期调度必然失效；定义文件保留供改期恢复）→
  `_delete_expired_tasks` 宽限期届满整体删除（定义文件+调度+执行历史+交接）。宽限期
  `task_expired_delete_grace_seconds`（默认 3 天、0=过期即删）、主开关 `task_expired_delete_enabled`，
  均在 heartbeat/maintenance 组
- **scheduled 槽位去重以执行历史为唯一事实源**：调度配置只存定义与节拍计数，不记 last_run 标记——
  `task_history.get_last_settled_runs()`（终态即原子落盘，success/no_output/incomplete 计入、error 保留重试）给出
  各任务最近一次已结算尝试的时间戳。历史无法读取或提交时，定时槽等到下一拍重新核验。
  未写入的终态在当前进程内按原保留上限暂存，恢复后按记录 ID 补写，执行事件的
  `history_persisted` 表示此次写入结果。进程退出后仅已落盘的记录可以恢复。
  判定采用 occurrence 锚点语义：每个调度时刻取最近一个已到期 occurrence 与上次执行
  时间戳比较——多时刻槽位逐点独立（09:00 跑过不抑制 21:30）、停机只补最近一次不枚举积压、
  跨午夜补跑不吞今日正当槽位。连续失败达上限的定时任务经 `_task_giveup_dates` 台账当日放弃、
  跨日自动恢复；`HeartbeatConfig.set_schedule` 重绑时继承同名条目 beat_count（定义调整不抹进度），
  tick 收尾按任务名现取条目复位计数；无调度任务的失败/放弃台账随 `_prune_stale_runtime_state`
  对账清理。任务文件消失的孤儿调度、执行历史与交接文件随引擎构造与 reload 对账清理
  （`_prune_orphan_schedules` / `_prune_orphan_task_artifacts`；目录不可枚举的异常态跳过对账防误清）
- **完成事实与重试**：`TaskResult.completion_ready` 只接受明确完成。轮次耗尽、取消、未知终态及
  工具调用后的异常记为 `incomplete`，保留进展并提示核验，不当作完成记忆写入，也不自动重放同一
  调度槽位。计数型任务取消后复位当前配置中的节拍，等待下一周期；执行前失败保留原有重试。
  只有工具回执而无总结时，按本次执行的原始回执结算。执行循环按调用顺序累计数量、未决任务编号
  和未确认状态，结束时只交接数量与结论。历史压缩、展示裁剪和继承的旧对话不参与本轮结算。
  仅返回消息链的执行方按各轮调用配对核对。投递未确认、等待未完成或任务失败均记为
  `incomplete`。同一任务后续明确成功且通过验收，可消解之前的等待超时、中断和提醒。
  其他任务完成、投递受理或缺少配对的回执不能证明成功。其余情况中性报告回执数量。
- **任务总结出口**：任务以最终正文提交内部结果，可与 `end_reply` 同轮提交；
  `log_to_heartbeat` 负责工作日志，`end_reply.reason` 负责结束备注，二者不替代任务产出。
  任务调用复用 `reflect(require_output=True)`；缺少正文时只在原预算内补交一次总结，
  此轮禁止执行工具，不重做操作。固定指令随任务消息冻结，补交提示只追加工具链尾部，
  不更换工具 schema 或改写稳定前缀。中断、预算耗尽与未知结果仍按未完成处理。
- **主 Driver 单航班执行**：tick 维护、到期任务、元决策周期与用户回复全部经
  `mind.driver`（`agent/mind/driver.py`）的常驻 worker 串行执行——同一时刻至多一个
  顶层思维工作；调用方（定时器/Web 手动/事件钩子/AI 工具）只做受理登记并立即返回，
  忙碌期间的唤醒被锁存、当前工作结束后继续 drain。`is_reply` 为真时 tick 仍只做维护
  与提醒、不启动新任务（让路语义不变，只是执行统一串行延后）
- **维护分段**：调度计数与任务选择留在 `HeartbeatEngine`，内置维护顺序位于
  `heartbeat/maintenance.py`。Driver 在阶段完成后串行处理已受理的用户周期，再恢复维护；
  一个 tick 只递增一次计数，手动 tick 的全部等待者仍共享终态。处理过用户消息的心跳
  不再追加一次自主元决策。不会中断正在执行的工具或并行运行多个主 Mind。
  内部依赖取消只结束当前工作，worker 继续处理已受理的唤醒。关停时仍取消或收尾当前执行。
- **长任务中的来信**　主思维执行自主任务时，在每轮开始前记下最早尚未明确延后的私聊或群聊提及。
  本轮可以直接处理、选定会话或明确稍后处理。若本轮还要继续且没有选定会话，工具批次结束后
  重新核对原输入，仍在等待时串行进入一次正常回复，再从原工具链继续。已投递、已撤回和
  明确延后的输入不触发这次交接，模型在途时才收到的新消息留给下一轮。任务收束后由主队列接手。
  回复自行决定是否发送，不继承任务的产物登记。快照评审、子代理与普通会话不会自动抢占主思维。
- **定时自主决策独立节奏**：`mind/core.autonomous_decision_interval` 默认 3600 秒，
  Driver 从创建时开始用单调时钟计时；心跳维护结束、没有用户周期需要让路且间隔到期，
  才认领并执行一次自主元决策。错过多个周期只执行一次，不补跑积压；配置热更在下个心跳
  按新间隔判断。决策失败也消费本次定时机会，已有待办继续沿用原异常恢复链路。
  `heartbeat_interval` 仍控制维护、到期任务检查和 heartbeat/idle 拍数；用户消息、后台
  通知与显式任务不受自主决策间隔限制，定时及空闲任务也不借此降频。
- **维护让路与续跑**　`MaintenanceWindow` 一次只持有一项独立维护工作。自动捕获、日期便签
  归档、画像与关系分析共用来信唤醒和取消回收。主 worker 串行处理来信，维护在无锁边界等候，
  关停会回收当前维护和等待任务。普通任务、反思和会话切换仍由主思维决定与执行。
  捕获材料经只读 `CaptureSource` 在组合根注入，记忆层不查找运行时或调度器。来信处理
  无需等待捕获模型返回。当前捕获步骤可提交，随后释放会话锁、等待回复结束，恢复时重读检查点，
  已提交内容依靠出处键去重。前台压缩遇到同一会话仍在捕获时跳过可选刷新，不重复排队。
  其他维护、到期任务与回复仍按原先次序调度。关停收束捕获任务，不推进未完成批次的消息游标。
- **画像与关系**　`agent/heartbeat/analysis.py` 分阶段使用 `memory_light_model`，每个阶段只提交
  一份材料，不带会话提示、工具或通知。`heartbeat_analysis_reasoning_effort` 默认 `low`，
  留空沿用记忆轻量任务的思考配置。工作台分别显示材料条数、画像提交状态、关系候选和
  通过原文核验的数量。分析未提交时沿用有限次重排。关系失败保留已提交画像，记录失败阶段。
- **手动 tick 合并**：`MindDriver.submit_tick()` 在手动 tick 排队或执行期间收到的请求共用
  一次 `engine.tick()` 的结果或异常，不额外递增节拍或执行到期任务；单个等待者取消不影响
  其他等待者，关停取消全部等待者。该批次结束后再次提交才执行下一次手动 tick
- **心跳忙碌延后**　主 Driver 忙时延后一次 `heartbeat_busy_defer_seconds`（默认 60 秒）再受理。
  消息周期通常优先。具名任务、手动 tick 或心跳受理后等待超过同一宽限期，下一次选择时优先执行
  其中等待最久的一项。若消息周期有待处理的私聊或群聊点名，后台每完成一项就先处理一次消息周期，
  不让积压任务连续占用主线程。已开始的工作仍串行收尾。
- **到期顺序**　每拍最多运行一个任务。按拍调度使用超期拍数，定时任务记录本次进程内首次符合条件的拍次。
  同拍到期按配置顺序选择。没有普通到期任务时再检查 idle 条件。AI 可用 `list_tasks` 查看超期拍数。
- **同任务排队去重**：引擎 `_task_inflight` 集合（asyncio 单线程 check-then-set 无竞态）——
  `claim_task` 在排队前认领（queued 与 running 共用同一集合），tick 选 task 时跳过 inflight
  名称，手动连点/Web trigger/AI 触发/事件触发/tick 五路径共用；关停时未开始的认领随
  `MindDriver.close()` 释放。出队后 `run_claimed_task` 重新读取最新任务定义；已删除或禁用的
  任务直接跳过，不进入执行器。完成、跳过、异常或取消都释放认领，之后重新启用可再次受理
- **心跳态势注入**（`_write_heartbeat_status` + 便签受管区块 AUTO:heartbeat-status，heartbeat 层）：
  AI 自我感知通道——心跳节奏、任务规模（**计数级**，具体内容经 list_tasks/task_history 按需取）、
  每条调度的节奏折算与最近一次执行、最近失败任务告警行。写入仅在内容变化时落盘（任务未执行期间
  字节冻结），刻意不含 total_ticks/beat_count 逐拍计数；任务/调度 CRUD 经 engine.reload() 即时刷新；
  lean 任务上下文不注入

## 触发模式

heartbeat（每 N 次心跳）/ scheduled（每天指定时间）/ idle / manual（仅手动）+ **事件触发**
（trigger_event 字段，经 LLM 钩子面注册 `task_event:<name>` 钩子，钩子经
`engine.submit_task` 提交主 Driver 并等待终态；与时间调度正交——时间调度管
「何时跑」，事件触发管「发生了什么之后跑」；不进 heartbeat.json 调度；详见
[思维分册·LLM 钩子面](mind-architecture.md)）。

**idle 空闲调度**：计数维度是「距上次思考的连续空闲心跳数」——`mind.last_activity_ts` 锚点
（`reply()`/`reflect()` 入口刷新，覆盖对话/任务/子代理/反思，含 idle 任务自身；心跳元决策的
LLM 调用不经 reflect 故不计）。本 tick 无确定性到期任务时才评估触发，空闲窗口让位给
scheduled/heartbeat。写入侧 `validate_schedules` 强校验全局仅一条 idle，AI/Web 双路径同规则。

**按需自我反思**：`self_reflection` 支持 manual 或 idle 调度。空闲调度沿用全局仅一条的校验，
到期后复用任务认领、冷却和执行历史；自主决策选择 REFLECT 时，
在当前主 Driver 内联执行该任务，避免把任务提交回同一 Driver 后自等待。原因经
`TaskExecutor.run(extra_note=...)` 尾部追加，历史标记为 `autonomous`。旧自动调度在加载时
将 heartbeat/scheduled 转换为 manual，保留任务定义、历史及调度中指定的模型和思考等级；
idle 模式及其空闲计数原样保留，仍可显式手动触发。任务定义须存在于 `config/tasks/`。
`agent/task/reflection.py` 统一身份与冷却策略：所有入口在认领时检查该任务的真实执行历史，
普通任务、子代理和钩子的 `mind.reflect()` 不计作自我反思。失败或取消尝试也进入冷却；
已持久化的历史跨重启生效。同批多个 REFLECT 只执行一次。
自主决策只因新证据或待总结的经历选择反思，不因启动或经过一小时强制反思。

## 任务系统（agent/task/）

- **模型**（`model.py`）：TaskDefinition / TaskResult；任务产出允许的记忆类型集合单点定义
  （`TASK_MEMORY_TYPES`：reflection/semantic/episodic），from_dict 与 create/update_task 校验同源，
  非法值抛错显式暴露（不静默钳制）
- **任务身份**　`files.py` 统一定位和原子写入。AI 工具、Web 与注册表递归读取 `config/tasks/`，
  排除 `*.handoff.json`。名称在所有文件夹内唯一，移动文件夹不改变调度和历史归属。
  旧目录存在同名定义时保留文件、历史与调度配置，暂停该名称的执行并记录冲突路径。
  核实内容并移除多余定义或改名后重新加载。
- **执行器**（`executor.py`）：LLM 调用 + 结果存储；`task_lean_context` 精简上下文（人设+工具+
  永久记忆+任务指令，环境便签/召回/状态由任务按规则经工具取回——任务间共享稳定前缀、每轮
  prompt 更小）。最后一条任务消息先给版本信息、正文和执行规则，再附本次执行时间、上次交接与
  `extra_note`；同版本的固定任务段可跨次复用。任务已知会用的方法可在原有 `tool_tags` 中追加
  `tool:<精确方法名>`，首轮即按门控提供原生参数。例如 `["heartbeat", "tool:bilibili_user_videos"]`。
- **执行历史**（`history.py`）：每任务保留最近 N 条（开始时间/耗时/状态/触发来源/产出摘要），
  `<data_dir>/task_history.json`，executor 各终态唯一写入方；Web 任务列表 last_run 与 AI
  list_tasks/task_history 只读消费；任务删除时清理。也是 scheduled 去重的事实源（见上）
- **长任务交接**（`handoff.py`）：任务定义 `handoff: true` 时输出末尾 `# HANDOFF` 块持久化，
  下次运行注入（确定性接力）
- **工具面**（`tools.py`）：create_task / update_task / delete_task / set_task_schedule，
  与 Web 管理面同路径热重载

## 规划系统（agent/planning/）

- **统一写入契约**：工具与 Web 共用 `goals.py`，返回目标 `version` 与步骤 `step_id`。
  更新必须携带读取版本 `expected_version`，过期写入不落库（Web 409）。工具只结案时传
  `goal_id`、`expected_version` 和 `goal_status`。步骤状态和备注使用稳定 ID 或唯一完整
  `step_name` 定位，数字索引只作附加校验。历史 `step` 正文只读
  归一为 `content`，旧步骤 ID 稳定派生，首次变更时保存；前端提交完整步骤保留 ID、正文和备注。
  `note_mode=append` 可追加证据。状态和步骤事件只在提交成功后发布。
  活动列表及态势先筛选状态再限制展示，工具分页通过 `next_offset` 继续，不受历史条目数量遮挡。
  选择目标时用 `list_goals(view="index")` 查看 ID、版本、各状态步骤数及进行中的步骤。
  标准工具目录首轮同时提供 `get_goal` 和 `update_goal`。已知 ID 时可直接读全文和版本，
  只有完整标题时用 `list_goals(title=标题)` 读取匹配目标的全文。
  同名目标均保留，分页偏移应用于筛选之后。省略视图时仍返回完整记录。

- **归档可见性与清理留痕**：`get_goal` 可直接查看历史归档目标；`list_goals` 和 Web
  `GET /memory/goals` 通过 `include_archived=true` 显式纳入归档并标注时间与原因。
  归档目标不进入活动态势，更新/删除须先恢复，不因查询自动激活。记忆侧保护活动规划载体及其
  goal 标签关联材料，详见[记忆分册](memory-system.md)。
  最后一次步骤/备注更新、版本校验、归档与审计在同一事务提交。归档原因为
  `all_steps_completed`、`explicit_completed` 或 `explicit_cancelled`；审计另记触发者。
  规划归档持续保留。用 `get_goal(goal_id)` 取回完整记录和 `memory_id`，用
  `restore_memory(memory_id)` 恢复到活动库，再按当前版本设置 `goal_status=active` 继续推进。
  Web 目标页的「全部」可查看归档原因和原步骤。「取回归档」按所见版本恢复记录，
  「恢复进行」将取回的目标重新设为进行中。
  显式 `delete_goal` 携带调用方所见的 `expected_version`。目标页和长期记忆页对目标的单条删除
  通过查询参数传入版本。缺版本返回 428，版本冲突返回 409，重读后再决策。删除审计保留期内可按目标 ID 查询去向。
- 更新单步只改变该步骤的状态或备注。非循环目标至少有一个步骤且所有步骤均为
  `completed` 时自动归档；含 `skipped` 的目标由调用方显式决定是否完成。
  会话结束或中断保留未完成计划，按原 ID 续办。显式取消会保存每一步的实际状态。
  循环目标沿用周期语义，显式完成后步骤重置为 pending，目标进入下一周期。
- **规划态势轮内注入**（`agent/planning/situation.py`，provider `plan_ops`，priority 30）。
  当前会话计划与本轮问题匹配的目标优先展示步骤与相关备注。其他可见目标仅展示 ID、
  标题和进度，完整描述与备注经 `get_goal` 读取。
  `plan_ops` 声明 `accepts_focus`，本轮并入的用户补充可以直接更新计划选择。跨会话通知不改变匹配问题。
  全部规划写路径变更后调 `situation.invalidate()`，快照按版本失配（+60s 再同步窗口兜底）单飞重建，
  稳态渲染零 I/O；reflect 前缀 scope（任务/子代理）不注入保持 lean 语义；配置
  `goals_inject_enabled`（planning/core 组），group=planning 随工具组启停联动
- **规划条目不投影 cognee**：goal upsert 不入队（见[记忆分册](memory-system.md)），原生检索
  已覆盖召回
