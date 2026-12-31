# 频道与会话

频道适配器、配置统一接入、会话 scope、统一出站管道与出站防护的现状说明。修改 `channels/`、
`agent/channel/` 或消息投递链路时按需阅读；实时语音的频道能力见[实时语音分册](realtime-voice.md)。

## 频道适配器基础

- 频道从 `agent.channel` 导入 `open_vision_stream`、`get_model_api` 等媒体与模型接口。
  直播、远程画面或摄像头可按需提供抽样帧，无需向会话持续发消息。
  频道停止时关闭流，重载时同名旧流的在途帧自动失效，见[接入示例](vision-and-capabilities.md#频道和实体接入)。
- 目录自动发现 + 热插拔 `sync_channels`（对账范式，见[架构分册](architecture-reference.md)）
- 继承 BaseChannel，声明 `channel_id` / `display_name` / `capabilities` / `metadata` / `_Configs`；
  实现 `start` / `stop` / `forward_message` / `get_self_info` / `get_channel_info` /
  `health_check` 六个抽象方法。`send_text` 是经 `forward_message` 的默认便捷入口，平台可覆盖
- 频道经类属性 `display_order`（默认 100）自声明排序；`list_adapters` 按 (order, key) 排序
- 频道工具桥（`agent/channel/tool_bridge.py`）：`@channel_tool` 扫描注册 / 通用能力路由 /
  敏感门控 / 按频道接口开关 channel_tool_states
- 频道目录应自持有适配器、配置模型、协议、技能、前端与测试；插件负载、运行时数据和源码目录是
  不同对象：更新源码后必须通过该频道的安装/升级入口同步负载，不要把生成的运行时目录当作源码提交
- 非空 `forward_message` 请求仅在请求段已交给真实接收端后返回 `success=true`；不支持的段、缺失媒体路径、
  无可用投递端均须显式失败。部分段已送达时保留其 `message_ids`，不能把整条请求记为成功
- 使用 `_forward_via_segment_map` 时映射的 `send_*` 必须有频道实际实现；只继承基类便捷方法的
  段类型会显式失败，避免便捷方法再次进入 `forward_message`。单段发送异常不会阻断后续段

CLI 频道使用相同的配置模型与发现机制；`python -m channels.cli` 启用终端交互并关闭 WebUI，
其他已启用频道仍按配置启动。在普通服务中启用 CLI 只提供终端文本输出，不自动读取标准输入。

### 群消息接收与思考触发

支持 `require_mention` 的频道分别保存自己的策略。通过订阅、白名单、去重和自身消息过滤的普通群消息进入历史。关闭提及要求时，每条普通群消息均可唤醒 Mind。开启时，直接 @ 机器人始终唤醒，普通消息按照 `unmentioned_trigger_percent`（0–100，支持小数，默认 0）抽取。随机命中保持原有提及标记，重投同一条消息得到相同决定。私聊、按钮、公告、系统通知和频道自身处理的命令沿用各自规则。

Telegram 群消息的可见性取决于平台隐私设置，飞书取决于机器人权限，QQ 群的全量接收需要在开放平台开启。配置中心只限制本地触发方式。[QQ 全量群消息](https://bot.q.qq.com/wiki/develop/api-v2/autogen/event/group_message_create.html) · [Telegram 群消息可见性](https://core.telegram.org/bots/faq#what-messages-will-my-bot-get) · [飞书接收消息](https://open.feishu.cn/document/server-docs/im-v1/message/events/receive.md)

已核实的回复本人、原生点名、跟进话题和按钮交互可携带 `addressed_by`，这个字段只说明来源。
按钮以交互 ID 判重，以面板 ID 表示关联。普通旁听不额外添加标签。频道不能从昵称推定身份。

同一会话按抵达顺序交接。连续同一人的原文或原生相册可通过 `BaseChannel.on_messages` 一次提交，
各自保留消息 ID、时间、引用、媒体和独立历史行。感知层登记本批输入后再通知思考调度器。
微信文字遇到换人、引用或媒体先交接前文，最迟到首条静默期的两倍就结束本批。Telegram 先按
聊天、话题、发送者和相册号短暂收集，再下载附件。相册中的定向消息可带上同组的其他图片，
每张图的点名事实保持原样。超出等候窗口的成员仍可按 `media_group` 关联。

附件只持久化可供模型使用的路径和原生文件 ID。Telegram 下载未完成时保留类型、时长和
`media_status`，允许模型按需调用 `telegram_download_file` 重取。超限时不建议重复下载。
含平台令牌的临时下载地址不得写入消息、工具结果或日志。

### 运行时重载

频道卡片的「重载」调用 `POST /api/adapters/{id}/reload`，按真实目录定向更新适配器、
配置模型和私有 Python 依赖；全量热同步仍走 `/api/adapters/reload`。前端插件在 Vite
开发模式下自动热更新，正式页面需要重新构建资源并刷新。第三方依赖、内核共享模块和
独立进程负载的更改仍走对应安装入口或服务重启，不由重载按钮安装依赖。

重载与启动、停止、看门狗共用单频道操作锁：先预检源码并失效字节码，再关闭旧资源，
最后换入模块与新实例。停止完成前不清除模块缓存，避免旧实例关停时导入新版本依赖。
运行中的频道会重连；停用频道只刷新声明，不自动启动。已学习的会话路由、配置值和
按频道/全局工具开关保留，工具注册表版本变化使派生 schema 缓存失效。

扫码登录等附属资源须注册到 `Lifecycle`，由宿主按模块归属逆序回收。失败或取消会
恢复旧模块、配置存储、监听和实例；如果新连接无法关闭，则保留新实例及资源句柄，
报告失败供重试，禁止同时恢复第二份连接。路由经事件总线更新，web 层不反向进入频道层；
移除 `build_router` 会摘除旧路由，构造路由失败保留旧路由。

QQ 戳一戳保持平台事件类型：群聊由 `user_id` 标识发起者；NapCat 私聊的 `user_id` 是会话好友，
`sender_id` 才是发起者，`target_id` 是被戳者。事件正文分别标明双方账号和机器人自身，
昵称只作辅助，动作与附加文案不作为身份依据。私聊归属仍为会话好友，不因机器人发起互动而切换。

平台事件的会话信封不等于行为人：私聊系统事实沿用原会话对端，群事件留在原群；实际发起者、
操作目标与来源由频道正文明确表达，缺失身份保持未知。微信桥的撤回与系统消息遵循同一规则；
AcFun 直播事件携带行为人 UID 与目标主播 UID，通知中心保持聚合收件箱语义。
观察房间后可用统一视觉源看画面，也可按需听取语音，使用和验证见 [AcFun 频道](../channels/acfun/README.md)。
GitHub push 只合并同分支、同一已知发起者的事件，避免将不同人的操作记到同一人名下。

`kind` 必须在连续元数据前缀内，先于引用预览与外部正文；正文中的类标签不改变事件类型。
非聊天事件保留原有入队与唤醒策略，但不计入用户发言次数、群发言者列表或首次用户画像任务。
平台编辑、撤回或附件补齐以 `kind=event` 追加。`message_id` 仍指原话，`event_id` 标识独立变更，
`revision` 为 `edit`、`recall` 或 `attachment`，原来的回复引用独立保留。按同一来源的原话 ID 查询时，
撤回优先于迟到的编辑，编辑按平台时间核对，也可以用事件 ID 查看某次变更。原生话题根 ID 可在
对应上级会话解析。模型生成、正文审核或分步写入期间若已读原话发生修订，尚未派发的操作等下轮
合并变更后由 Anelf 重新决定。已完成的发送和操作保留原回执。附件补齐沿用原文，不覆盖更新的编辑，
也不会恢复已撤回的原话、打断执行或单独唤醒模型。

内部后台通知的待处理信号标为 `system`，保留此前用户请求的时间水位，避免掩盖未处理对话。

共享收件箱在向平台确认前先持久化事件。频道通过 `ChannelManager.dispatch_inbound` 等待感知层
写入历史或核实重复，成功后才清空收件箱正文，模型生成不在等待范围内。附件准备和重试按会话
保序，其他会话可独立进入同一感知队列。处理失败后自动退避，重连后继续。管理页的频道测试
可查看等待时长和失败次数，也可提前唤醒仍在退避的来信，已受理事件不会重放。短时积压不触发
自动重连。历史按本地到达顺序记录，平台时间相差至少 30 秒时另带 `sent_at` 标签。

HTTP/HTTPS API 频道（标识 `http_api`）默认随服务启动，监听 `http://127.0.0.1:8091`。入站 /api/chat
（文本 + images + media base64 落盘为媒体段）、/api/vision/push 与 WS /api/vision/stream
（视觉单帧/持续推流，与 web 端共用 `push_external_frame`，判变注入由系统内部完成）、
/api/chat/stream（SSE 帧）；出站按 同步响应 → SSE 订阅 → webhook 回调（请求级 callback_url
注册优先，http_api_callback_url 兜底）三级级联，含媒体的消息整体只经回调投递
（≤20MB 内联 base64）；没有实际接收端时出站返回失败。
报文契约见 channels/http_api/README.md；频道内会话规则经 reply_policy 注入，完整接入契约
由 `http_api_portal_help` 频道工具按生效配置实时生成供 AI 自取。
`PUT/GET/DELETE /api/sessions/context` 按完整 scope 管理外部应用动态快照，复用与 AI 桌面相同的
`ContextProviderRegistry`，每次模型调用前在 provider 尾部层读取；更新不触发思考、不入历史、
不改稳定前缀。每个逻辑连接（完整 scope）只保留一条，新值覆盖旧值，保留至显式清除或频道停止；
固定应用说明与实时状态可合并成同一快照，不进入 stable 层。快照受字符与会话容量限制。
消息与动态快照都接受独立 `skills` 数组，HTTP 层经 `core.tags` 转成内部标签，统一技能链按名称
读取正文；消息选择限本次执行，连接选择随快照覆盖，不把工具直调结果误认为会话绑定。
`GET /api/sdk` 与 `/openapi.json` 供外部应用发现真实契约；模型方法按 `ModelAPI` 签名派生，
工具目录读取已启用的实体注册表，执行复用权限、hook 与统一工具入口。会话控制
`POST /api/sessions/control` 的 stop 复用 SDK 协作式停止，resume 向原会话提交新输入；
`GET /api/sessions/history` 支持按 ID 补取持久化消息。收发键统一使用完整 scope，群/私聊同号
和子会话分别隔离；SSE 支持群聊及子会话精确订阅，有界队列溢出断开。请求体累计计量，
无 Content-Length 的分块上传同样受限。TLS 证书/私钥通过配置声明，`public_base_url` 用于
反向代理的外部地址公告；不代表已配置公网证书。去重和回调登记为有界内存态，不承诺跨重启
exactly-once 或持久化 webhook 重试；完整接入步骤与交付边界见频道 README。

## 频道回复策略（agent/channel/reply_policy.py）

频道通过 `reply_policy` 声明直达回复、初始工具目录、操作规则与 `recall_policy` 默认召回策略。
只有运行中的频道声明生效；内核不引用具体频道。召回优先级是消息显式策略 → SDK
`recall_options` → 频道默认 → 全局配置，生命周期由 `recall_turn` 管理，按会话隔离。
低延迟频道可声明 `RecallPolicy(level="off", background=False)`，保留永久纪律、人设、
会话历史和实时执行上下文，并跳过自动检索；AI 仍能手动调用 `recall` 或调整本轮召回强度。
召回策略不改写稳定前缀，不另设精简开关。

出站目标在统一发送层一次解析为原生 ID、会话类型与子会话；明确的 `#session` 优先于
当前会话继承。目标地址与 `channel_id` 或显式 `session_id` 冲突时，在投递前拒绝。
文本、媒体、频道工具与实体 SDK 使用同一解析结果完成实际投递、历史记录和回执。
群和个人同号时可以沿用当前会话的来路，跨会话须用 `group:`、`user:` 或完整地址消歧。
管理页测试复用文本寻址和回执解析，不写对话历史。需要唯一原消息的频道用
`ReplyPolicy(reply_to_origin=True)` 声明，自动正文仅在当前作用域的来路可确定时提交最终回复。
`switch_session` 保留调用方上下文和默认收件人。主思维选择立即接手时返回 `yield_requested`，
本批工具完成后处理目标会话，随后自动返回。隔离执行或暂停容量已满时返回 `queued`，保留后续回复。
目标已暂停时返回 `paused`，等待当前执行完成后自然恢复，无需重复请求。
`when="after_current"` 仅延后已展示的来信，返回 `deferred`，无适用来信时返回 `unchanged`。
后到的消息和更正仍可进入下一轮。已排队的目标不重复写通知或抬高消息水位。
回执同时返回 `current_scope` 与目标 `scope`，内部空间的 `current_scope` 仍为空。

普通会话默认通过 `send_message` 显式投递，不经过 Jev 正文审核，以目标频道的成功回执确认送达。
提示词不把普通正文列为回复方法；自动投递属于系统兜底，不能当作 AI 已回复的依据。
已送达后直接 `end_reply`，不再输出同一份正文或结束话术；失败处理原因，结果未知先核对会话。
`mind/core` 的 `send_interim_text`（默认关闭）控制工具调用前与后台等待中的正文，
`send_final_text`（默认开启）控制独立最终正文；两个开关热生效、互相独立，不影响发送工具。
开启的自动正文共用内核审核和统一发送管道，为漏用发送工具的模型保留兜底；只有原生 Jev 对
「适合现在投递」和「属于当前用户的有效回复」均达到 `judgment_delivery_confidence`（默认 0.8）
才自动发送。内部执行总结、自言自语、重复回复、错误目标及不确定结论均不补投；未配置、超时、
不可用、无效答案或输入超预算也不自动投递，不影响显式发送工具。
审核要求整段正文面向当前用户；用户需要的进度、结果及明确索要的排障或执行详情仍可通过，
不能仅因含工具名、技术标识而拒绝，也不能把内部记账或其他会话的操作汇总当作对当前用户的答复。
投递开关、无频道/内部事件、结束备注和发送回执去重仍先于审核生效，审核放行不等于频道已送达。
同批已有发送工具时不额外自动发送正文；工具结果、钩子产出或结束备注不变成用户消息。
发送超时或结果不明确时标记为 `unknown`，核对目标会话前不自动补发。频道确认送达后，
本地历史保存或媒体信息整理失败会在成功回执中单独提示，不能据此重复发送。
自动进度消息只记录发送事实，不结算用户来信。后续步骤失败时，已明确送达的答复仍结算对应输入，
其余来信留给恢复流程核对。跨会话回执只能确认其目标会话中本轮看到的原文。

异步发送的 `queued` / `accepted` 只代表平台受理。统一出口把原生 ID、会话和本次可见的输入行
交给频道持久化，工具返回 `outcome=pending` 和 `tracking=true` 后可收束当前步骤。所有分段至少
达到 `sent` 时才记录助手正文、结算对应行。后续失败或等待超过回执保留期时通知原会话核对，
重启只重试本地结算。同步分段中途失败返回 `outcome=partial`、已受理段数和中断段状态，
历史只记录有发送依据的内容。按序依赖的分段用 `channels._shared.messaging.send_parts`，
每次提交提供对应的 `history_text`，失败后不再提交后续段。频道可用 `SendResponse` 的 `code`、
`hint` 和 `retryable` 传递平台事实。统一出口保留核对建议，部分送达或结果未知时不自动重试。
管理页测试只展示回执，不参与 Anelf 的来信结算。

收件箱对未完成的受理通知保留标记，重启时先核对最新平台状态。受理通知取提交时间，
失败或到期通知取首次处理时间，后者在跨频道转达时回到发起会话。写入中断后按会话、
通知时间与完整内容去重，通知不占用平台消息 ID。写入失败时保留回执供重试，
升级前的待处理回执不补写无法核实的旧通知。
维护只对需要更新或过期的批次逐项结算，损坏的凭据留存并告警，其他会话仍能收件。

- 回调先于提交响应到达时，统一出口采用已核实的最终状态，避免重复记账。若整批中一段失败，
  其余未决分段继续按各自的原生 ID 接收回执。单段确认只补记该段，不清除整批对应的来信。
  提交接口直接返回 `sent` 时同样核对回调。末段已读不代表前段已送达。对账发现部分失败时，
  `completed_segments` 和 `failed_segments` 分别列出已发和失败的回执段序号，未确认段保留待核对。
- 独立消息段允许继续发送后面的段。部分成功时 `completed_segments` 列出从 1 开始的成功段序号，
  `parts_completed` 是数量。平台自行拆分一个消息段时保留它的内部进度和引用信息。
- 经工具桥发送的音视频、投票等按实际类型和说明写入历史。频道特有的无正文投递工具可用
  `@channel_tool(outbound=True, history_label="…")` 提供简短名称，避免把整个参数对象写入历史。
- WebUI 实时帧的 `cid` 同时作为该条回复的原生消息 ID，历史接口按索引返回。浏览器按会话、
  角色和 ID 对齐重连前后的气泡，展示标识不拼入助手正文。

`handoff_to_events` 只接受本轮真实工具回执，交给频道事件续报时保持静默收束。

## 频道配置统一接入（agent/channel/config.py）

频道配置与全系统同一套注册与读写面，值文件留在频道目录（模块自持有、可插拔）：

- **声明约定**：`channels/<id>/config.py` 暴露标准符号 `CONFIG_MODEL`（ChannelConfig 子类，
  pydantic 模型即唯一声明源；`Field(description=...)` + `json_schema_extra` 直通
  value_type/options/advanced/unit/min/max/step/tag；`Literal` 注解自动转 ENUM）。适配器
  `from .config import XxxConfig`，**禁止在 adapter.py 再定义配置类**（双份真相）
- **键前缀与值存储**：统一配置面的键为 `<id>_<field>`（组 `adapter/<id>`），值存
  `channels/<id>/channel_config.json`（文件内字段名无前缀）——`ChannelConfigStore` 经
  `ConfigManager.register_store(<id>_, store)` 接入，get/set/has/save 自动路由，app_config.json
  不存频道键；env 覆盖 `ANELF_<ID>_<FIELD>` 由 store 读取时生效
- **注册时机**：bootstrap `register_channels` 节点先调 `register_channel_schemas()`——扫描
  channels/ 注册各频道 store + schema（仅子类声明字段，基类通用字段不进配置面），幂等
- **热更双路径**：进程内写入（Web /config/meta、AI update_entity_config、频道内部
  `set_channel_config`）经 ConfigManager.set_persisted 批量校验和持久化后通知前缀监听器；手工编辑
  channel_config.json 经 ConfigWatcher mtime 轮询 → store diff → `ConfigManager.notify_external`
  上报同一批监听器（无 diff 不重复触发）
- **频道内部写配置**：一律 `set_channel_config(<id>, field=value)`（登录回填/直播开关等），禁止
  直写文件；频道需要对变更做 diff 应用时覆盖 `_on_config_changed`（参考 acfun/bilibili 委托
  reload_config 的写法）

集合配置保持 JSON 数组/对象类型。一次提交先校验完整的频道模型（含跨字段约束），通过后
原子写入文件，再发布变更；校验失败不改文件、不发布半份配置。无效的外部文件或运行时热更
保留上一份有效配置并报告错误，首次启动无有效配置则明确失败。重复注册 schema 同时替换文件
监听回调，确保文件变更作用于当前存储。

频道启停由 ChannelManager 按频道串行化，重复启动不创建第二条连接。启动取消会清理已分配
资源并进入 ERROR；主动停止意图先于等待锁登记，看门狗在锁内复核实例与意图，不能把正在
停止或已经移除的频道重新拉起。停止失败不会注销实例，Web 与同步接口如实返回失败。

## 会话 scope（agent/messages/everything.py）

- 格式：`user_{adapter}:{uid}` / `group_{adapter}:{gid}` / `user_{adapter}:{uid}#{chat_id}`——
  entity_scope 含频道 adapter 维度，跨频道同号实体（如 QQ uid 与 WebUI uid）天然隔离
- 构造一律 `build_entity_scope()`，解析一律 `parse_entity_scope()`（返回
  scope_type/adapter/base_id/session_id，兼容无 adapter 旧格式），会话合法性判据
  `is_conversation_scope()`（可路由 = user_/group_ 且含频道前缀），**禁止手工 f-string 拼接**
- 原生 ID 含井号或以保留前缀 `~id:` 起始时，构造函数自动做可逆转义。调用者传原生值，
  新建记忆标签使用已编码的规范地址。旧历史中的井号频道名仍可解析。
- 平台裸 ID 只在工作区或账号内唯一时，适配器覆盖 `qualify_target`，确保该函数幂等。入站和
  工具发送共用限定后的地址，适配器在请求平台前核对账号并还原原生 ID。切换账号不会改写旧记录。
- 原生消息 ID 与会话行由 `agent/storage/message_index.py` 在同一事务内关联。每个真实出站
  分段 ID 指向同一条历史，缺少 ID 时不生成替代值。删除历史时自动清理关联。旧来信只从可信
  标签前缀补索引。`lookup_message` 优先定位指定或当前会话，跨会话同号内容附带来源供核对。
- 元决策 decide 的 target 一律经 `decisions.normalize_target_scope` 规范化后才可用
  （见[思维分册](mind-architecture.md)）
- 记忆标签同构：`user:{adapter}:{uid}`；存量数据由 `agent/storage/scope_migrate.py` 启动自动
  迁移（`legacy_adapter_default` 配置归属频道）；别名实体的跨频道历史合并由 `alias_merge_history`
  配置（默认开）
- 声纹标签 `speaker_scope` → 实体召回的 scope 方言转换单点在 `recollection._speaker_scopes`
  （音频库绑定格式 `user:qq:123` ↔ 思维层 scope `user_qq:123`，见[声纹分册](audio-voiceprint.md)）

## 统一出站管道与出站事实面

`SendRequest.submission_id` 标识一次逻辑投递，传输重试和恢复同一投递须沿用原值，
Anelf 决定另发时创建新请求。该标识仅用于适配器的幂等处理，平台消息 ID 来自真实发送回执。

所有 AI 出站（手写 output 工具 / `send_text_to_channel` 自动正文投递 / tool_bridge 发送类工具
（`@channel_tool(outbound=True)` + 发送类 capability）/ 决策执行器 PROACTIVE 与工具操作结果投递）
统一经 `execute_send_action`（校验/目标解析/结果归因；entities 经 `_sdk` 导出）：

| 通道 | 机制 | 说明 |
|------|------|------|
| 历史固化（本会话事实） | `execute_send_action` 的 `record_content` | 发送成功以 assistant 角色写入对话历史，该会话的后续回复周期拉历史即见「已送达」 |
| 动态注入（跨会话事实） | `note_outbound` 登记 + context provider「outbound_facts」（priority 32，全局常驻） | 每轮把**其他会话**的近期出站渲染进 volatile 层——对话隔离只管历史分桶、执行态势全局共享；一次性呈现（本轮快照、下一轮由新事实替换），本会话行与自身行过滤，窗口 `outbound_guard_recent_seconds`（默认 180s）；元决策经 `SituationContext.outbound_facts` 显式携带同一事实块 |
| 执行期安全边界 | `guard_outbound`（挂 execute_send_action） | 仅拦「目标会话回复周期在飞」（反射拿着冻结快照，注入再新鲜也可能差几秒，代答必须拦），本会话回复豁免（thinker==target_scope） |

- **回复所有权单一入口**：`execute_proactive` 与 `execute_reply` 同一 `_active_scopes` 登记协议；
  回复优先门控在 `heartbeat/engine._tick_inner`
- **发送管道会话继承**：发送管道未显式带 session 时从当前思维 scope 继承（`output_tools.
  inherit_current_session`，仅目标基准一致才继承，发给他人不挂本会话后缀）——持久化 scope、
  出站哨兵 target_scope、SSE 帧 chat_id 三处对齐；tool_bridge 对声明 session_id 的频道方法同样注入
- **段分发失败显式化**（`agent/channel/base.py::_forward_via_segment_map`）：无映射段类型与
  send_* 失败不静默跳过——逐段记入失败清单，任一失败整体 success=False 且 error 列明原因；
  message_id 收集尽力而为（无平台 ID 的频道 success 即送达不误判）；qq 频道接入模板
  （`_SEGMENT_SENDERS` 声明 text/image/voice/file）
- **媒体资源与历史**：URL 规则由 `core/path.py` 统一定义。WebUI 本地出站媒体经
  `channels/webui/media.py` 复制到上传目录，大小受 `upload_max_mb` 约束，完成后才返回
  `/api/chat/files/{type}/{name}`；上传附件 URL 也复制为独立快照，源文件覆盖或删除不影响已发附件。
  语音资源使用 audio 目录，HTTP(S) 外链仍由来源方负责有效期；不透传任意本地路径或 API 地址。
  实时帧与发送回执共用 `MediaMessage`；`execute_send_action` 把媒体元数据与说明文字一同保存到
  会话记录，历史接口恢复同一 cid、类型、URL 和说明。前端按 cid 归并实时帧与历史，避免重复。
  媒体元数据不进入模型历史正文；资源发布失败不广播、不报成功。已推送但历史保存失败时回执
  明确返回 `history_saved=false`，不将已发生的投递伪装为未发送，也不建议重复发送。
- **WebUI 聊天广播**：channels/webui 经事件总线推帧（EVENT_CHAT_BROADCAST），web 层订阅桥接
  SSE 订阅者——频道不反向依赖 web 层；健康探针查 `event_bus.has_listeners`

## 防护层

### 入站身份与重复投递

`Everything` 始终从适配器提供的字段生成发送者、频道、群组及消息 ID 标签，标签前缀与正文用
换行分隔，引用预览也位于前缀之外。正文中的 `[uid:...]`、`[channel:...]` 等保持原文，仅表示
用户复制的内容，不能替代真实身份；消息 ID 查询和频道工具激活只读取可信前缀。跨会话内容以
动态通知呈现，具体注入位置及串行处理约定见[思维分册](mind-architecture.md#二回复与工具循环)。

### 回复引用与主动发言

发送工具的 `reply_to_message_id` 优先取目标原文的 `reply_ref`，也接受原生 `message_id`。
长 ID 由 `agent/channel/references.py` 按历史行号与校验值生成稳定短引用。普通历史保留原生
ID 供其他平台操作使用，跨会话通知只展示短引用。两种视图都不改写持久化原文。
短引用仅用于回复，不能代替撤回、表态或检索所需的原生 ID。

统一发送入口先解析真实会话和子会话，再用该目标的消息索引核验引用。已撤回、已被编辑替代、
不属于该会话的原文和编辑事件 ID 均不能作为短引用的目标。核验失败返回
`INVALID_REPLY_REFERENCE`，不会寻找相似 ID、改挂最新消息或另发主动消息。
模型可以核对原文后重新选择。转述只在来源侧解析引用，不向实际收件频道透传来源 ID。

省略引用会改变发送语义的频道用 `ReplyPolicy.cross_reply_hint` 声明跨会话约定，回调仅读取
本地状态。已展示过该会话的可引用来信时，缺少引用返回 `REPLY_REFERENCE_REQUIRED`。
明确另起话题用 `send_message(new_topic=true)`，不结清对方来信。平台存在独立的事件或
引用协议时，可由 `verify_reply_id` 声明哪些原生值需要核对本地索引。默认频道沿用本来的
普通发送语义。媒体与频道专用投递工具经同一入口取得原生引用。

`ConversationData` 传递平台消息 ID，由 `SqliteBackend.append_conversation` 在同一写锁内完成
判重和追加。24 小时窗口内，同 scope、角色、平台 ID 和相同内容的重投只入库一次，比较时仅
忽略系统前缀中生成的到达时间；正文里的时间标签、编辑内容和媒体差异仍参与比较。不同平台 ID
的相同正文是两条消息；无 ID 时不按正文猜测重复。判重失败向上抛出，由受理层有限重试并记录
错误，不能绕过检查直接放行执行。去重不会重写已有消息或引入模型 token。

### 投递标签与回执

`agent/channel/delivery.py` 通过 `core.tags` 统一编码投递事实，标签本身不触发发送：

| 标签 | 取值与含义 |
|------|------------|
| `delivery_mode` | `internal` 内部正文；`channel` 显式频道发送；`auto` 审核后的普通回复；`event` 已交给频道终态事件；`silent` AI 明确选择不投递 |
| `delivery_status` | `pending` 待处理、`accepted` 受理待回调、`sent` 已确认发送；`failed` 失败；`unknown` 回执不确定；`skipped` 明确跳过 |
| `delivery_scope` | 规范会话 scope，包含频道、用户/群与子会话维度 |

发送工具经 `execute_send_action` 返回 `delivery` 标签串。频道必须返回明确的 `success=true`
或 `ok=true`，且不存在错误或 `outcome=unknown`，才能登记回执并写入已发送历史；空结果、
非结构化结果与仅表示排队的结果均为未确认，不应盲目重发。通用投递能力和频道声明
`outbound=True` 的工具在注册表保留投递属性，与内置发送工具共用同批收束和回执检查。
未指定引用只按发起请求时完整可见的原文结算。显式引用可跨同一次执行的工具轮次，通知缩为
进度后仍只结算已观察且唯一匹配的原文。预览不授予结算范围，旧请求派生的任务也不能确认后来
才展示的消息。回执中的 `requested_reply_to`
是调用者的请求，`submitted_reply_to` 是适配器确实提交的原消息或根帖 ID，均不保证客户端呈现引用。
转述型频道用 `resolve_text_relay` 声明实际收件地址和文字。出站层最多转述一次，两边都按原有规则校验。
`relay_from` 表示待处理来信的来源，`delivery_scope` 表示真实目的地。投递只结算前者的已观察输入，
消息 ID 和正文只进入后者的历史。管理页测试同样解析目的地，但不写入对话。
工具失败由注册表按 `call_id` 记录告警。通道详情和已上报的整轮失败摘要保留在调试日志，
独立调用的投递失败及未上报的批次仍记告警。失败计数和恢复判断继续读取实际回执。

平台独立的线程资源名由 `submitted_thread` 表达。文件凭据放 `file_ids`，不作为可引用的消息 ID。
需要查证话题的服务频道在 `prepare_sender` 校验原消息、房间和话题的关系，所有分段复用同一目标。
只有线程回复能力时可按经验证的根帖发送。引用冲突或缺少一致性证据时不自动投到主会话。
一次性回复和主动推送混用时，`methods` 按实际分段列出调用方式。点名只支持一个对象的桥接频道
用 `submitted_mention` 标明提交的对象，`text_mentions` 仅代表保留在正文里的名字。

新频道可声明 `typing_interval` 和 `set_typing` 展示输入状态。由回复生命周期按 `typing_indicator`
统一调用，零表示仅需开始和结束，正数为刷新间隔。中断和取消沿用同一条清理路径。
多段发送复用 `chunk_text`，有字节上限时传入对应的长度计算函数，原生标记和字素不可拆开。

同批已有失败或未确认回执，或生成与执行期间有新私聊或群提及时，后续
`wait_background_tasks` 立即反馈 `WAIT_DEFERRED`，任务本身不取消，AI 可在核对后再次等待。

默认频道由 `think_session` 按当前 scope 绑定，内部反思绑定为空；嵌套执行退出时恢复外层绑定。
不从全局待处理队列猜测频道，跨会话动态感知也不改变路由。`list_sessions` 的 `space` 区分
`internal` 与 `conversation`，内部空间没有默认收件人。

当前思维轮次只认可发送管道登记的同 scope 回执；其他会话、嵌套反思、已结束执行的迟到发送
不会完成本轮答复。模型正文中的标签不构成回执。工具结果裁剪保留投递字段，出站清洗则移除
这些元数据标签。未发送正文的结束判定见[思维分册](mind-architecture.md#end_reply-与产出语义)。

### 出站约束

| 机制 | 位置 | 说明 |
|------|------|------|
| 跨执行体双答防护 | 回复优先门控 + 出站事实面（见上） | 主思维串行，当前会话历史按水位逐轮并入；独立子代理和钩子的出站事实经动态注入与发送边界共同约束 |
| 空会话防护与整合 | `outbound_guard.guard_empty_conversation`（出站层）+ `decisions`（决策层前置判定）+ `sqlite_backend.sweep_empty_conversations`（存量整合，心跳周期触发） | 空会话 = 从未收到过 user 角色消息的会话（AI 主动搭话历史缺陷与一次性通知写入产生）。三层：①出站层——AI 思维上下文向空会话发送返回结构化错误（guard=empty_conversation，hint 引导等待对方先开口或改记待办）；②决策层——PROACTIVE 与工具操作结果投递在进入回复周期前判定空会话直接放弃（心跳日志留痕）；③存量整合——按 `conversation_empty_sweep_interval_seconds`（默认 86400s，0=关）清除空会话的消息/摘要/回复检查点（1h 宽限窗口内的新会话不动，NOT EXISTS 单语句守卫防与首条用户消息竞态）。判定事实源 `conversation_has_user_message`；查询失败 fail-open（行为护栏而非安全边界）。配置 `channel/outbound` 组 `outbound_guard_empty_enabled` |
| 待回复队列毒丸防护 | `is_conversation_scope`（单点判据）+ `PrefrontalCortex.enqueue_reply`/`add_reminder`（校验）+ `pop_next_reply_target`（就地清除）+ `pfc.consume_scope_task`（双队列消费） | 三层防线：①源头——`add_reminder` 拒绝持久化不可路由 scope 的提醒（ValueError，事件降级为不提醒）；②入口——`enqueue_reply` 拒绝非会话 scope 入队（退化为全局短期记忆桶）；③兜底——回复消费点对解析失败或缺频道前缀的队列条目就地清除 + WARNING，任何坏条目最多空转一轮即收敛。投递面守卫（待回复队列/持久化提醒/一次性通知）统一拒绝不可路由 scope |

配置组 `channel/outbound`（enabled / recent_seconds / facts_inject / empty_enabled）。

## GitHub 频道（channels/github/）

仓库动态监听频道：GitHub 事件规范化后走标准入站消息链推送给 AI，并提供 `github_*`
工具面反查与回写。设计取舍见 `projects/anelf-github-channel-plan.md`。

- **接收双模**：`poll`（默认，零公网依赖——Events API + releases/latest 的 ETag 条件请求
  轮询，304 不占限流配额）与 `webhook`（可选，需公网/隧道——HMAC-SHA256 验签
  **fail-closed**（不配 `webhook_secret` 拒绝启动）+ delivery id 去重环 + 有界队列单
  worker 保序，立即 200 规避 GitHub 10s 超时重投）；`both` 并存。webhook 端点经
  `build_router()` 挂 `/api/channels/github/webhook` 并声明 `@self_authenticated`
- **轮询可靠性**：首次轮询只播种不重放历史（PollCursorStore 语义）；游标/ETag 落数据目录
  （`channel_data_dir("github")`，原子写）重启续传；401/404 暂停该仓并向其会话注入一条
  告警（唤醒 AI 转告主人，不轰炸）；限流读 `Retry-After`/`X-RateLimit-Reset` 全局暂停；
  连续 5 次失败熔断 30 分钟；剩余配额低于 `rate_limit_reserve` 暂停轮询
- **事件管线**（`pipeline.py`，两模汇合点）：订阅匹配（`*`/事件族/精确 action 三档）→
  渲染（`events.py` 渲染器注册表 + 未知事件 generic 降级，不做 codegen）→ 优先级调整
  （`priority_boost` / `watch_mentions_of` @提及升级 / `quiet_hours` 降级）→ 分档路由：
  IMMEDIATE 立即唤醒（先冲刷该仓防抖缓冲保时序）、NORMAL 防抖窗聚合（同窗同分支 push
  合并、达 `aggregate_max_events` 拆条）、DIGEST 只计数进缓冲（不写历史，防噪音）
- **会话形态**：每仓一个 GROUP 会话 `group_github:{owner}/{repo}`（历史/记忆按仓隔离）；
  AI 在该会话的回复经 `reply_relay`（`adapter:target`，默认 `webui:web_user`）转述主人
  频道，未配置则如实失败——GitHub 无会话可回，回写是写工具的职责
- **注入防护**：issue/PR/评论正文是外部不可信内容——注入消息一律包裹「不可信」分隔块、
  截断（`body_digest_chars`）并剥图片语法（防 tracking pixel）；AI 因事件诱发的写操作
  走审批门（可按 `channel_id="github"` 配规则）
- **鉴权三形态**：PAT（主，登记 `provider_keys.json` 的 `github` 条目，不落频道配置文件）/
  GitHub App（`app_auth.py`：JWT RS256 缓存 8min → installation token 缓存至 expires_at-60s，
  pyjwt 既有依赖）/ 匿名（60 req/h，轮询间隔自动抬至 900s）
- **工具面**（`tools.py`，组 `github`）：读组 12 个（事件/issue/PR/commit/diff/CI/release/
  搜索/配额/digest/订阅清单）AUTO_ALLOW；写组 4 个（评论/开 issue/打标签/关闭）`sensitive`
  + `allow_write` 配置门控（默认关）；`react` 表情回应敏感但不受 allow_write 限制；
  订阅自助 `subscribe_repo/unsubscribe_repo`（AI 自行增删监听仓，写配置走
  `set_channel_config` 唯一入口，热更生效）。不提供 merge/push/release/delete 高危写
- **每日巡检**：`github_watch.example.json` 复制到 `config/tasks/`（gitignored）即启用
  定时 digest 任务（AI 读 `github_get_daily_digest` 汇总静默事件，有事通知无事记心跳日志）
- **测试**：`channels/github/tests/`（隔离纪律：状态存储类构造接受 `directory` 参数，
  测试一律落临时目录，绝不写真实数据目录）

## Web 消息受理与回执

`POST /api/chat/send` 可携带客户端生成的 `message_id`。相同 Web 会话下，同编号且正文、附件引用、
工作区快照和思考选项相同的请求返回已有状态；编号相同但请求内容不同返回 409。其他频道保留编辑语义。
在用户消息旁查询回执，或调用 `GET /api/chat/receipt` 并传入 `chat_id` 和 `message_id`。
`queued` 表示等待入库，`accepted` 表示已有原消息行，`running` 表示正在处理，`completed` 表示执行完成，
`delivered` 表示有频道确认。重启后未确定的状态标为 `unknown`，应先核对历史、工作回执和外部实际效果。
回执随原行删除；没有落库行的预留在启动时清理超过一天的记录。查询不会重新发送消息。
页面重连、等待期间长时间没有进展或手动查询时，按会话和客户端消息编号合并并发查询。
历史增量无法反映旧行的取消。回执只结算对应输入，较早的未完成来信继续等待；活动执行和
后台委派仍以各自的记录为准。查询失败和 `unknown` 都不会被当成已完成。
