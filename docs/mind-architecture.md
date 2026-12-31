# 思维系统架构

面向维护者的现状说明，按当前源码组织。代码和测试是最终依据；修改思维链路时，先确认本文涉及的
边界是否仍然成立。

## 一、从消息到自主周期

```text
频道/服务消息
  → Prefrontal Cortex（PFC，待处理消息与一般任务队列）
  → Mind.execute_mind()
  → cycle：廉价检查 / 态势收集 / 元决策
  → decisions：REPLY、REFLECT、PLAN、TASK、TOOL_ACTION 等
  → reply 或后台任务
```

`Mind` 持有思维运行态并提供执行入口，服务装配集中在运行时组合根：

| 组件 | 责任 | 入口 |
|---|---|---|
| `agent/runtime/factory.py` | 加载人设；创建共享服务、注入上下文视图、装配后台协作者后返回宿主 | `load_persona()` / `create_mind()` |
| `agent/mind/mind.py` | 持有会话状态、锁和中断信号，提供周期、回复和反思入口 | `Mind.execute_mind()`、`Mind.reply()`、`Mind.reflect()` |
| `agent/mind/tools/core.py` | 核心工具声明与注册、反思工具权限策略 | `register_core_tools()`、`build_reflect_blocklist()` |
| `agent/mind/cycle.py` | 按待办快照选择会话、收集态势、请求元决策并串行执行，周期由 MindDriver 持有 | `run_cycle()` |
| `agent/mind/prefrontal_cortex.py` | 待办消息、短期状态、通知落库与队列路由；runtime 与 Mind 共用 `pfc` 实例 | `PrefrontalCortex` |
| `agent/mind/background/` | 后台任务登记、操作证据、完成通知路由与动态摘要 | `tasks.py` / `evidence.py` / `routing.py` / `context.py` |
| `agent/mind/tool_assembly.py` | 工具发现、激活、目录顺序与空闲清理 | `ToolAssembly` |
| `agent/mind/decisions.py` | 把结构化决策分发到回复、反思、计划和任务执行器 | 决策执行函数 |
| `agent/mind/execution/` | 多轮执行、消息并入、工具调用和收束；由 Mind 的回复、反思入口调用 | `reply.reply_entry()`、`reflect.reflect_entry()`、`loop.think_loop()` |
| `agent/mind/recall/` | 首轮并发取数、对话增量召回、关联对象识别 | `coordinator.prepare_recollection()`、`refresh.DialogueRecollection` |
| `agent/mind/llm_invoker.py` | 模型预算读取、统一发送、重试、回退、流式聚合与摘要 | `ModelInvoker` |
| `agent/context/` | 提示词、分层缓存、动态呈现、环境快照及发送规整 | `ContextAssembly`、`ContextPreparation` |

Mind 原生方法负责消息接收、周期、回复与反思的生命周期；上下文准备入口的观测由 `agent.context.observation`
装饰器负责。运行时工厂按方法加载依赖，单独加载人设不初始化思维与工具模块。内部阶段直接调用所属模块的函数，
不把模块函数重新绑定到宿主。`create_mind()` 注入配置提供器持有的 `MindConfig`，执行阶段直接读取
`mind.config`；保存与重载原位更新同一对象，无需重建 Mind。共享配置契约位于 `agent/config.py`，
上下文等模块可直接使用，不经 Mind 中转。消息归属由消息对象的 scope 属性提供。
工具执行模块直接调用 `EntityRegistry.execute_tool_call()`；Mind 不持有或转发固定的注册表执行器。
工具结果管线只接收模型窗口与守卫，不依赖 Mind。包入口不预加载思维宿主，
各模块直接导入实际定义，避免导入叶子组件时连带初始化执行管线。
`runtime.pfc`、`mind.pfc` 与上下文只读视图指向同一实例，外部服务直接访问 `runtime.pfc`；
PFC 实现保留在思维数据层，不反向依赖运行时。会话绑定与收尾只接收工具装配器，
入队规则只接收消息和反思状态，崩溃恢复只接收存储路由，不为这些操作传递完整 Mind。
`AgentRuntime.llm` 是当前主模型的唯一可替换引用；Mind 与 `ModelInvoker` 通过注入的 `ModelRuntime`
接口实时读取，不各自保存客户端。运行时先初始化模型状态，再装配 Mind 等服务，全部就绪后才发布。
模型管理层保留名称解析、启停校验、持久化与候选回退，切换后直接更新 `runtime.llm`。
`ModelInvoker` 自己持有临时参数 `session_params`。
参数由模型控制工具经 SDK 修改，覆盖调用选项，流式与非流式共用；作用范围为当前运行时，不按频道隔离。
模型元数据复用模型库缓存，
思维层不重复缓存预算，模型切换和参数修改后直接读取当前值；
压缩器只通过 `CompressionHost` 接口使用该协作者，不依赖 Mind。事件名称、载荷与消息装配顺序由原有链路保持。
技能库、插件注册表由 `create_mind` 注入共享实例，Mind 不创建上下文所需的单例，也不代理上下文格式化。
技能库、匹配器、策展器由 `runtime.skills` 持有；首轮与增量召回复用 `Recollection` 中注入的同一组服务，
不依赖完整 Mind。`Recollection.collect()` 保持查询向量共享、计划就绪等待、并发读取与取消收束的顺序。
记忆与技能管理服务直接使用 Runtime 的共享资源，不经 Mind 取数；心跳维护和任务落库通过
`MemoryHost` 接收存储与 Embedding，自动捕获同样使用该接口，不访问思维状态。
子代理管理器由 `runtime.delegation_manager` 持有，工作流直接接收管理器与后台任务注册表。
Mind 保留实际参与思考的模型调用器、压缩器、推送中枢和心跳引擎：轮内推送消费及水位、
自主周期心跳调度仍在原执行位置，不用转发属性或回调包装替代直接调用。
系统按对话匹配候选，AI 用 `get_skill` 读取正文；评审器由组合根注册到钩子宿主。
后台任务注册表与推送中枢由 `create_mind()` 绑定当前事件循环并接入通知回调，Mind 仅持有执行入口。
模型调用器同样由工厂装配；无状态媒体转换直接调用执行模块函数，不在 Mind 上登记实例。
会话读写与内部上下文追加统一经 `ConversationData`，Mind 不转发存储接口。
推送中枢只依赖 `PrefrontalCortex` 与唤醒回调；通知落库、失败退化、入队与预览更新时间由 PFC 统一处理。
关停由 `Lifecycle` 先关闭后台任务服务，再收束已受理推送，最后释放存储。
`ToolAssembly` 持有延迟清理标志，等待所有回复退出再清理；`MindDriver` 关停时停止受理、
释放未开始的任务认领，并与 `InterruptRegistry.quiesce()` 共用协作中断；注册表先等待执行记录落盘，主 worker 再完成检查点清理。两者均以关键清理屏障保护底层存储；非会话等待可以直接取消。实体维护存储直接注入心跳引擎。
观测服务直接读取各组件的快照，Web 使用 `/api/status/thinking`，不为状态查询装配或激活工具。
对话折叠的预热回调在运行时接线处绑定，调用时读取当前模型与预算，再进入上下文预热模块。
核心将聊天正文作为对话材料交给 AI 理解，不按固定话语中断执行或自动登记话题禁令。
中断由 Web 控制、频道显式命令或内部调用通过 `Mind.interrupt(scope)` 发起；频道自身的命令解析由频道负责。
回复和隔离反思在 `InterruptRegistry.execution` 中绑定运行标识与实际 scope，退出即释放。
Web 停止按运行时标识定位，不依赖有界展示记录；继续仅沿用原 Web 会话的续接规则。
手动停止/重启与 AI 重启均经宿主 `on_quiesce` 中断全部在途 scope；关停后新建的执行信号也保持停止，不能重新进入 LLM。工具批落链后先消费中断，再考虑恢复判断、end_reply 或后续会话，已停止的等待点不得启动新副作用。
同步工具的线程不能通过取消协程终止；协作中断会等待线程退出，再释放执行与存储。普通工具超时仍按原有结果未知语义处理，不将取消等同于副作用回滚。
压缩锁等待、压缩前沉淀和摘要生成参与协作中断，动态上下文采集仍在原任务中执行，保留投递水位的 ContextVar 归属。
工作流引擎由 `AgentRuntime` 持有，记忆自动捕获管线由运行时创建并直接施绑到所属模块端口；
这两类服务不通过 Mind 中转。Mind 保留思考阶段、会话并发控制及执行所需协作者。
频道活动快照归 PFC，接收消息写入历史后更新。跨频道召回和会话工具共用
`channel_activity.py` 的活动窗口，撤回和过期同时移除对应的子会话索引。
历史候选在身份查询后选取，先按最新来信里点名的会话、发言人和话题定位，省略指代时参考
已有对话，按关联身份与最近活动补足 5 个。短句有来源线索时也可进入同一轮相关性判断。
判断通过后检索可见原文，向量缺失或无命中时在同一来源限量回查关键词或已定位的历史行。
预览不代替原件，自动检索跳过被编辑或撤回的旧版本，主动按消息 ID 核查仍保留经过。
检索合并与通知组装前复核来源会话策略，实时消息筛选、动态层位置及当前频道的切换规则保持独立。
`register_core_tools()` 先加载工具声明再激活分组；子代理工具由 `create_mind()` 装配，
bootstrap 不重复维护这些声明的导入清单。

- **入站边界**　只对未提交的消息写入退避重试一次。重复投递和仅记录的消息不唤醒主循环。
  PFC 登记消息和媒体、扫描工具标签后即通知 Driver，画像计数在通知之后执行。群与用户身份按需
  独立加载，画像读取失败不会重放已入库来信。首次用户建档与周期分析进入同一后台队列，
  由心跳处理，完成画像计数不会额外唤醒主思维。
- **主思维单航班**（`agent/mind/driver.py`）：消息周期、心跳 tick、手动任务与元决策全部由
  MindDriver 的唯一常驻 worker 串行执行——多频道多用户共享同一份 PFC 态势与这一个 worker，
  同一时刻至多一个顶层思维工作在跑。受理（`request_cycle` / `submit_tick` / `submit_task`）
  只登记并唤醒，忙碌期间的唤醒被锁存、工作结束后继续 drain；延迟续轮经统一计时器管理，
  即时唤醒取代延迟唤醒。没有待处理消息或通用任务的普通周期直接结束。
- **周期异常恢复**　Driver 在消息或心跳主工作异常后检查 PFC，仍有消息或通用待办时，
  经 `Mind._schedule_next_cycle(backoff=True)` 登记普通续轮，重新收集态势，不重放整批旧决策或
  心跳维护。与正常续轮共用重试计数和计时器，基数 `auto_cycle_base_delay` 默认 0.5s、下限
  0.1s，指数退避封顶 8s；异常恢复即使有用户消息也退避。连续无进展最多自动续轮 5 次，
  达限后记录错误、保留待办，等待新输入或显式调度。无待办或取消时不自动重试，
  关停取消延迟唤醒；新外部消息和实际执行成功重置计数，空转和无效回复目标不算成功
- 后台的无工具提取可以与主 worker 等待的用户周期重叠。它只消费冻结材料，在阶段边界交接，
  不接收来信或指挥其他任务。子代理、LLM 钩子、工作流 ask、Minecraft 自主轮次及单个思维循环
  内部的只读工具并发保留各自的隔离执行方式。
- 未结算的私聊和群聊点名直接进入 `REPLY`。后来的闲聊或通知只更新会话预览，不覆盖定向来信。
  排队顺序和跨会话等待提示以最早未处理的定向来信入队为准，诊断从本进程最早收到的定向来信计时，
  关联最新定向来信的消息 ID。部分确认后按剩余输入重建。
- **会话接力**　`enqueue_reply` 和 `queue_notification` 显式登记接力。定时回复、后台任务结果和
  投递异常等已有目标的事实在定向来信之后进入原会话。同一会话的多条事实与新来信一起处理，
  是否发消息、继续行动或结束由该会话决定。平台的 `system` 类别和正文不授予接力身份。
  其他消息在没有通用任务和活跃目标时也可直接进入回复。
- **决策让路**　收集目标、召回和元决策（含重试）共享一个只读准备阶段。此时到达的私聊或
  群聊点名使旧快照失效。原 worker 等待准备工作退出后重新取队列，派发首个动作前再次核对。
  普通群聊、平台事件和后台通知不会打断准备。已开始的操作按原流程收尾，多条接力之间若仍有
  定向来信则先处理来信。已开始且持有通用待办确认键的批次仍按整批结算。
- 非心跳消息周期抑制 `TOOL_ACTION`，用户指令由 `REPLY` 工具循环执行。若发生抑制，因决策与
  通用待办没有逐项绑定，本轮不确认消费通用待办；原待办保留在 PFC，由现有续轮重新决策。
  直接回复和会话接力的快照均不携带通用待办。普通批次全部成功且未让路时，仅按本次快照的键确认待办。
- 心跳周期的决策在决策边界向用户消息让路：执行中到达待回复消息时，剩余自主决策延后到
  后续周期（基于新态势重新决策），不做思维中途强行取消
- 元决策 decide 的 target 是 LLM 自由文本，一律经 `decisions.normalize_target_scope`
  规范化后才可用（规范 scope 直接采信；裸 id/旧格式按 PFC 的 `known_scopes()` 唯一解析回填；
  无匹配或歧义时丢弃该决策、PROACTIVE 放弃告警）。`cover_pending_replies` 按态势中的真实待办
  去重并补齐 REPLY。执行时目标已失效只返回失败，不改为消费另一会话；无目标的顺序消费仍经
  `pop_next_reply_target`。畸形 target 不生成影子会话，不触发无进展的即时续轮
- tool_action 的 target 是显式通知的目标提示，不是普通正文的默认收件人。反思正文始终内部可见；
  需要通知时由 `send_message` 投递并核对回执，例行核对无需发消息。
- **后台通知**（`agent/mind/background/routing.py`）：轮外完成与进度事实写入所属会话历史后
  入队并尝试唤醒主模型，由主模型决定继续、重试、回复或结束；不按连续唤醒次数截断，
  不要求新的用户输入，也不增加独立判断调用。后台事件唤醒与定时心跳独立，心跳间隔只控制定时思考

## 二、回复与工具循环

`max_tool_iterations` 默认 `0`，表示不设轮次上限；只有配置正数才按轮次预算结束。
未指定 `max_iterations` 的内部反思沿用该配置；无上限时动态状态不注入剩余轮次或收尾提醒。
用户中断、正常收束、错误恢复与工具循环守卫仍按各自契约处理。
触及显式上限时终态为 `budget_exhausted`，`activity_finished.limit` 携带实际轮次与约束配置键；
观测数据不进入模型上下文。工作区据此提示任务可能未完成，并复用公共配置导航定位实际限制来源。

`Mind.reply()` 经 `execution/reply.py` 进入 `execution/loop.py`。一次回复通常重复以下步骤，直到模型给出
结束请求或达到停止条件；正文自身不代表已回复：

1. 从当前 scope 取得上下文和可用工具
2. 调用统一 LLM 入口，保留必要的工具调用和 reasoning 字段
3. 执行工具并把结构化结果加入当前轮的工具链
4. 经过结果预算、错误分类、重试和循环守卫后决定继续、重试或停止
5. 完成回复，写入消息历史并释放本轮动态工具状态

`execution/state.py` 定义会话容器 `ExecutionContext`、轮次状态 `RoundState` 与阶段结果
`RoundOutcome`。`loop` 只编排阶段：中断检查、工具目录刷新、`round_context` 准备、`model` 调用、
输出恢复与安全检查，再分发到 `text_round` / `tool_round` / `completion`。
`tool_execution` 负责批次权限、并发和中断，`result_pipeline` 负责回执处理，`reply_delivery` 负责投递事实。
工具调用 ID 只在一次模型响应内配对。`agent/context/tool_pairing.py` 为发送、压缩和工作回执提供
同批结果，允许后续响应复用原始 ID。执行步骤用 `core.activity.tool_step_id` 区分轮次，
工具开始和结束事件携带同一个 `iteration`，迟到的回执仍归发起轮次。
主回复的串行工具在审批放行后先提交派发记录，取得行号后执行，回执更新同一行。
恢复时需核对仅有派发意图或受理回执的操作。初始历史与轮内并入均以会话行号绑定入站图片，
只取当前快照范围内的附件。

压缩结束后先并入当前会话的来信、推送和转向指令，再按最新用户问题触发补充召回和动态采集。
采集期间如有新消息，再检查一次本会话水位。问题变化时，在同一截止时间内仅重采声明
`accepts_focus` 的提供者，其他提供者复用本批次、同一会话和同一注册实例的快照。
技能按更新后的对话与提供者内容匹配。跨会话通知保持独立，不能改变当前问题的归属。
最终仍按 `base_messages + tool_chain + providers + exec_context` 排列。

私聊与显式定向的聊天消息直接进入回复；无关目标、画像和通用任务保留待办，不为同一请求先跑
元决策再重复召回。平台通知仍经过原有决策入口。主 Mind 继续串行，运行中的工具和任务不被
强行打断。心跳 tick 完成时若已有用户周期排队，先处理用户消息，不再追加一轮自主模型决策。
模型返回、工具派发和正文审核后共享同一输入核验。当前会话已入库且尚未合并的私聊或点名、
已读原话的编辑与撤回都会让旧决策失效。已经发出的操作照实结算，尚未开始的操作返回
`INPUT_REVISED`，下一轮由同一个 Mind 结合新原话和回执决定后续动作。其他会话和普通群聊
不触发这次重判，系统不按关键词推断是否要取消。
未派发的操作保留工具调用配对，回执为 `outcome=deferred`。执行诊断、工作区、摘要和技能评审
将其与失败分开，暂缓等待不会取消已受理的后台任务。已并入原文的定向来信从接收时计时，
在下一次模型请求的动态区呈现等待时长。确认投递后停止计时，普通群消息和恢复任务不计入。
是否先反馈、继续执行或切换会话由主 Mind 决定。
PFC 读取画像分析对象时保留队列占位，读取成功才移除持久化待办。读取抛错或被取消时，
原条目回到队尾，避免丢失或长期阻塞其他对象。

自动召回由 `memory/recall` 的分级设置控制。未被消息、SDK 或频道显式覆盖的 deep 默认策略，
经一次有界的 Jev 原生批量判断，复用已有摘要与对话评估背景充分性、历史事实与历史关联需求，
选择 off、fast 或 deep；只有背景充分且各项判断有效、高置信时才降低
强度，超时、不可用和不确定均保留 deep。检索器不按客套词表、短句长度或时间词决定语义意图。
降低强度后在动态区明确说明检索范围，主模型仍可按需调用 recall；固定纪律、主标签索引和永久
记忆沿用原契约。时间意图由检索规划给出，评分层只执行加权。

分级、查询向量、多路召回、跨会话和技能补充向量共享首轮可选准备截止时间；关联扩展和重排
使用同一剩余预算，到期保留已有证据，技能保留关键词结果。Cognee 写入或恢复期间交互检索返回
忙碌状态，保留原生结果，不等待构图锁。读取超时后的进程回收由客户端持有任务，继续持锁直到
回收结束；客户端关闭统一回收这些任务。该收尾不阻塞主回复，也不允许下一次索引操作提前进入。
配置校验等管理读取仍等待原有索引锁，不把正常维护窗口报告为配置失败。

一次性最终答复允许同批按顺序调用 send_message 与 end_reply，减少仅为结束而增加的模型轮次。
执行器等待本批工具完成并核对各发送的明确送达回执；失败、未知或缺失回执不接受同批收束，
让模型依据原回执恢复，禁止盲目重发。单独调用 end_reply 可以终止处理，但不能把当前会话
未解决的投递失败或未知结果改成成功。`ReplyProgress` 区分进度消息和最终发送，
后续已确认的答复可以消除之前的失败。连续两次空输出且尚无答复时，用户触发的回复按失败处理。
主动静默、跨会话投递和异步终态交接仍各自独立。

消息受理不等待主思维完成：先写会话历史和 PFC，再锁存 Driver 唤醒。当前会话的新消息在下一次
模型调用前按水位完整并入，不按条数或字符数将已到达消息分摊到未来轮次；
快照形成之后到达的消息保留待办，在下一次模型调用前并入，在途模型请求不修改。自主工作结束后 Driver
继续串行处理队列。`AgentAssistant` 只登记受理与唤醒，不自动发送“正在思考”等排队提示。
同一会话以最新事件更新预览，思考和召回设置取自最新未读聊天。系统通知、平台事件不覆盖这些设置。
已读聊天的设置不会传给仍在排队的后续通知。主动联系通过会话检查后才认领待办，
与普通回复共用 `execution.reply.run_owned_reply`，从登记检查点到清理完成持有会话，取消也释放忙碌状态。

主回复和自主工作（含自我反思）每轮感知定向来信。是否接手、显式发送、稍后处理或继续手头工作由模型决定。
Driver 在完整工具批次结束后执行 `switch_session` 选定的会话。同批已请求切换时跳过后续后台等待，后台任务继续运行。
`ConversationAttention` 只推进栈顶，接手后仍可选择其他会话。每段回复有独立收件人、上下文与回执。
结束后逐层恢复，不重放工具。最多保留四段暂停的上下文，超出时原待办仍由主队列接续。
已暂停的目标不会重复接手。子代理、钩子和嵌套反思不参加主思维调度。暂停中的普通回复收到停止请求时，
保留停止信号直到返回，独立会话已开始的操作继续收尾。自主工作的取消仍会中断其在途让路回复。
同批决策执行前核对目标是否仍有待办，已通过切换或跨会话投递结算的目标不重复处理。

需要思考的真实来信入库时设置 `conversation_messages.reply_pending`。PFC 领取待办只改变内存状态。
正常结束（包括主动静默）按模型实际看到的原文行号确认，有工具操作时与工作回执同事务提交。
用户明确停止还会结束准备中的目标输入。失败、预算耗尽、服务关停保留未确认的行。
Web 发送、回执、停止和记忆设置共用用户与会话标识。省略会话编号与显式 `default` 等价。
正在执行时按轮次编号停止。排队期间按客户端消息编号撤回，允许撤回先于入库到达。
没有编号的旧请求只有一条候选时才匹配，多条候选需指定目标。重复提交原编号会返回原回执。
认领和取消使用主库同一写锁。结算时核对待处理行、所属会话与轮次，历史原文不授予投递确认权。
`cancelled` 表示撤回待办，`interrupted` 表示执行中断，外部效果仍以实际操作与投递证据为准。
`recover_unanswered` 在受理新消息前恢复中断记录和未结算输入，遵循 `recovery_max_age_hours` 及折叠范围。
频道启动流程结束后唤醒队列。动态区提示核对已有操作和投递结果，重复启动不会重写原来信。
旧库首次打开自动加列，只继承各会话最后一行仍为触发思考的真实来信，避免重新派发既有历史。

回复媒体收集、工具准备和上下文召回统一在 `execution/reply.py` 的准备阶段执行。准备或执行抛出
异常时，`reply_finalize.fail_reply` 将失败原因及已有工具账本写入原会话，标明记录未投递，发出
`failed` 终态；不要求模型补发道歉、不把异常派生成新的执行任务，也不重放原请求。`Mind.reply`
返回实际结果，周期日志分别记录成功和失败。失败记录写入失败时保留检查点和工具账本；下一次
进入该会话先归档遗留操作事实，或由启动恢复处理，不因清理状态而丢弃执行依据。

### end_reply 与产出语义

- **REPLY 模式**：用户触发轮次优先用 `send_message` 显式发送，不经过 Jev 正文审核。
  `send_interim_text` 控制工具轮与后台等待中的正文，`send_final_text` 控制独立最终正文；
  按开关允许的正文复用频道发送管道兜底投递，等待进度在挂起前审核；只有原生 Jev 的适合投递概率
  与当前用户有效回复类别概率均达到 `judgment_delivery_confidence` 才补投。未配置、故障、离线、
  超预算、无效或不确定结论均不自动投递，不回退慢模型；显式发送工具不受此审核限制。
  同批已有发送工具时不重复自动投递；工具结果、内部事件处理和 `end_reply` 同批正文不自动投递
  （纯收束批次且本轮零送达时除外——仅经 Jev 明确允许才兜底补投，与普通正文共用投递回执处理；
  审核拒绝不写新会话记录，不改写正文本身；发送失败或未知保留真实回执并标记执行失败）；
  显式结束不拦截，之后的同批工具返回未执行回执。
  当前会话刚执行发送且没有新工作、后台完成事实或用户消息时，自动正文不重复发；未知发送结果须先核对。
  投递标签区分 `auto/channel/event/silent/internal` 方式及 `sent/failed/unknown/skipped/pending` 状态，
  以真实频道回执确认送达。自动投递沿用目标归一、会话隔离、防重复、实时历史和跨频道水位机制；
  开关关闭、内部事件、空正文及重复收尾直接静默跳过，不调用 Jev、不生成投递通知或历史消息。
  实际审核与发送回执在动态尾部和工作区可见，不改写稳定缓存前缀。
  工具轮的审核与工具并行，目标绑定生成时的 scope；本批工具与投递结束后再进入下一模型轮，
  回执接在完整工具批次之后。中断会取消并回收审核，发送中断标记结果未知，不自动重发。
  未发送正文保留在执行链中，不作为 assistant 消息写入持久会话；仅发送失败或结果未知的事实留存。
  持久回执再次随消息水位读取时不重复入链或展示。实际出站消息仍实时同步上下文，
  展示归发送工具或投递卡片，不另生成「会话消息更新」。
- **REFLECT 模式**：模型发起**工作工具**调用即判定此前纯文本为中间独白——从 collected_text 移除
  （字符数归档进 execution_steps 可追溯），产出只保留收束前最后一个未被工具调用打断的连续文本段。
  **end_reply 是收束信号而非工作工具**：纯 end_reply 批次不构成「打断」，其同批正文即最终连续
  文本段纳入产出
- **内部空间与显式发送权限分离**：`reflect` scope 没有默认频道，不能继承发起会话的默认路由。
  自主反思和新建任务默认允许显式发送；任务 `allow_output_tools=false`、技能核验与子代理的
  限制仍由调用方声明。已有明确禁用的任务配置保持有效，可从任务页或 AI `update_task` 修改。
  `send_message` 不经过 Jev 正文审核，仍需通过目标校验并取得真实频道回执。
- **跨会话感知**：其他会话待回复的新私聊与群聊 @ 每轮刷新到 provider 动态区，位于
  工具链之后、执行状态之前。每条是带 `[kind:notification][notification:session_message]`
  及 scope/channel 的系统通知，内嵌原消息真实发送者和正文；发送边界即使将 system 归一为 user，
  通知标签仍保留，不会被当作当前用户插话。通知不写入当前会话历史，不消费来源待办，不改变默认
  收件人。请求在途时能看到本轮带入的原文范围，只有调用成功才记为已展示。预览和提示没有投递确认权。
  运行态的 `attention` 表示当前和暂停中的执行，`pending_messages` 单独记录来信的通知进度。
  `oldest_direct_wait_seconds` 表示来信仍待结算的最长时间，`oldest_unseen_seconds` 只对未展示且
  未随当前请求发送的来信计时。明细中的 `unhandled_seconds` 从仍未明确延后的最早定向输入计时。
  面板按服务端采样时间和修订号核对队列与明细，分别提示未展示和展示后仍长时间未接手的来信。
  主任务让路时保留任务名称与暂停状态，自动恢复提示只包含执行结果。跨频道感知控制来信通知，
  其他会话的投递摘要由独立的 `outbound_facts_inject` 控制。关闭通知不影响主队列轮转。
  主会话工具和面板从 PFC 同一份待办读取。标签说明仅随动态通知
  注入，stable/summary/conversation 前缀不混入跨会话变化，已有工具链也不重写。
- 结束原因经 completion 容器贯通：completed / failed / budget_exhausted（轮次预算用尽）/ interrupted，
  空产出 no_output
- **Web 中止与续接**：实时过程按轮次停止 Web 对话；上下文准备、在途模型与工具均响应会话中断。
  所属后台任务请求取消，取消结果保留但不再次唤醒会话；中断收尾不触发回复结束 LLM 钩子。
  执行方确认终态后才能继续，旧轮次不能控制新一轮。“继续执行”向原会话提交一次续接请求，
  复用中断记录和操作摘要，不重放工具。已发生的外部操作不回滚，结果未知的操作先核实状态。
  轮次控制状态随实时过程保留在有界内存中，重启后仍可通过正常对话依据历史继续。

### 思维循环防护

| 机制 | 文件 | 说明 |
|------|------|------|
| 工具守卫 | `agent/mind/guardrails.py` | 精确失败重复/同工具连续失败/无进展循环检测，动作 warn/block/halt；分级提醒（首次温和、后续附参数预览）；用户插话重置计数 |
| 错误分类 | `agent/llm/resilience/classifier.py` | LLM 错误分类（rate_limit/context_overflow/auth 等）驱动重试策略 |
| 自适应重试 | `agent/llm/retry.py` | 指数退避 + 抖动（jittered_backoff） |
| 上下文压缩 | `agent/context/compressor.py` | 溢出检测取上一轮真实输入用量与当前消息估算的较大值；估算包括可见推理文本及原生 Responses 加密推理项的启发式体量。触发后保头保尾 + LLM 摘要 → 压缩反馈注入；摘要调用复用主前缀命中 KV 缓存；被压缩中间段的文件操作经规则提取为 `[已操作文件]` system 消息（单调增长的事实链，上限 30 条/类，不占摘要预算） |
| 结果预算 | `agent/mind/result_budget.py` | 按模型窗口动态截断工具结果（15% 单条 / 30% 整轮） |
| 会话令牌 | `agent/security/session_token.py` | 一次性令牌标记可信历史，泄露即 SECURITY 停止 |
| 威胁扫描 | `agent/security/threat_scanner.py` | 注入模式扫描（工具结果标记 / 记忆写入拦截） |
| 结果脱敏 | `core/sanitizer.py` | API Key/Token/密码自动遮盖（工具结果 + 日志） |
| 崩溃尾部修复 | `agent/mind/execution/recovery.py` | 回复检查点落盘（`reply_checkpoints` 表），启动扫描崩溃残留注入「上次被中断」元消息；崩溃退出时附带崩溃上下文（macOS .ips 关联） |
| reasoning 条件回传 | `agent/context/message_schema.py::preserve_reasoning_fields` | 请求带工具时回传 `reasoning_details`，即使当前轮只输出文本；`thinking_blocks` 含签名块无条件保留。Responses 原生推理项连同该响应的输出项在执行链中按原序回放，执行链结束后不入持久会话历史 |
| 实时消息完整性 | `execution.messages._merge_new_messages` | 每次取数完整并入已提交的新消息，按实际覆盖水位消费待办；内存超窗补读数据库，模型容量沿用压缩及溢出处理，不靠分批执行延迟最新纠正 |

连续三轮工具全错或达到同工具失败阈值时，经 `tools/tool_recovery.py` 评估恢复路径。
已配置的原生 Jev 只读取有界的当前请求与近期工具事实，明确支持修正或新取证路径才继续；
未配置、不可用或不确定时保持终止规则。判断复用自动判断的总预算和原生候选池，无普通模型回退。
恢复只重置本次失败窗口，不清除精确失败与无进展拦截、不绕过权限、不延长总轮次预算；
用户中断可取消在途判断。结论作为一条动态事实和工作区「工具恢复判断」展示，不写入持久会话。

### 消息契约

- 系统注入消息（压缩反馈、rehydration、超时恢复、后台任务、实体推送等）须附
  `"_source": {"origin": "<词汇>"}`，发送前由 `normalize_for_send` 与 `_layer` 一并剥离
  （LLM 不可见，供归因）。已用词汇：`compression` / `rehydration` / `timeout_recovery` /
  `length_recovery` / `background_task` / `push` / `context_provider` / `skill_tag`；新增注入点复用或扩充词汇表。
  `_source` 不进 DB，仅作用于内存消息链
- 一次性事件（后台任务完成/实体推送/定时提醒/重启补回/会话切换/委托完成）写目标会话**对话历史**
  （system，trigger_mind=False）而非短期记忆：await 返回即历史落库，随后的回复周期拉取必含
  （无竞态）；写入失败回退短期记忆兜底。短期记忆回归纯持续提醒语义

## 三、上下文组装与缓存

上下文组件归属 `agent/context/`：`assembly` 组装提示词，`pipeline` 声明分层与顺序，
`preparation` 管理文件缓存、召回预算与分层材料，`providers` 构建实时环境消息，`dynamic` 呈现执行提示，
`prewarm` 复用正式上下文预热路径；`message_schema` 规整发送消息，`compressor` 执行压缩，`prompt_layers` 与 `prefix_guard`
管理缓存，`snapshot`、`audit`、`cache_stats`、`observation` 提供观测。
包入口加载组装层声明，使独立读取 Web 元数据时也能取得完整分层，不启动 Mind 或注册思维工具。

`ports.py` 定义 PFC、工具态势的只读视图与压缩宿主接口。运行时向上下文注入 `PrefrontalCortex` 与
`ToolAssembly`，向压缩器注入 `ModelInvoker`；它们共享会话状态，不复制队列、激活状态或缓存。
`mind/recall/` 负责召回调度，`skills/recall.py` 负责技能匹配与材料呈现，`mind/background/context.py` 负责后台任务状态适配，
思维循环负责逐轮刷新和调度，上下文组件不反向调用这些调度实现。
`end_reply` 与 `compress_context` 的工具入口归属 `tools/core.py`，压缩器本身不注册工具。

工具分组目录展示模块自述。工具作者可在 `@tool`、`@deferred_tool`、`@channel_tool` 或 `register_tool` 上选填
`catalog_brief="重建前端并重启"`，仅写适用场景。已启用工具的短句按组汇总为一行，随工具启停和卸载更新。
普通对话首轮可用 `query_entities(keyword=...)` 按功能查找所属分组。`list_entity_methods`
仅传 `group` 时返回方法名和简述，原生工具数组保持稳定。传 `method` 可读取单项完整说明和参数，
传 `methods` 可一次点名同组 1 至 8 个方法。两者互斥。批量回执的 `method_details` 按请求顺序去重，
部分未命中的名称列入 `unavailable_methods`，超出预算的列入 `omitted_methods`，后者可以单独再查。
只有最终回执里展示的有效方法才参与下一轮装配，仍需通过沉睡、启用状态和前置条件检查。
已装配方法保留参数名、类型与约束，`always` 工具保留说明，
完整文档按需进入工具结果。同一方法的签名由注册声明决定，重复查看、调用次数与父轮交接均不改变它。
沉睡方法仍经 `activate_tool_group` 显式激活。激活只接受目录标记 `[可沉睡]` 的分组。粘性模式下回执以
`sticky=true` 表示不按轮数到期；非粘性模式才报告剩余轮数。当前状态只进入工具结果与
动态执行上下文，目录规则与工具描述不随 scope、激活或到期变化。

稳定工具块按实际渲染文本计算缓存指纹。分组顺序、沉睡配置、工具规则以及技能和插件目录的展示预算
热更后重新校验。相同文本跨会话复用，纯展示图标变化和同一组工具换序注册也可复用。

`ContextAssembly.build_llm_context()` 使用 `ContextPipeline` 按变动频率从静到动组装消息，
并为每个块附加内部 `_layer` 标记。`@context_block` 保留方法类型，管线只发现类上声明的方法，
支持继承与覆写，不遍历宿主依赖或读取无关 property：

```text
stable       人设、工具规则和稳定工具目录（对话内冻结，字节级稳定供前缀缓存复用）
summary      对话摘要（折叠周期内字节固定，历史前缀锚点）
conversation 对话历史（回复起点按折叠水位构建；轮内收发从有界内存窗口追加）
context      便签、文件索引等尾部上下文（内容寻址缓存保证未变时字节稳定）
session      画像、召回、短期记忆和技能（每会话构建）
message      本轮状态或安全提示
tool_chain   本轮工具调用（think_loop 管理，追加式冻结）
provider     上下文提供者实时快照与显式 skill 标签的技能正文（逐轮组装，置于工具链之后、exec_context 之前）
exec_context 本轮执行状态（每轮全量重建）
```

层的注册和排序由 `agent/context/pipeline.py` 统一维护；新增上下文块应声明其层和变动率，
不要在调用点手工插入消息。发送前由 `normalize_for_send()` 清理内部层标记和来源字段。

### 每轮动态区预算纪律

同一批动态采集共享一秒期限。有依赖当前问题的提供者时，首次采集为轮中改问预留
20% 时间。改问后重采焦点来源，只在同一批次内复用同一注册实例的环境结果，重新核算整批预算。
同一会话的非焦点来源在 15 秒内连续超时两次，暂停尝试 5 秒，不回填旧快照，成功后清除超时记录。
没有自报用量的文本使用与请求相同的本地分词估算。预算不足时按保留优先级选择完整快照，
实际呈现顺序仍由各来源声明的位置决定。

| 机制 | 位置 | 说明 |
|------|------|------|
| exec_context 步骤预算 | `agent.context.assembly._MAX_RENDERED_STEPS`（12） | `[已完成步骤]` 只保留最近 12 步 + 省略行；finish_think 的最终执行摘要仍消费全量清单 |
| 执行摘要与评审事实 | `operation_preview.build_execution_report` | 每个配对结果只记录一次。受理、结果未知及未满足完成条件分别标记 `accepted`、`unknown`、`incomplete`，评审事件的 `success` 留空，保留任务核对依据。 |
| 执行摘要入库瘦身 | `agent.messages.execution_summary` | 历史只存统计头、最近 5 条和查询指引，按操作数计数。有界工作回执和原会话消息一起提交（每会话最近 8 轮），AI 经 `get_execution_log(turns=)` 按需核对，清空或改写原消息同步失效。 |
| 缓存命中状态行 | `execution.usage._cache_status_hint` | 上轮真实 usage 的命中率注入 exec_context（端点可观测且 `last_input_tokens > 0` 才注入，不谎报 0%）；配置 `cache_status_hint_enabled` |
| 输出契约集中呈现 | `agent.context.dynamic.append_execution_status` | 输出权限与真实投递状态统一放 exec_context，工具轮不再追加同义提示 |
| 纪律单一权威源 | `agent/memory/rules_doc.py` + 工具 schema + hub 骨架 | 同一纪律只讲一遍：路由/纪律归铁律（stable 唯一来源），工具 schema 只留参数语义 |

### 对话折叠与换向

- **窗口折叠**：三入口共用 `ConversationData.schedule_fold`（窗口滞回触发 / 心跳空闲折叠 /
  AI 工具 `fold_conversations`）。窗口配置两个：总条数 `max_conversation_size` + 保留百分比
  `conversation_raw_keep_percent`（保留条数 x 与滞回 H 均派生：x=M×百分比、H=x，窗口在
  x~M+x 波动、每批折 M 条）。折叠完成后由 `agent/context/prewarm.py` 按目标会话构建只读快照，
  经 `normalize_for_send` 发起输出上限为 1 token 的预热。预热读取不再触发窗口折叠，
  同会话并发请求只保留一个在途和最新一次待预热。
- **折叠看门狗分段化**（`conversation_fold.py`）：DB 读/写段各 60s 短护栏；摘要段总护栏
  `conversation_summary_llm_timeout`（默认 900s）——超时以普通 TimeoutError 进入既有丢批路径
  推进水位线，一次失败即收敛
- **换向折叠**只覆盖原会话中起点之后、终点及之前的行。上下文窗口与后台摘要在截取条数前
  把该段替换为带弃置摘要的 system 标记，别名会话独立处理。实时输入、重启恢复与自动召回排除
  该段，主动 `recall_conversation` 仍能查原文。折叠与恢复会失效该会话的实时窗口，
  `ChatService` 同时登记 `refold` 合法前缀变更。

## 四、工具集合如何形成

`agent/mind/tool_assembly.py` 维护当前 scope 的工具集合，候选来源：

| 来源 | 说明 |
|------|------|
| always | 永驻工具（end_reply, send_message 等） |
| mcp:* | MCP 服务工具 |
| channel | 频道能力匹配 |
| tag_match | 消息标签激活（如 media:image） |
| hot_recall | 热门工具 top-N |
| discovered | 动态发现 |
| activated | 已激活的沉睡分组（activate_tool_group） |

合并结果经两道门控过滤（`core/tool_gate.py` + `agent/mind/tool_activation.py`）：

1. **check_fn 门控**：工具声明的前置条件检查（30s TTL 缓存 + 60s 瞬态故障宽限），不通过则不出现在 schema
2. **沉睡/激活**：`allow_sleep=True` + `sleep_brief` 的工具默认沉睡（目录中仅展示 brief），AI 调用
   `activate_tool_group` 唤醒，`deactivate_tool_group` 显式关闭，按 scope 隔离、按轮次消耗。
   关闭时移除对应原生定义或动态签名。配置名单 `tool_sleep_groups`（逗号分隔分组）可让
   未声明 allow_sleep 的分组同样默认沉睡（always 标签工具豁免）——收缩 wire 工具 schema 体量的
   配置面杠杆，判定单一来源 `EntityRegistry.is_sleepable`

- `ToolAssembly.catalog_revision(scope)` 比较注册表和沉睡配置、插件装卸、标签匹配、
  本会话的发现与激活状态。其他会话的独立发现、续期不会触发当前轮重建。门控重新生效的工具
  与新方法追加在仍可用的工具之后。工具目录变动与消息变动的观测口径见[上下文缓存](context-cache.md)。
- **deferred 组激活时序纪律**：activate_group 对空组连组名都不登记——deferred 工具组只有模块被
  import 后才进 `_deferred_registry`，Mind 构造期激活的组（thinking/session/delegation）必须在
  assemble_runtime 提前导入清单中显式 import（守卫测试
  `tests/unit/agent/delegation/test_tool_registration.py`）
- 工具激活状态按会话 scope 隔离。常驻会话遵循粘性与到期配置。一次性反思退出后释放自身的
  激活、显式关闭、冻结和发现记录，不改变父会话目录。
- `execution/tool_view.py` 按模型与历史长度构造请求视图。长会话可通过固定入口调用本轮新增的简单方法，
  原始签名随发现回执进入请求，装配器仍返回完整可用目录。模型调用器在流式分派和最终批次共用解包规则。
  回放使用供应商原始调用，`tool_result_functions` 按本轮实际分派的方法核对结果。
  启用条件和回退策略见[动态工具与历史缓存](context-cache.md#动态工具与历史缓存)。
- Mind 分派的本地函数调用以合并新消息后的工具目录及模式限制为准。动态工具态势只展示其中可调用的名字。
  流式提前执行与普通批次共用预检，目录外调用按原调用 ID 返回 `TOOL_UNAVAILABLE` 和未执行原因。
  提前执行仅覆盖协议已确认顺序的连续只读前缀，遇到串行工具或 `end_reply` 后由正式批次按序接管。
  本轮退出时关闭提交入口，取消并等待未领取的读取结束，正常返回、超时、中断和异常共用同一出口。
  成功的发现或激活从下一轮更新目录时生效。发现和结束指令均以工具成功回执为准，审批拒绝保留在调用链中。
- 默认 `reflect_share_reply_tools` 开启。未指定选择器时反思复用回复装配规则，每个执行 scope
  独立维护顺序。显式选择器走精简目录，传入父目录时重新核对可用性再沿用其顺序。
- 需要返回结果的内部任务在结束时提交正文，结束备注只供内部记录。补交总结时继续携带同一工具目录，
  容量估算包含签名，执行侧禁止新操作。动态执行提示只要求提交结果，不再引导调用结束或发送工具。

## 五、判断能力（agent/judgment，Jev 接入）

结构化判断支持 Choice 选项、Score 评分、Noul 是非和 Jev Box 定位。

- **类型契约** `agent/judgment/types.py`（pydantic 判别联合，置信度公式 (n·p−1)/(n−1) 双通道共用）
  Choice 的 `selected_probability(options)` 统一检查选项完整性、概率范围与总和、选中项是否为最大值。
  两位小数的独立舍入按每项 0.005 计入总和容差，下限 0.01、上限 0.05；更高精度保持 0.01。
  校验不重归一化概率、不改变选中项或业务阈值，仍拒绝不完整、越界和显著失真的分布。
  原生客户端在返回 SDK 前执行同一校验：独立题目中的无效或缺失答案记入 `missing`，保留其余有效答案，不因此停用模型或重试整批；整批无有效答案才进入既有候选回退。
  校验失败记录具体原因与服务端 `request_id`，不记录 state、选项正文或密钥。业务层只决定自己的置信阈值和失败策略，不修补答案。
- **双通道引擎** `engine.py`（配置每次调用现读，天然热更）：自动调用按首选及回退顺序选择可用模型，显式指定只用该原生模型，经 `client.py`
  System One 原生 HTTP（POST /v1/systemone，答案严格校验；TypeSafe 云端与自部署服务共用）；未配置或失败时降级 `bridge.py` 普通
  聊天模型（严格 JSON 提示词 + 容错解析 + 本地合成概率/置信度，单题失败不拖垮整批记入 missing）
- **AI 调用面**：mind 核心工具 `judge`（group="judgment"，tags=["always"]）；上下文三档供给
  context_mode：none（默认，只评判显式传入的 state）/ conversation（注入当前会话最近消息）/
  full（窗口全量 + 折叠摘要，慎用档）；state 与非 none 模式互斥（同传报 PARAM）；护栏
  `judgment_context_messages` / `judgment_context_max_chars` / `judgment_full_max_chars`
- **图片输入**：工具及 SDK 的 `judge(..., images=[...])` 接受有序的工作区图片路径、HTTP(S) URL 或图片 Data URL。
  图片供本批所有题目共享。问题可指明第一张、第二张，Box 返回相对显示方向的四条边和可为空的置信度。
  即使目标缺失，Jev 也会给出框。需要区分目标是否存在时，同批增加一道 Noul 存在性判断，再决定是否使用坐标。
  TypeSafe 通过 multipart 和 `TypeSafe-Danger-Zone-Images` 上传 PNG/JPEG，在 state 的 `images` 数组附加引用；
  提供 state 对象时保留其字段，遇同名字段或非空的非对象输入时将原值放入 `state` 字段。阿里正式版通过顶层 `image/images` 提交，纯图片调用自动补充按顺序查看图片的指令。一批最多 16 题，每题共享至多 4 张图。
  阿里 Score 为 2–255 级，TypeSafe 为 1–10 级。引擎在发送前跳过不支持当前请求的候选；指定模型时固定使用该模型。图片和 Box 只能回退到有相应能力的原生模型。
  官方 Jev 将图片和 Box 列为实验能力。参见[官方图像协议](https://docs.typesafe.ai/images)和[阿里决策模型 API](https://platform.qianwenai.com/docs/api-reference/decision-model-api)。
- **模型目录**：`ConfigPaths.JUDGMENT`（`config/judgment.json`）保存服务商和模型；`catalog.py`
  是 Web/AI 共用的校验与原子写入口。服务商以 `protocol` 选择 `typesafe`（默认，兼容自部署）或 `aliyun`。
  各模型的 `supports_vision` 和 `supports_box` 默认关闭。启用 Box 需要 TypeSafe 视觉模型，官方 Jev 从 1.14 支持定位。模型 ID 全局唯一，`default_model` 为首选，`fallback_models` 为显式有序的回退候选。未加入候选的模型不参与自动选择。
  模型不进入 llm_clients.json/ModelType：System One 的概率评判协议与聊天/媒体协议不同。
  启动时仅在新目录不存在的情况下搬运旧单连接配置，保留环境变量引用，不再双轨读写。
- **Web 面**：模型页「判断 (Jev)」页签，管理多服务商、多模型、默认模型及逐模型状态/测速。
  `/api/judgment/providers` 与 `/providers/{id}` 提供目录读写，`/models/{id}` 修改单模型，
  `/priority` 原子设置 `model_ids` 顺序（首个为默认），`/default` 单独设置首选。
  `/test` 默认检查连通性。`inference=true` 时可选 `case=text/single/multi/box`，每次一笔推理；缺题、颜色或定位错误会使自检失败。
  Web 的自定义试用通过 `POST /api/judgment/evaluate` 提交 `model_id/state/questions/images`；浏览器上传 Data URL，可在单图上查看定位框。超时、预判、回退和复查间隔等策略
  仍由 `/api/config/meta`（`judgment/core`）管理。
- **AI 配置面**：`list_judgment_models` 返回脱敏目录和健康状态；`configure_judgment`
  支持 `save_provider/delete_provider/save_model/delete_model/set_default/set_priority`；`set_priority`
  的 `config.model_ids` 按优先级排列，空数组关闭原生模型选择。`test_judgment_model` 默认仅 HEAD，
  显式 `inference=true` 才测试题型，不改变优先级。`judge(model_id=...)` 显式选模型，省略则自动故障回退。
  保存服务商可只传要改的字段，若传 `models` 则替换该服务商完整模型列表；保存单模型传
  `provider_id/model/name` 及所需的能力开关。删除模型同步移除候选引用，首选删除时仅提升已经配置的下一候选。
- **服务连接**：服务商 `base_url` 可填根地址、`/v1` 或完整 `/v1/systemone`，保留反向代理路径。
  `api_key` 可选，留空不发 Authorization；支持 `${ENV_VAR}`，掩码或省略保留原始密钥/引用，
  显式空字符串清除。云端可用 `https://api.typesafe.ai` 和 `jev-latest`，本地填自身服务地址与模型名。
  测试不以普通模型回退掩盖已选服务的故障。服务商 `use_proxy` 默认关闭（始终直连），开启后使用全局代理地址；推理、手动及后台探测共用。
- **可用性与优先级**：故障模型暂时跳过，继续尝试已配置的下一原生候选；有效判断结果（包括拒绝）
  不触发换模型重审。首次调用中的并发请求不重复等待同一未知服务。正常模型不周期探测；实际调用
  失败后才进入冷却。`health.py` 经 Lifecycle 托管，每隔 `judgment_recheck_seconds`（默认 300 秒）
  只对离线服务发无密钥、无正文的 HEAD，每批最多四个。恢复后重新按原优先级选择，不改写配置。
  HEAD 仅证明 HTTP 服务可达；已知凭据错误与响应校验错误不安排后台 HEAD 恢复，
  手动 HEAD 也不清除这些故障，须修正配置或显式推理测试成功。更改名称或顺序不清空可用性状态。
  HTTP 451 表示当前路径访问受限，不标为服务可达；HTTP 405 仅说明不支持 HEAD，不代表模型故障。
  `judgment_connect_timeout`（默认 2 秒）限制推理建连，`judgment_probe_timeout`（默认 5 秒）单独限制 HEAD 检查的总耗时（含代理握手及响应头）；`judgment_timeout` 是调用总预算，
  自动回复/可选工作使用 `judgment_gate_timeout`（默认 5 秒）的更短总预算，候选数量不放大等待。
  总预算耗尽即返回失败，下次直接跳过已失败模型。普通模型回退由调用方独立允许；回复审核与
  可选工作均不转普通 LLM。可选工作判断失败保留原流程；普通正文仅在明确、一致的拒绝时拦截，
  审核不可用或不确定按投递开关正常发送，仍以频道成功回执确认送达。
  台账内存有界、不持久化；AI/Web 可见状态来源（连通/推理）、失败原因及下次检查时间，不改变稳定前缀。
- **StartLux GGUF**：按[官方部署文档](https://github.com/StartLuxLabs/StartLux-Decision/blob/main/docs/inference.md#gguf-and-llamacpp)
  启动 `startlux_decision.gguf_server`，将其服务地址（例如 `http://127.0.0.1:8090`）填入上面的配置。
  GGUF 是权重格式；普通 llama-server 的聊天接口不能代替返回概率分布的 System One 服务。
  地址由 Anelf 后端访问，远程部署时 localhost 指 Anelf 所在主机。无需在 Anelf 内加载权重或增加模型运行时依赖。
- **内部接入点**：记忆写入判重（`agent/memory/dedup.py::judge_write`）——判断段经引擎一次调用
  并行评判，热路径零 LLM 调用；失败一律保守退回直接写入（见[记忆分册](memory-system.md)）

## 六、LLM 钩子面（agent/hooks_llm/）

「在 LLM 思考边界执行带上下文的 LLM 工作」的统一注册原语，与心跳/任务系统平行、与 shell 钩子
（`agent/hooks`，同步阻塞守门，见[运维分册](operations.md)）分层——本面是**异步并行扩员**：
同一事件可挂多个钩子：mode=async 默认后台执行，mode=sync 按优先级等待。
LLM 钩子不设整体时间截止；单次模型/工具 I/O 仍走各自超时与重试。AI 经动态尾部获知排队、调用、耗时和最近进展，使用 check_background_tasks / terminate_background_task 检查及取消。同步模式不使用防抖延迟。
通用钩子轮次预算默认 `0`，沿用主思维配置。代码声明或配置可指定正数预算，[技能评审](skills.md#后台评审与策展) 独立设置。
基于已有材料的反思可用 `Mind.reflect(snapshot_tools=...)` 限定为触发快照与自身执行结果。
此时无需采集实时提供者、跨会话通知和后台工作清单。空元组表示不提供工具。
初始装配和目录刷新都核验注册状态、沉睡和可用条件，仅用父轮顺序对齐已有方法。常规任务仍可按标签和动态发现扩展。
`stall_seconds` 控制无进展提醒（0 关闭），一次停滞仅提醒一次，有新进展后重新计时，不终止任务。
后台查询返回 `notification`：always 完成通知、on_result 有产出或失败通知、on_failure 仅失败通知、silent 不通知。
通知属于 AI 内部事实，按会话归属路由后由主模型决定后续；频道回复必须显式发送。内部钩子不参与主回复的自动等待。
`check_background_tasks(task_id, after_sequence)` 可读取脱敏操作证据；每任务保留最近 32 个事件，返回游标、截断和淘汰标记。
单任务回执的 `ok` 表示查询是否成功。`task_success` 在运行中为 `null`，任务结束后给出执行成败，
`completion_ready` 表示是否满足完成条件。成功执行但未通过验收的任务在轮内、轮外均提示待核验。
`check_background_tasks` 报告查询结果，`wait_background_tasks` 只有等到成功且通过验收的任务才证明完成。
指定任务的等待只响应本任务的进度提醒。超时或提醒回执可附运行秒数、阶段、日志字节数和最近
320 字符的新增输出，重复等待不会重发相同片段。预览不消费查询游标。显式查询按任务串行读取，
文件 I/O 在工作线程完成。写入中保留不完整的 UTF-8 字符，结束后损坏的尾部也能读到文件末尾。
私聊和明确指向 AI 的群消息更新水位时，唤醒跨频道的可中断等待；等待者各自判断是否退出。
工作流的依赖等待由任务事件驱动，不因来信退出。等待到期、中断或进度提醒不会取消任务，
也不计入连续工具错误。执行记录、任务和工作流共用
`agent.operation_results` 的回执判定。
动态尾部只保留最近五分钟内的钩子终态摘要，历史仍可按任务查询；模型观察不会消费完成通知。
技能评审保持异步。事件订阅将超时治理交给钩子宿主，避免总线默认 5 秒提前取消。
快照在调度时冻结，后台队列有界；执行模式和结果共用 core/hooks 观测。

| 机制 | 位置 | 说明 |
|------|------|------|
| 上下文快照带出 | `_finish_round` → `finish_think` → `complete_reply` 发布完成事件 | 正常回复附带脱敏消息链（base + tool_chain）与工具名称顺序；评审只在已选目录内对齐前缀。循环退出时另向调用方回填续跑材料 |
| 钩子注册表与装饰器 | `agent/hooks_llm/spec.py`（`LLMHookSpec` / `HookRegistry` / `@llm_hook`） | 声明式注册：event（白名单 after_reply/context_pressure/delegation_resolved/llm_end）+ 上下文档位（none/lean/transcript）+ `when` 条件门控 + 治理参数（max_concurrent/cooldown/debounce/priority/model/tool_tags）+ owner/source 归属。**llm_end 是高频事件**：装饰器与 _sdk 桥都强制最小冷却 `LLM_END_MIN_COOLDOWN_SECONDS`（20s），防成本失控 |
| llm_end 快照源 | `agent/mind/llm_invoker.py`（EVENT_THINKING_LLM_END payload 增 `messages/tools`） | 保留本次调用消息的缓存分层与工具目录；scope 从触发会话解析。tracer 剔除 messages/tools，不复制完整上下文到诊断记录 |
| 上下文快照与护栏 | `agent/hooks_llm/snapshot.py` | 完整深拷贝消息、嵌套工具调用与结果，不按字符截去执行证据；保留 `_layer/_source` 至最终发送边界。transcript 受总开关门控，context 可选择 transcript / lean / none；模型窗口溢出仍交给统一压缩器 |
| 并行执行与治理 | `executor.py`（dispatch 后台调度 + `_RecursionGuard` 防递归 + per-hook/per-scope cooldown/debounce + 全局池 semaphore）+ `runtime.py` + `configs.py`（`hooks_llm/*` 组） | 异步扩员：emit 方不被钩子 LLM 阻塞；防递归（钩子执行树 ContextVar 标 origin，跨 create_task 拦截派生事件）；并发（全局池默认 2 + per-hook 默认 1）；频控（cooldown 锚点在调度受理时同步记录；debounce 用 call_later 句柄 + 最新快照槽）；路由（route_output 默认 True 经 unclaimed 回调唤醒主思维；False 内部治理类钩子成功静默、失败通知 AI）。runtime 经 LateBinding 由 bootstrap 实例化、注册为 Lifecycle 组件——关停 drain（先停订阅，再等运行中钩子收尾，超时才取消） |
| 技能后台评审 | `agent/skills/background_review.py`（`skill_review` 钩子） | 回复完成后按操作批次筛选，基于快照与本地技能工具评审，不主动投递。默认上限 5 轮。长对话按[评审证据预算](skills.md#后台评审与策展)提供编号摘录，可在评审内查回文字原件。 |
| 任务事件触发 | `agent/task/event_trigger.py` + `agent/heartbeat/engine.py::_sync_event_triggers` + `agent/task/tools.py` | 任务的第五种触发方式（与 heartbeat/scheduled/idle/manual 正交）：带 trigger_event 的任务经钩子面注册 `task_event:<name>` 钩子（context=none），命中后调 `HeartbeatEngine.run_task`（复用 inflight 去重与执行历史落盘）；任务 CRUD 经 reload 即时重建、无孤儿钩子 |
| 实体桥接 | `entities/_sdk.py::register_entity_llm_hook` | 实体经 _sdk 桥注册钩子（owner 缺省取实体模块名）；entities→agent 唯一豁免通道同 push_notify 模板 |
| Web 观测与配置 | `services/hooks_llm.py` + `web/routers/hooks_llm.py` + 前端设置页「LLM 钩子」Tab | 面板列出全部已注册钩子；治理参数经统一配置面 `hooks_llm/*` 组热调，Web 不另设写路径 |

钩子从受理进入执行时登记后台任务，排队期间也可查询与取消；只保存有界阶段事实，完整过程复用工作区的内存记录。完成或取消后释放进度回调与取消句柄。内部评审不触发新回复，其最近完成/失败摘要通过所属会话的动态尾部呈现，不改变历史或 stable 层。

每个代码钩子的可调参数注册为 `hooks_llm/<name>` 配置组，AI 与 Web 共用 `update_entity_config` / 配置元数据写入；既有 config_key 继续作为该钩子的启停真源。配置只影响新受理的执行。`get_hooks` 可发现声明及配置键，`set_script_hooks` 修改单个事件的脚本声明。召回全局参数在 `memory/recall`，单轮由 `set_recall_policy` 或 SDK 输入覆盖，手动 recall 不受自动档位限制。

## 七、修改思维系统前的检查顺序

1. 明确修改属于周期、回复循环、上下文、工具装配、心跳还是记忆边界
2. 先读对应组件及其测试，确认数据从哪里进入、在哪个层级变换、最终由谁持久化或投递
3. 检查 `_layer`、`_source`、scope 和工具版本是否会泄露到供应商或跨会话串线
4. 为新增行为补充最近组件的单元测试；涉及真实 LLM、频道或外部服务时再运行相应集成测试
5. 修改完成后检查上下文顺序、并发锁、取消收尾、错误结构和导入方向

不要把本页扩展成逐轮变更记录；需要记录一次验收结果时使用专门的报告或计划文件。
