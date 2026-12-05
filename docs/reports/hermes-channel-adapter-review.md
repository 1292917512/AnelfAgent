# AnelfAgent 频道适配审查

核对日期为 2026-12-05。AnelfAgent 初次对照时的提交为 `981a5b222b49`，Hermes 使用本地 `.other/hermes-agent` 的 `31cbf71a3168`。本轮回归覆盖 Anelf 当前工作区的修改。结论来自两份源码、项目锁定的 SDK、平台维护方的公开接口与离线回归。账号是否已获批权限及客户端实际展示需要账号侧证据。

## 一、Hermes 有哪些本地尚缺的频道

Anelf 可发现 12 个频道。Hermes 的 [内置平台目录](https://github.com/NousResearch/hermes-agent/tree/31cbf71a31685662a1f589f1fc3dde9813b18a26/plugins/platforms) 有 21 份平台 manifest，另有 [网关内置入口](https://github.com/NousResearch/hermes-agent/tree/31cbf71a31685662a1f589f1fc3dde9813b18a26/gateway/platforms)。“缺少”在下表中表示 Anelf 当前没有能用该协议收发的原生适配器。向外部 URL 发回调、通过工具调用 API、支持同名应用的个人号桥接，都不能证明已有该频道。

| 类别 | Anelf 尚缺的适配器 | 实现时直接影响可靠性的契约 |
| --- | --- | --- |
| 工作群与社区 | Discord、Slack | Discord 需要处理心跳确认、序号与 Resume，读取群内正文还取决于 Message Content intent。Slack Events API 要及时确认、按事件 ID 去重、异步处理，线程回复需保留原线程的时间戳。[Discord Gateway](https://docs.discord.com/developers/events/gateway) · [Slack Events API](https://docs.slack.dev/apis/events-api/) |
| 企业协作 | Microsoft Teams、Google Chat、Mattermost | Teams 主动消息需要已安装应用及有效的会话引用，Google Chat 的同步交互有响应时限，Mattermost 自托管需区分实例地址、WebSocket 事件和 REST 发帖回执。[Teams 会话](https://learn.microsoft.com/en-us/microsoftteams/platform/bots/build-conversational-capability/) · [Google Chat 交互](https://developers.google.com/workspace/chat/receive-respond-interactions) · [Mattermost API](https://api.mattermost.com/) |
| 官方商业消息 | WhatsApp Business Cloud、LINE Messaging API、Twilio SMS | 分别保留业务账号/号码及模板窗口、LINE 的回复令牌与事件重投、Twilio 的入站回调与消息状态。供应商接受请求和最终送达是两个状态。[Meta Cloud API](https://developers.facebook.com/documentation/business-messaging/whatsapp/about-the-platform) · [LINE Webhook](https://developers.line.biz/en/docs/messaging-api/receiving-messages/) · [Twilio 消息回调](https://www.twilio.com/docs/messaging/guides/webhook-request) |
| 开放协议与自托管 | Matrix、Email、IRC | Matrix 对应房间、同步游标和出站事务 ID，若支持加密房间还要保留设备密钥。邮件需分开处理 IMAP 的 UID/UIDVALIDITY 与 SMTP 接受状态。IRC 的身份、历史补取及确认能力取决于服务器协商的扩展。[Matrix Client-Server](https://spec.matrix.org/latest/client-server-api/) · [IMAP](https://www.rfc-editor.org/rfc/rfc9051.html) · [SMTP](https://www.rfc-editor.org/rfc/rfc5321.html) · [IRCv3](https://ircv3.net/irc/) |
| 专用消息系统 | ntfy、SimpleX Chat | ntfy 按主题和消息 ID 恢复订阅。SimpleX 通过项目官方的本地守护进程接入，需保存联系人、群和数据库身份。[ntfy 订阅 API](https://docs.ntfy.sh/subscribe/api/) · [SimpleX Bot 接口](https://github.com/simplex-chat/simplex-chat/blob/stable/bots/README.md) |
| 智能体互通 | A2A | 需实现 Agent Card、消息、任务状态和取消语义。现有内部委派和 HTTP 对话入口不能直接接收标准 A2A 请求。[A2A 规范](https://a2a-protocol.org/latest/specification/) |
| 通用网关入口 | 可配置的入站 Webhook、Microsoft Graph change notifications | Hermes 额外提供的网关能力。Anelf 的 HTTP 对话、出站回调和 GitHub 专用 Webhook 已具备各自的入口。Graph 还有订阅创建/续订、验证令牌和生命周期通知。[Hermes 实现](https://github.com/NousResearch/hermes-agent/tree/31cbf71a31685662a1f589f1fc3dde9813b18a26/gateway/platforms) · [Graph 消息投递](https://learn.microsoft.com/en-us/graph/change-notifications-delivery-webhooks) |

Telegram 是两边直接同名的原生平台。Hermes 的本地终端及 API server 可与 Anelf 的 CLI、HTTP 门户和应用 API 作功能对比。其余 manifest 涉及 WhatsApp Web、Signal、BlueBubbles、Photon，以及依赖特定 CLI 或工作区桥接的 Buzz、Raft。按本次范围，这些接入和仓库外的扩展未列入待补清单。飞书、官 Q、iLink、GitHub 和 WebUI 都有 Anelf 自己的运行时入口。

### 两边都能做的事，设计上差在哪里

| 场景 | Hermes 的做法 | Anelf 现状与可落地改进 |
| --- | --- | --- |
| Telegram 相册 | 按 `media_group_id` 等待同组下载完成，设最大等待时间，再产生一次思考 | Anelf 当前逐条处理媒体。连续发一组照片可能触发多轮，随机触发也会逐条判定。应按账号、会话、话题及相册 ID 聚合，并给延迟或失败附件留出有界等待。[Hermes 相册实现](https://github.com/NousResearch/hermes-agent/blob/31cbf71a31685662a1f589f1fc3dde9813b18a26/plugins/platforms/telegram/telegram_media_group.py) · [Telegram Message](https://core.telegram.org/bots/api#message) |
| Telegram 限流与增量展示 | 按聊天保存 Flood 等待窗口，另有草稿预算和最终交付路径 | Anelf 已按 `retry_after` 等待，单次未知写入停止重试。多任务同时发往一个群时，各调用仍独自等待。优先共享该会话的冷却时间，再考虑接入草稿展示；最终正文仍应经统一发送和历史记录。[Hermes 限流](https://github.com/NousResearch/hermes-agent/blob/31cbf71a31685662a1f589f1fc3dde9813b18a26/plugins/platforms/telegram/telegram_flood_cooldown.py) · [草稿预算](https://github.com/NousResearch/hermes-agent/blob/31cbf71a31685662a1f589f1fc3dde9813b18a26/plugins/platforms/telegram/telegram_draft_budget.py) · [Telegram ResponseParameters](https://core.telegram.org/bots/api#responseparameters) |
| API 并发与恢复 | Responses 入口有逻辑请求标识、终态保存和重放机制 | Anelf 的 HTTP 门户已隔离同一会话的并发等待者，另有独立的兼容 Responses 路由。跨进程重连后取回原执行的最终结果，仍需明确持久化与保留期。只在业务需要时增加这一契约。[Hermes 请求存储](https://github.com/NousResearch/hermes-agent/blob/31cbf71a31685662a1f589f1fc3dde9813b18a26/gateway/platforms/api_server_response_store.py) · [Anelf 对话门户](../../channels/http_api/routes.py) · [Anelf Responses 入口](../../web/routers/v1_responses.py) |
| 通用发送回执 | 最终交付经过可选的投递记录，在尝试前登记、完成后结算 | Anelf 已有出站防护、平台回执和历史写入，可继续补每个分段的最终状态。平台未确认的写入应保留“未知”，按该平台的幂等机制决定能否安全补发。[Hermes 投递记录](https://github.com/NousResearch/hermes-agent/blob/31cbf71a31685662a1f589f1fc3dde9813b18a26/gateway/platforms/base_delivery_ledger.py) · [Anelf 统一出站](../../agent/channel/output_tools.py) |

## 二、群消息与 AI 思考

| 已接收的普通群聊消息 | 默认是否记录到历史 | 思考条件 |
| --- | --- | --- |
| 关闭「仅 @ 回应」 | 是 | 每条都可唤醒，忽略已保存的随机概率 |
| 开启且概率为 0 | 是 | @ 机器人或频道本身支持的定向回复才唤醒 |
| 开启且概率在 0 和 100 之间 | 是 | @ 一定唤醒，其他普通消息按该百分比抽取 |
| 开启且概率为 100 | 是 | 每条都可唤醒，普通消息仍保留真实的提及状态 |

`unmentioned_trigger_percent` 按频道配置，支持小数。抽样使用会话及平台消息 ID，同一消息重复投递会得到相同决定。抽样发生在普通聊天路径，白名单、自身消息过滤、平台去重和已有命令处理仍由各适配器执行。唤醒表示进入思考队列，AI 可结合上下文决定是否公开发言。适用于官 Q、Telegram、飞书、HTTP 群聊，以及已有提及策略的 OneBot、wcauto、Minecraft 本地入口。HTTP 调用方使用 `to_me` 传入指向机器人的事实。

官 Q 默认订阅位已经包含 `1 << 25`，白名单默认留空。要收到普通 QQ 群消息，机器人需在开放平台开启「接收所有消息」，Webhook 还需在控制台选择相应事件。全量事件 `GROUP_MESSAGE_CREATE` 和群 @ 共用此位。QQ **子频道**的全量消息另需私域权限及 `GUILD_MESSAGES`，添加未授权位可能导致网关直接关闭连接。Telegram 群消息可见性取决于 Bot 隐私模式、管理员身份等条件。飞书需开通应用所需的群消息读取权限。[QQ 全量群消息](https://bot.q.qq.com/wiki/develop/api-v2/autogen/event/group_message_create.html) · [QQ 网关权限](https://bot.q.qq.com/wiki/develop/api-v2/dev-prepare/interface-framework/event-emit.html) · [Telegram 群消息 FAQ](https://core.telegram.org/bots/faq#what-messages-will-my-bot-get) · [飞书接收消息](https://open.feishu.cn/document/server-docs/im-v1/message/events/receive.md)

## 三、现有频道逐项审查

| 频道 | 当前覆盖与本地修复 | 边界或后续优化 |
| --- | --- | --- |
| **QQ 官方机器人** | Webhook 验签、WebSocket 心跳/恢复、群和单聊、子频道、媒体及互动。原来群被动回复在第 5 分钟即失效，已改为群与单聊 60 分钟，频道 5 分钟。新概率支持全量群消息。 | 群单条通常 5 次；机器人账号管理员兼任该群群主或管理员时为 50 次。平台还提供群消息私聊回复和 C2C 流式发送，现有统一发送入口未建模这两项。跨进程重启后旧 `msg_seq` 和引用索引仅有远端校验兜底。[群聊发送](https://bot.q.qq.com/wiki/develop/api-v2/autogen/api/v2_groups_group_openid_messages.post.html) · [平台变更记录](https://bot.q.qq.com/wiki/develop/api-v2/changelog.html) |
| **Telegram** | 长轮询、私聊/群、媒体、回调、消息操作。已保留积压更新，修正普通处理器遮蔽编辑和频道帖；论坛与私聊话题分别回到原话题，文本/媒体携带目标和引用。话题被删除会返回失败。完整用户名和官方提及实体可正确识别，表情字符后的 UTF-16 偏移按协议解析。分块中途失败保留成功 ID，超时且写入结果未知时停止重发。去掉完整成员列表、流式草稿等与正常入口不符的能力声明。 | 此次核到官方 Bot API 10.5，仓库锁定 python-telegram-bot 22.8。只按已接通的方法宣告支持。原生草稿会过期，上线需明确定稿和最终发送边界；大群如需更丰富的历史，应先核对平台可见性。[Bot API](https://core.telegram.org/bots/api) · [getUpdates](https://core.telegram.org/bots/api#getupdates) · [话题参数](https://core.telegram.org/bots/api#sendmessage) · [原生草稿](https://core.telegram.org/bots/api#sendmessagedraft) |
| **飞书 / Lark** | WebSocket 与 Webhook、群私聊、文件、富文本、群成员及表情。修复国际版 WS 错走中国域名、连接未建立即报运行、主循环等待线程；按真实连接探活。群聊用官方 `thread_id` 隔离，向原话题逐段回复；音频和视频进入统一发送映射，分块失败保留已发 ID。提及策略热更在下一条事件生效。 | `parent_id` 是引用关系，不能代替话题 ID。当前活动轮用入站消息作为锚，主动回旧话题只使用能确认的锚。SDK 确认与本地处理完成间仍有进程崩溃窗口；进一步保障应使用本地持久收件箱。出站可按逻辑段持久化 `uuid` 对接官方幂等窗口。[接收事件](https://open.feishu.cn/document/server-docs/im-v1/message/events/receive.md) · [回复消息](https://open.feishu.cn/document/server-docs/im-v1/message/reply.md) · [官方 Python SDK](https://github.com/larksuite/oapi-sdk-python/blob/v2_main/lark_oapi/ws/client.py) |
| **微信 iLink** | 长轮询、上下文令牌、文本合批、图片和文件、二维码凭证。修复不同消息 ID 的同文被误删、`group_id` 路由为私聊、群令牌按个人保存的问题。游标按页顺序在本地受理后再保存，跨页连续文本仍可合批。文本分块、媒体说明与媒体本体分别记录已获受理的 client_id。 | 腾讯发布的是客户端实现契约。类型中含可选 `group_id`，实际群收发能力取决于服务端；当前群策略默认关闭。语音/音频出站走文件，回执 ID 使用请求的 client_id。不要把服务端接受或票据存在当作用户已读。[腾讯 iLink 协议](https://github.com/Tencent/openclaw-weixin/blob/main/docs/protocol.md) |
| **GitHub** | Webhook/轮询、仓库事件、优先唤醒、聚合、写回工具。已有 SQLite 收件日志和重放，修复文本夹附件的转述被报告整条成功。 | GitHub 期待 10 秒内确认，失败的 webhook 不自动重投。当前已落本地日志的事件可以重放。公网请求抵达前的中断属于另一段链路，持续高可靠接入要检查远端未成功投递记录。[Webhook 最佳实践](https://docs.github.com/en/webhooks/using-webhooks/best-practices-for-using-webhooks) · [失败投递](https://docs.github.com/en/webhooks/using-webhooks/handling-failed-webhook-deliveries) |
| **HTTP API** | 同步请求、SSE、回调、会话控制、媒体与视觉。修复同一群/子会话并发请求串答，回复、失败和清理按会话与入站消息 ID 匹配。默认回调的 Bearer 只交给该配置地址。群聊可按 `to_me` 与概率唤醒；同步请求仅记录时立即返回 `accepted`。 | 会话级回调仍是一条活动注册地址。多个独立业务接收端应各用独立会话；如果要求重启后投递回调，还需持久化目的地、送达状态与重试策略。[本地接口](../../channels/http_api/README.md) |
| **WebUI** | SSE/WebSocket 共用实时枢纽，支持文本、媒体、会话历史。原实现仅检查网页连接总数。回执现在按实际入队的网页订阅者计数，继续经过原有广播事件。无匹配主题、终态队列已满、仅有桌面连接时均能区分。 | 服务端入队以后，浏览器仍可能断线。现有客户端按 chat_id 过滤，服务端没有逐标签页已读或渲染回执；若产品需要这一语义，应增加客户端显式确认。[实时枢纽](../../core/realtime_hub.py) · [历史与媒体回归](../../tests/integration/test_webui_media_delivery.py) |
| **CLI** | 终端文本、单用户，先检查整条请求的目标和段类型再打印。启动服务的输入与独立终端入口已区分。 | 保持文本能力声明即可。打印回执只证明本机执行了输出。[适配器](../../channels/cli/adapter.py) |
| **QQ OneBot** | 自研入口负责入站解析、白名单、引用、媒体和群通知。普通群消息使用共用概率，撤回和管理通知保留原策略。 | 已有自研发送能力与桥接服务能力分开看。未将外部 OneBot 实现列入官方 QQ 的覆盖统计。[入站处理](../../channels/qq/transport.py) |
| **wcauto** | 自研入口负责群私聊接收、提及识别、附件和本机桥的续传。群聊仅按当条正文识别 @，关闭提及门槛或随机命中时也保留真实的提及状态。触发思考的图片可按配置下载。 | 本地传输先保存序号再异步分发，进程在两步之间退出可能留下缺口。[传输实现](../../channels/wcauto/transport.py) |
| **AcFun** | 通知分类、白名单、逐条处理，单个类别失败与其他类别隔离。 | 通知轮询每类只取第一页。若轮询间隔内新增量超过一页，应追加有界翻页，直到遇到已见水位。缺少可依赖的平台机器人契约，本次只评估本地代码。[轮询实现](../../channels/acfun/poller.py) |
| **Minecraft** | 自研玩家权限、公聊、耳语与游戏命令。普通公聊可抽样，原生快捷命令保持单次执行。 | 发言按长度拆成多个游戏命令，第二段失败时缺少第一段的受理明细。若扩展投递事实，应记录已执行段数及已知位置，避免盲目重发整段。[发送实现](../../channels/minecraft/adapter.py) |

## 四、架构上优先做什么

1. **先区分“平台已推送、进程已受理、历史已落盘”。** 微信的游标已移动到本地受理之后，GitHub 有自己的 SQLite 收件日志。普通适配器调用统一入站并不等价于消息已经持久化。对于有明确重投或续传契约的平台，下一步可复用现有本地日志思路，按账号、会话、平台消息 ID 记录受理状态，在持久落盘后确认；无需为终端和网页状态帧增加这层成本。[统一入站](../../agent/channel/manager.py) · [GitHub 收件日志](../../channels/github/journal.py)
2. **收件和唤醒要能独立观察。** 已在有提及概念的频道复用同一采样函数，未命中的普通消息仍写入会话历史，命中的普通聊天能在后台反思期间排队。排查“群里没回话”时，应分别看平台是否下发、入站是否受理、是否命中触发规则及最后的投递回执。可在现有状态接口增加这些分类计数，无需新建调度服务。[入站采样](../../agent/channel/group_trigger.py) · [Mind 排队](../../agent/mind/perception.py)
3. **出站目标按频道、会话和话题确定。** 新路径始终显式携带频道，旧消息缺频道时只接受唯一目标；多个频道联系人同号时拒绝猜选。群目标缓存与路由缓存一并淘汰。Telegram 的原生话题 ID、飞书的话题 ID 和回复消息 ID 应继续保持独立字段。新增频道应覆盖两个同名群、两个话题、引用其他会话三类用例。[会话模型](../../agent/messages/everything.py) · [频道管理器](../../agent/channel/manager.py)
4. **分清已发、部分已发、结果未知。** 基类的文本和媒体便捷入口保留平台回执与已发 ID，Telegram 避免对结果未知的写入自动重发。后续可将 QQ 已有的 `outcome/retryable` 升为可选公共回执字段，并检查上层历史和 UI 是否展示部分成功的条目。重试应以具体操作的幂等契约为依据。[统一发送](../../agent/channel/base.py) · [QQ 回执](../../channels/qqbot/send.py)
5. **状态和能力应来自可执行路径。** 飞书按真实 WS 连接探活，Telegram 撤下未接入的能力。后续可在现有频道测试里增加“声明能力 → 走正常入口 → 返回可解释结果”的参数化检查，包括媒体类型、字数/字节限制、分页、限流和停机清理。SDK 版本与最新平台版本分开记录。[能力与状态](../../agent/channel/channel_types.py) · [Hermes 平台扩展契约](https://github.com/NousResearch/hermes-agent/blob/31cbf71a31685662a1f589f1fc3dde9813b18a26/gateway/platforms/ADDING_A_PLATFORM.md)
6. **配置可发现性和运行时代码加载可以解耦。** 现有发现流程会先导入 `adapter.py`，再判断频道是否启用，因此未启用的 SDK 仍可能产生导入开销或将缺包记为加载失败。未来可先加载小型配置/界面元数据，启用或热加载时再导入 SDK，并为未配置频道保留管理界面入口；实施前应测量冷启动耗时以确认收益。[发现顺序](../../channels/__init__.py) · [配置注册](../../agent/channel/config.py)

## 五、下次跟进清单

下表只列当前仍待实现的事项，按丢消息、误重发及功能体验排序。可直接用编号接续。缺少的 14 个适配器和 2 种网关入口另见第一节，均留待后续。

| 编号 | 频道与待办 | 离线验收条件 |
| --- | --- | --- |
| 01 | wcauto 连续受理后再保存续传序号 | 模拟收到三条、第二条处理失败后断线。重连从上一条已受理的位置恢复；耗时的媒体请求期间仍能接收 RPC 回执。 |
| 02 | 飞书入站持久化与事件重放 | 模拟 SDK 已确认、Mind 尚未处理时重启。事件能从本地记录继续，同一事件重投只进入一次历史。 |
| 03 | AcFun 通知按类别补取多页 | 上次水位之后有超过两页通知时全部进入本地。中途请求失败后从可恢复的位置继续，无重复。 |
| 04 | 官 Q 重启后恢复被动回复序号和引用 | 针对同一入站消息发送后重启，下一段使用正确的 `msg_seq` 并保留原回复目标。过期、额度已用完均给出明确结果。 |
| 05 | Minecraft 分段发送回执与共用出站记录 | 模拟第三段游戏命令失败，保留前两段已执行的证据。上层能区分部分成功和写入结果未知，供人工或幂等重试决策使用。 |
| 06 | Telegram 相册与同一会话共享限流 | 一个相册里的照片只触发一次思考。模拟两个并发发送收到限流响应，后续发送共同遵守平台给出的等待时间。 |
| 07 | 微信 iLink 群消息的接收与唤醒策略 | 当前群访问默认关闭，已开放的群消息会唤醒。用带 `group_id` 的协议样本覆盖群访问、仅 @ 和普通消息抽样，私聊保持正常。实现前要明确受支持的提及信号，腾讯公开类型只说明存在可选群 ID。[腾讯 iLink 协议](https://github.com/Tencent/openclaw-weixin/blob/main/docs/protocol.md) |
| 08 | HTTP 回调恢复、GitHub 失败投递与 WebUI 送达状态 | HTTP 使用本地模拟接收器验证重启后投递；GitHub 区分已落日志与从未抵达的事件；WebUI 若需确认浏览器已展示，由模拟客户端分别确认入队和展示。 |

## 六、本地验收

验收使用平台样例、真实 SDK 对象、HTTP MockTransport、本机测试服务器、SQLite 和浏览器模拟接口。覆盖面包括 QQ 的 0/100 概率和窗口到期、Telegram 话题及分块、飞书国际域名、微信游标及重复投递、HTTP 同会话乱序返回、WebUI 队列背压和既有频道回归。未使用真实账号、未向平台发送消息。

| 本地检查 | 结果 |
| --- | --- |
| 12 个可发现频道的自带测试，加上频道基类、消息路由、恢复、实时枢纽、网页历史和媒体集成 | pytest **1,519 通过**。3 条弃用警告分别来自飞书 SDK 的时间处理、事件循环及 HTTP 频道的 FastAPI `root_path` 初始化 |
| 桌面和移动端 QQ 设置、凭证表单、概率可见性、保存与连接状态（平台 API 使用模拟响应） | Playwright **6 通过** |
| 前端单元测试 | Vitest **249 通过**，58 个测试文件 |
| Python 静态检查与架构依赖契约 | 变更范围 Ruff 通过。Mypy 检查本轮涉及的 39 个运行时源文件通过。import-linter 9 项契约通过 |
| 前端类型、静态检查和构建 | 两个 TypeScript 配置通过，变更文件 ESLint 通过，Vite 生产构建通过；构建器提示部分既有分块超过 500 kB |

后端复跑使用 `uv run --no-sync pytest -q`，传入 `channels/<id>/tests`、`tests/unit/agent/channel` 以及 Mind 路由、Runtime 投递、存储触发标记、实时枢纽、网页路由和媒体投递的定向测试。浏览器复跑入口是 `web/frontend` 下的 `node node_modules/@playwright/test/cli.js test qqbot/frontend/e2e/setup.spec.mts`。
