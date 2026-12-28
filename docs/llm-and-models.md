# 模型与 LLM 层

## 模块模型 SDK

实体与组件从 `entities._sdk` 导入 `get_model_api`，频道从 `agent.channel` 导入同名接口。
两者使用同一个进程内 `ModelAPI`，直接复用项目模型配置；不访问本机 Web API，不自行复制供应商
密钥、客户端或回退循环。`get_llm_manager` 留给模型配置管理，普通调用使用此 SDK。

```python
from entities._sdk import NoulQuestion, get_model_api
# 频道使用：from agent.channel import NoulQuestion, get_model_api

models = get_model_api()
reply = await models.chat(
    [{"role": "user", "content": "概括这段文字"}],
    purpose="my_component.summary",
)
text = reply.content
assessment = await models.judge(
    {"message": text},
    {"relevant": NoulQuestion(instructions="这段内容是否与当前任务有关？")},
    native_only=True,
)
audio = await models.text_to_speech(text, voice="configured-voice")
audio_bytes = audio.value
```

- `chat` 支持工具 schema、多模态消息、生成参数和 `stream=True` 流式聚合，复用已有重试、协议路由
  与用量记账；只返回 `ChatResult`，不会执行返回的工具调用、发送频道消息或写入会话历史。
- `describe_images` / `describe_video`、`embed` / `embed_multimodal`、`transcribe` /
  `text_to_speech`、`rerank`、`generate_image` / `edit_image`、`generate_video`、`generate_music`
  覆盖模型配置中的能力类型。结果为 `ModelResult(value, model_id, model)`，携带真实模型归属。
- 不传 `model_id` 时，选择对应类型中排名最高、已启用且支持本次请求的模型。
  模型 → 模型管理中的「失败后按优先级切换」按类型独立保存，下一次调用生效。
  对话和视觉识别默认开启。图片生成与编辑、视频、语音识别与合成、音乐、嵌入和重排序默认关闭。
  开启时失败会尝试下一候选，关闭时返回首选的失败原因。同一模型自身的重试仍遵循其调用策略。
  显式传入配置 ID 时固定该模型；不存在、停用或类型不符直接报错，不隐式换供应商。
  持久化向量索引必须固定嵌入模型，不同模型即使维度相同也不能混用向量空间。
- 媒体调用继承所选模型的凭据、自定义请求头、协议和代理配置，每个候选只尝试一次；
  `ModelCallError.errors` 提供按尝试顺序排列的脱敏错误。取消立即传播，不触发下一候选。
  可选 `timeout` 限制每个媒体候选的完整操作；不设置时沿用客户端自身的请求、流式空闲或任务轮询时限。
- 图片生成/编辑接受数量、有序参考图和 `options`，模型 `extra_body` 提供选项默认值。
  `ModelResult.value` 为兼容地址列表的 `ImageResults`，其 `details` 保存逐图诊断与供应商用量；
  同时透出到 `ModelResult.details`，确保 HTTP SDK 序列化后仍保留这些信息。
  图片请求使用模型配置的有限总时限；已发送但结果未确认时抛 `MediaOutcomeUnknown` 并停止自动
  回退，视觉工具和 HTTP SDK 均保留 `outcome=unknown` / `retryable=false`；HTTP SDK 返回 502，
  调用方不可仅根据 HTTP 状态重试，以免再次生成与计费。
- `rerank` 校验候选索引唯一且属于本次请求、评分为有限数值、结果数满足请求上限。
  空响应、缺项、重复或越界按调用失败处理，遵循重排序类型的切换设置；不把相关性评分当作已校准概率。
- `judge` 接受显式状态和类型化问题，复用判断引擎的候选排序、离线跳过与恢复。
  `native_only=True` 禁止普通聊天模型回退；不设置时遵循判断配置。SDK 不自动注入当前会话，
  调用方按任务提供必要上下文，不跨会话读取隐含状态。判断答案的否定不是故障，不会因答案为否而重试。
- `list_models("vision")` 等接口仅列出按优先级排列的已启用配置 ID，不暴露密钥或发起联网检查。
  带 `supports_vision` 的对话模型自动加入视觉候选。自动选择和指定 `model_id` 都使用
  `routing_types` 判定能力，无需再复制一份视觉模型配置。
  `list_video_understanding_models()` 进一步筛出声明 `supports_video` 的视觉模型。
- 频道与实体均通过所在 SDK 的 `get_model_api()` 使用这些能力。视觉和声音工具默认复用
  同一模型协议和配置，独立组件的选择与模型排序分层，详见[能力路由](vision-and-capabilities.md#配置边界)。
  供应商地址已经写到 `/chat/completions`、`/responses` 或 `/messages` 时，
  切换媒体端点会先移除原操作路径，保留网关前缀。
- `generate_video` 的 `timeout` 覆盖提交、轮询和获取下载地址。生成结果未确认时，
  `MediaOutcomeUnknown.references` 携带已知的本地模型和任务编号。拿到两项后可用
  `await api.query_video_task(**exc.references)` 查回进度，避免重复创建。进程内还可调用
  `list_video_tasks` 和 `cancel_video_task`，传入原 `model_id` 可固定账户。
  HTTP SDK 仅公开生成和查询，见 [HTTP 频道](../channels/http_api/README.md#sdk-模型与工具)。

模型配置管理、调用协议、韧性重试、用量口径与内部辅助调用的现状说明。修改 `agent/llm/`、
`entities/model_control/` 或用量统计时按需阅读；缓存排查见[上下文缓存分册](context-cache.md)。

## 可选工作的原生预判

检索规划由轻量模型生成互补查询、实体和深探建议。若规划要求深探，且同轮原生 Jev 分级
已在未截断的材料上确认需要历史事实和关联（两项概率均达到 `memory_recall_route_confidence`），
直接执行计划。此结论不能取消检索，也不跨会话、轮次或显式策略复用。
其余自动深探与技能评审通过 `agent.judgment.gate.assess_optional_work` 预判。
仅在原生判断已启用并配置服务时调用（本地服务可以无密钥）；未配置、停用、超时、无效答案或不确定时保留原流程，
此入口不走普通聊天模型回退。同一次请求并行回答 Noul 必要性与 Choice 依据类别，共享事实输入。
只有必要概率不高于 `judgment_gate_skip_threshold`（默认 0.1），且「已覆盖／不相关」
依据概率不低于 1−该阈值，才跳过。答案缺失、矛盾或不确定时继续；不把多个概率相乘推算可靠性。
`judgment_gate_timeout` 默认 5 秒，是整体等待预算；`judgment_gate_enabled` 可关闭这层优化，
配置均由 `judgment/core` 配置面供 AI/Web 编辑。

对话补充回忆传入 `candidates` 时改为一次请求内逐条 Choice 判断，只接纳明确有用且选中项概率
达到 `judgment_recall_confidence` 的候选（默认 0.8）。缺失、矛盾或不确定的候选不自动注入；
服务不可用则由调用方沿用本地匹配结果。此阈值不改变首轮深探、技能评审或回复投递规则。
候选保留归属与日期，排除工具回执、模型独白和系统提示；判断结果仅存在钩子观测面。

输入是有界对话事实、会话 scope、已召回内容及其归属标签或技能库状态。
`judgment_evidence_max_chars` 默认 3000，是整个会话证据的共享预算（含 JSON 转义）；
优先保留最新一组用户输入，连续补充不被工具过程或未送达的助手文字切断，再补入近期送达和执行事实；
按字符预算取舍，不以固定消息条数丢弃仍能容纳的短消息，保留身份标签、时间顺序与截断标记。
`latest_user_turn` 标明最新用户轮次，过程文字和工具结果不切断连续补充；该标记不表示请求已被答复。
系统提示与动态注入不冒充用户输入，多媒体只提取文本块，工具调用只取名称与参数摘录。
自动回复审核使用同一窗口，已发送回复通过 `delivered` 标记，不再另复制正文；待审正文保持完整。
审核按受众和用途区分自然回应与内部过程，承接话题的安排可以是回复，文字形式的待执行工具调用
不能当作回复正文。日志中的「事实材料」字符数只统计待审正文与会话证据，不包含问题规则或 token 用量。
`judgment_auto_max_chars` 默认 8000，约束自动判断的整体事实输入，超限不调用模型：
可选工作继续原流程，自动回复不投递。正文不会被截断后当成已完成审核；
自动审核只有在原生 Jev 完整、有效且一致地高置信允许时才补投：适合投递概率和当前用户有效回复
类别概率均须达到 `judgment_delivery_confidence`（默认 0.8）。内部过程、执行总结、其他目标或重复
回复不补投；信息不足、未配置、超时、不可用或无效答案也不自动投递，不影响显式发送工具。
两项配置都可经 AI/Web 热调，不限制显式 `judge` 或 SDK 输入，也不改变完整技能评审的继承上下文。
预判不修改主模型上下文，只决定是否启动可选工作，不替代技能写入决策、手动召回或记忆内容判断。

工作区与钩子页用独立子节点保留结论、依据类别、概率、模型、实际 token 用量与单次耗时；
后续阶段不覆盖判断记录。每次钩子最多保留 8 条判断，随现有进程内历史回收，不落盘保存输入。
后台任务进度同样携带有界判断摘要，AI 可按需查询，不改写稳定缓存前缀。

`judgment_slow_seconds` 默认 3 秒，达到配置值才提示偏慢，独立于请求超时预算。
实际预判在工作区与日志中标注端到端耗时（包括网络），超时继续原流程。模型页「判断 (Jev)」
的「检查连通性」仅 HEAD，零推理；「判断测速」明确提交三题样例并消耗额度。
已选服务的测试不以普通模型或其他原生模型回退掩盖 Jev 故障，
同时显示偏慢警告和是否超出预判预算。单次小样例不代表长输入或高并发下的服务性能。

设计依据：[并行问题](https://docs.typesafe.ai/patterns/fan-out)与
[模型已知边界](https://docs.typesafe.ai/model-jaggedness/jev-1.13)。窄判断交给 Jev，
算术、期限、调度和权限留在确定性代码；复杂检索的查询生成保留在轻量模型，不增加每轮无条件判断。

## 账号供应商

### 在本机接入 ChatGPT

1. 从运行 AnelfAgent 的电脑用 `localhost` 或 `127.0.0.1` 打开 WebUI。进入「模型 → 模型配置 → 添加供应商」，填写唯一的供应商 ID（例如 `chatgpt`），API 类型选择「ChatGPT · 官方账号登录」。无需 API Key。若有多个账号或工作区，分别添加供应商并设置容易辨认的名称。
2. 点击「使用 ChatGPT 登录」，在系统浏览器确认账号、工作区与套餐授权。五分钟内完成本机回调。登录成功后检查「已授权使用套餐」。若只授予了身份权限，可点击「重新授权 ChatGPT」。
3. 点击「浏览远程模型」，从官方目录选择并添加。名称形如 `chatgpt/<slug>`，请求时使用原始 `slug`。新增和复制的账号模型默认关闭。打开「启用供应商」和需要的模型开关后，这些模型才可参与调用。
4. 如需用作主模型，展开支持工具的模型，点击「设为全局对话模型」。也可保留当前默认模型，在「模型管理」调整候选顺序。供应商详情里的显示顺序仅用于浏览。
5. 如需自动切换，在「模型管理」确认对应类型的「失败后按优先级切换」已开启，并保留合适的普通模型。候选也要满足本次请求的工具和视觉要求。切换会把本次请求上下文交给下一家供应商，可能按对方规则收费。只希望使用当前模型时关闭回退。

### 额度和账号

- 套餐或应用限额触发后，同一连接下所有模型暂停推理。服务端给出 `Retry-After` 时按该时间恢复资格。没有明确恢复时间时，先点「查看用量与限额」，确认后点「恢复尝试」。普通限流和服务临时不可用分别默认等待 60 秒和 30 秒。仅在后续调用时重新尝试。
- 额度回退不改写默认模型。授权、权限、能力拒绝，以及已交付部分输出或已开始联网搜索的请求均停止自动重发。关闭供应商可保留模型设置。若当前默认模型属于该供应商，关闭时改用下一可用模型。重新开启后可以手动选回。
- 退出登录会关闭供应商，尝试撤销远端会话并清除本机令牌。若未能确认撤销，请在 ChatGPT 设置中断开连接。重新登录同一账号会复用该注册。配置内只保存连接标识和开关。账号记录位于当前用户的 `~/.anelfagent/connections/`，Windows 使用当前用户的 DPAPI 保护，其他平台使用仅所有者可读写的文件。不要把这些记录加入仓库或诊断包。
- 该授权只对符合条件的请求生效，不导入 ChatGPT 聊天记录。模型列表和实际权限由 OpenAI 返回。请求使用流式 Responses、`store: false` 和本地上下文，可按模型使用图片、工具调用、推理等级与摘要、回答详略和联网搜索。联网搜索随允许使用工具的调用发送。图片生成、托管 MCP、Code Interpreter、文件搜索、音视频等能力请继续使用相应的独立供应商。

详见 OpenAI [登录与授权](https://developers.openai.com/siwc/token-sharing-open-source/sign-in)、[模型目录与推理](https://developers.openai.com/siwc/token-sharing-open-source/models-and-inference)、[预览限制](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations)和[用量与错误处理](https://developers.openai.com/siwc/token-sharing-open-source/errors-and-recovery)。

### 多设备和应用限额

从不同设备访问同一台 AnelfAgent 服务时，共用该服务的连接。供应商账号登录、注销和模型目录读取只能从服务本机发起。在独立安装上登录时，各自生成本机标识并独立保存授权。单独复制模型配置不会携带登录令牌。

ChatGPT 设置里的名称只用于显示。相同账号和工作区使用同一份已签发的应用注册时，共享该注册的用量设置与限制。当前独立安装在没有本机注册时会申请注册，两个同名条目未必共享开关。详见 [OpenAI 的应用和主机说明](https://developers.openai.com/siwc/token-sharing-open-source)。

| 目标 | 在哪里操作 | 影响范围 |
| --- | --- | --- |
| 临时停用 | AnelfAgent 的模型配置中关闭供应商 | 保留登录和模型设置，所有共用此连接的设备暂停使用它 |
| 清除服务端登录 | 在运行 AnelfAgent 的电脑上打开模型配置，选择该供应商并点「退出登录」 | 所有共用此连接的设备都失去这次授权。清除令牌和展示邮箱，保留应用注册、账号绑定与限额状态，供同一账号重新授权 |
| 限制应用使用额度 | ChatGPT 的「已连接应用的使用限额」 | 调整该应用可用额度，保留登录 |
| 撤销账号侧授权 | ChatGPT → 设置 → 安全和登录 → 登录连接 → 使用 ChatGPT 登录 → AnelfAgent → 管理连接 → 断开连接，确认断开 | 该应用连接需要重新授权，已记录的用量会保留。若要同时清除本机凭据，也请在 AnelfAgent 中退出 |

退出后 ChatGPT 中仍可能显示应用条目。仅登录、未使用套餐的连接有时没有「断开连接」选项。详见 [OpenAI 的应用用量与断开说明](https://help.openai.com/en/articles/20001542-using-your-chatgpt-plan-in-other-apps-and-sites)。不要跨设备复制令牌或凭据目录。

### 新增账号供应商

`agent/llm/providers/` 的 `AccountDriver` 规定授权、状态、注销、恢复、模型目录与对话流。实现驱动后将工厂、端点、协议、能力与用量链接登记到 `DRIVERS` 的 `ProviderSpec`。驱动负责组装受支持的上行参数和解析响应，只有明确允许跨模型重发的错误才设置 `ProviderError.fallback`。对不可重放的输出和服务端工具及时设置 `RequestObservation.replay_blocked`。

`ModelService` 将公开元数据送给模型页，凭据留在驱动内。路由统一依据 `LLMClientConfig.active`、能力要求和既有优先级选模。注册本身不会启动浏览器、发起请求或创建凭据目录。

## 会话选择与模型路由

日常对话在输入框左侧选择模型。「跟随路由」读取聊天回复规则，没有单独设置时沿用全局默认。点选候选只影响当前页面的该会话，切换会话不会改动全局配置。需要长期改动时，在模型选择器中使用单独的设为全局操作，或到「模型管理」调整优先级。规则、优先级和会话选项都只引用本地模型 ID。

### 先确定允许的费用

「模型 → 模型路由」顶部的「允许回退到按量计费模型」默认开启，兼容已有回退逻辑。要避免订阅额度耗尽后自动使用收费 Key，先关闭这个开关，再检查「费用与回退」中的每个连接。

- 账号连接的费用类型由驱动提供。普通 Key 和未知自定义连接默认按量计费。确认由本机推理或包月套餐承担费用后，再将对应连接标为本地或订阅。标记只用于选择，无法修改外部账单或读取剩余额度。
- 「允许后台调用」控制任务、心跳、记忆等后台用途。「允许其他模型回退到这里」控制这个连接能否成为备选。关闭供应商开关会使整个连接退出候选，保留各模型原有开关。
- **费用开关只限制自动回退**。直接指定或排作首选的收费模型仍可收费。手动停用原首选后，下一可用模型可能成为新的首选。需要限定某个用途时，将允许使用的模型按顺序加入列表，并关闭「允许使用列表外的默认模型和备选」。空的封闭列表会阻止没有指定模型的调用。完全不使用某个连接时直接停用它。
- 不同模型的自动切换会把完成任务所需的上下文发送给其他供应商。是否允许自动切换仍由「模型管理」中的各能力开关控制。配置为本地或订阅也要单独判断数据是否适合交给该连接。

### 设置用途和思考强度

在「用途分配」中按用途编辑，支持添加、上下移动、移除候选、指定思考档位和停用规则。停用规则会保留草稿中的顺序，保存后暂时沿用原设置。重置并保存可删除该规则。

| 场景 | 选择顺序 |
| --- | --- |
| 聊天回复 | 会话指定模型 → 聊天回复用途 → 全局默认 |
| 任务、心跳、子代理、记忆等 | 任务、档案或模块原有的显式选择 → 对应用途 → 全局默认 |
| SDK 对话 | 传入 `model_id` 时只请求指定模型，否则按用途及能力优先级选择 |
| 图片、音视频等独立能力 | 沿用原先的类型与能力筛选，自动切换时也检查连接和费用限制 |

首先选择已启用且满足能力的模型。额度暂停、临时故障和已经发出的内容会影响能否继续回退。没有授权、权限被拒和不支持的账号能力均不会自动改用付费连接。后台规则在发送前再次检查，显式选择不能解除后台限制。聊天用途的候选清单不会取代独立媒体能力的候选列表。

已有明确的请求档位和有效的本次回复档位优先。其余请求按用途档位、实际模型的默认设置及对应协议的能力处理。下发前会检查目标模型支持的档位。Cognee 需要能独立配置的通用凭据，登录型连接不会出现在其候选中。

### 回复速度与闪电按钮

输入框里的 ⚡ 只在当前对话模型可用且有加速档位时出现。选择「快速」或「极速」只改变请求的服务等级，思考强度单独选择。加速可能增加套餐消耗或 API 费用，收到更快的响应也不能据此判断计费档位。

| 调整位置 | 生效范围 |
| --- | --- |
| ⚡ → 当前会话 | 当前页面的这个会话和模型。选「跟随模型」撤销该覆盖。正在生成时，从下一次请求开始生效 |
| ⚡ → 模型默认，或模型编辑页 | 保存后供使用该模型且未指定速度的聊天继承。新模型默认标准速度 |
| 模型配置 → 自定义网关 | 先核对网关文档，声明支持的档位并保存。声明能力不会自动开启加速 |

- 官方端点使用供应商声明的可用模型。账号连接再按本机授权和可见目录筛选，目录明确返回空列表时隐藏加速。登录失效、暂停或停用时隐藏按钮。账号明确拒绝某个加速档位后，只在该连接的该模型上收起被拒档位。重新读取目录或重新授权后重新判断。
- ChatGPT 套餐的「快速」在界面上统一记为 `fast`，请求会使用账号目录 `service_tiers` 声明的实际标识（如 `priority`）。以流式回复完成时的服务等级为准。`priority` 和 `fast` 都显示为「快速」，`default` 显示为「标准」，仅收到创建事件不代表加速已生效。
- 自定义 OpenAI 兼容地址即使使用相同模型名，也不会自动开启。用 `speed_modes` 声明可用集合，例如 `["fast"]`。更换端点、协议或远端模型时速度设置重置。高级参数已指定服务等级时，不再叠加闪电选项。未注册速度适配器的供应商不显示此功能。
- `reply_speed` 可设为 `standard`、`fast` 或 `ultrafast`，实际可选值看 `speed_levels`。标准档位不会由此功能添加服务等级参数，供应商仍可按其项目默认策略处理。后台任务、其他模型和跨模型回退不会继承本次加速。
- `speed_fallback` 默认关闭。开启后，只有明确拒绝速度参数、没有产生输出或开始服务端工具的请求，才会在同一模型上去掉加速重试一次。账号授权失败、限流、额度耗尽和普通网络故障各自按原有规则处理。加速遭拒不会自行转给收费备选。
- 在聊天活动或「模型路由 → 调用记录」中核对请求速度、供应商确认的速度和是否降速重试。没有回执时只显示「供应商未确认」。OpenAI 的 [Fast 模式](https://developers.openai.com/api/docs/guides/fast-mode)和 [Ultrafast 模式](https://developers.openai.com/api/docs/guides/ultrafast-mode)适用范围不同，账号许可还取决于套餐及工作区。

### 用智能体管理模型

使用 `model_control` 工具组时，可以直接用自然语言说明作用范围，例如「只把这次回复的后续推理改成高档，速度用快速，其他对话不变」或「把聊天回复的候选限制在主模型和本地备选，禁止回退到按量计费模型」。工具使用与页面相同的供应商控制、模型管理和路由实现。账号操作、跨模型回退、多项设置写入、能力探测等操作遵循宿主审批规则。浏览器中的账号授权仍由本人完成。

| 想做的事 | 工具和使用方法 |
| --- | --- |
| 查看当前选择 | `get_current_model` 区分默认模型与 `active_reply`。用 `list_models(model_name)` 读取配置、可用状态、思考和加速档位 |
| 临时切换 | `set_reply_preference` 可一起传 `model_id`、`effort`、`speed`。只改当前主对话回复的后续轮次，不改排队的用户消息、其他会话或全局配置。空参查询，`follow_routing=true` 取消模型固定，`inherit` 恢复对应档位的继承 |
| 改长期默认 | `switch_model` 切换全局默认。单项用 `update_model_config`。多项用 `patch_model_config`，传入最新 `expected_revision` 和 `changes`，例如 `{"reply_speed":"fast","speed_fallback":true}`。数组和对象整体替换，未指定的字段保留，切勿回填掩码 |
| 管理供应商 | `list_provider_models()` 查看接入类型，指定供应商后读取远端目录。用 `add_provider`、`update_provider` 设置普通连接与密钥引用。用 `provider_action` 查看状态、启停、发起或取消登录、恢复、退出。退出会影响所有共用这条连接的设备 |
| 管理模型 | `add_model` 按目录添加。账号模型初始停用，授权、启用供应商和启用模型为独立操作。`organize_models` 支持复制、改名及展示排序。调用优先级使用 `set_model_priority`。普通接口的 `probe_model_efforts` 可能产生真实费用 |
| 管理回退与费用 | `get_model_routing` 读取用途、费用、各能力开关和版本，传 `history_limit` 可查看最近 1 至 10 条记录。`set_model_fallback` 调整某项能力的自动切换。`update_model_routing` 使用最新 `revision` 局部修改策略，保留其他规则，单条规则设为 `null` 可移除 |

例如，先读取路由版本，再将下面的对象作为 `update_model_routing` 的 `changes` 传入。将示例 ID 换成本机实际模型 ID。这里限制了聊天用途的自动候选和收费回退，直接指定的首选仍按自身计费方式执行。

```json
{
  "purposes": {
    "reply": {
      "enabled": true,
      "models": ["main", "local-backup"],
      "include_remaining": false,
      "allow_metered_fallback": false
    }
  }
}
```

模型编辑从详情取得 `config_revision`，保存时作为 `expected_revision` 传入。页面、AI 或另一设备先保存后，旧版本会收到冲突提示。重新读取并核对后再改，旧接口仍兼容不传版本。模型配置或登录状态变更会通知已连接页面重新读取本机状态，通知中不含凭据或模型配置，也不会主动拉取远程目录。

### 配置和排查

- 在「调用记录」里展开单次请求，查看尝试顺序、跳过或失败原因、实际连接、耗时和已上报的 Token 数。服务进程最多保留 80 条内存记录，界面读取最近 30 条，每条最多展示最后 32 次尝试。重启后清空，记录不写入对话、原始错误、接口地址或凭据。聊天活动和上下文用量会显示成功回退的目标。
- 现有 `llm_clients.json` 无需迁移。未自定义时不要求存在 `routing` 段。通过 `GET /api/models/routing` 读取当前 `policy` 和 `revision`，通过 `PUT /api/models/routing` 同时提交两者。并发编辑返回 409，当前页面保留草稿。保存失败时原有配置继续生效。模型改名、删除会同步更新用途列表。手工编辑的路由格式无效时，热重载保留现有状态。冷启动保护原文件并停止调用，修复后重新加载。
- 普通供应商沿用自定义 URL 与 API Key。编辑时留空或保留掩码会继续使用已保存的密钥。更换主机、端口或协议时，先清除模型上的自定义请求头，再重新输入 Key 或显式选择清除。未设置的环境变量引用也按已有密钥处理。修改同一服务上的路径无需重新填写。
- 远端目录同时返回本地名称建议 `suggested_id` 和是否已添加 `already_added`。同一连接下的远端模型改过本地名称也能识别。不同连接的同名模型可分别配置。
- 新增速度能力时，在供应商模块声明 `SpeedAdapter` 并注册到对应协议或账号，示例见 `agent/llm/providers/openai_speed.py`。适配器负责模型档位、上行参数、回执和明确的拒绝码。账号可通过 `speed_lookup` 缩小可用集合。模型页和工具读相同的能力字段，聊天界面无需自行匹配厂商或模型名。
- 普通接口的协议、默认地址、通用凭据及鉴权头在 `agent/llm/providers/catalog.py` 声明。登录型接口使用 `ProviderSpec` 及 `AccountDriver`。用途、计费和准入约束由 `routing_policy.py` 定义，`model_router.py` 负责选择，`chat_dispatch.py` 负责实际请求、重试与回退，`route_history.py` 记录脱敏结果。新增普通兼容端点可直接在现有协议下配置，不需要增加业务分支。

## 模型配置与管理（llm_clients.json）

- **AI 可全生命周期管理模型配置**：add/update/remove_provider + add/remove_model（CRITICAL 走
  审批面，返回脱敏摘要、密钥永不回显），update_model_config 白名单含 enabled/model、
  model_types（JSON 数组）和 extra_body（JSON 对象，整体替换，{} 清空）；
  list_models(model_name=...) 按需回读可更新配置，更新前后均可核对。add_model 支持 extra_body 初始值。
  Web 经模型页，双路径同 LLMManager 内存态 + 原子落盘即热生效。
  每次修改档案都在管理器的配置写锁内读取现值、校验并提交。磁盘热重载使用同一把锁。
  模型改名同时持久化优先级、默认模型与档案引用，写入成功后在原客户端对象上生效。
- 在供应商详情的模型列表中可调整显示顺序，保存在该供应商的 `model_order`；旧配置沿用注册顺序。
  调用顺序由各类型的优先级控制。模型行的「复制」沿用源配置，可分别指定新的本地名称和远端模型名。
  副本紧随源配置展示，后续可独立编辑。展开模型卡片可重命名本地配置 ID；
  在任务、心跳等位置手动固定的旧 ID 需重新选择。
- 新增供应商或模型在同一管理器内完成重名检查与持久化。供应商的 `api_key` 支持 `${ENV_VAR}`，
  建档时将引用写入磁盘，运行时使用展开值。后续保存经 `_restore_env_refs` 保留匹配的引用。
- 新增同协议模型时填写远端模型 ID 和能力。创建、编辑与批量导入共用后端能力枚举，
  媒体协议选项来自已注册的适配器。新报文格式在对应能力下增加协议适配器。
  远端模型列表提供模型 ID，供应商配置中的能力说明来自当前服务。硅基流动的语音协议为
  `siliconflow`，官方域名可自动识别，使用自定义网关时可显式选用。
- 模型级 `media_protocol_override` 缺省或为 `null` 时继承供应商，空串选择按域名识别，
  非空协议名固定该模型的协议。旧模型条目的 `media_protocol` 与供应商相同时恢复继承，
  不同时保留原覆盖。MiniMax 图片和视频可显式选择 `minimax_v1` 或 `minimax_v2`，
  未区分版本的旧配置沿用原有路由。
- **Token Plan 语音模型**：供应商仍可使用 `api_type: "openai"`，但应将供应商级
  `media_protocol` 设为 `"dashscope"`，并分别把 `qwen-audio-3.0-asr-flash` 声明为
  `model_types: ["asr"]`、把 `qwen-audio-3.0-tts-plus` 声明为 `model_types: ["tts"]`。
  对话兼容 base URL 只承担模型归属和鉴权；ASR/TTS 适配器会从主机根路径调用百炼原生端点。
  TTS 收到的临时音频 URL 会在媒体客户端内立即下载，不把签名地址暴露给上层。
- 实时模型使用 `model_types: ["realtime"]`。千问原生通话将 `realtime_native_provider`
  设为 `qwen`，`realtime_qwen_model` 可填模型配置 ID 或远端模型名。WebSocket 地址默认从
  模型供应商推导，`realtime_qwen_ws_base` 可覆盖地址。多个账号共用远端模型名时填写本地 ID。
  级联模式使用独立的转写、思维和合成流程。
- **热重载 reconcile**（`LLMManager.reload_from_disk` + `_parse_config_data` 启动/重载共用解析）：
  ConfigWatcher mtime 轮询自动 / Web 接口 / AI 工具 reload_model_config 三路径共用——不变模型
  客户端零触碰（保运行时学习状态与连接池），变化经 `update_config` 原地变异（对象身份不变），
  新增构造、删除修正默认并热切换；进程内 save_config 自写触发监听时 diff 为空即 no-op；解析失败
  保留运行中配置（用户可能正在编辑）
- **思考契约声明**：模型配置的 `thinking` 字段声明思考契约（`{"param": 目标字段, "map": 档位映射,
  "on": 开启值, "off": 关闭值}`）。**全代码库对模型名零特判**——LLMClient 只做「读契约填值」，
  不认识任何模型名/供应商；档位能力不写代码，模型该用哪档由配置 `reasoning_effort` 决定

## 调用协议

### 模型标识与请求地址

供应商目录 `providers/catalog.py` 声明 Chat、向量端点与原生 Responses 能力。
每种端点用 `Endpoint` 声明客户端绑定方式、模型前缀和地址转换。桥接 Responses 复用
Chat 契约。对话、向量、能力探测与模型信息查询共用 `ProviderDefinition.model_name`。
端点保留网关前缀，
仅按适配器契约处理已知端点。Anthropic 在基础地址后追加 `/v1/messages`，
Ollama 的原生请求走 `/api`，Cohere 的版本地址补齐对应的 `/chat` 或 `/embed`。
模型列表查询仍使用原连接地址。工具、图片探测以传输层实际携带测试字段并收到成功响应为准，
SDK 静默移除字段时不报告支持。接受参数不等于调用过工具或正确识别图片。
探测未知 Ollama 模型时，仅临时登记零计费元数据，
避免 SDK 在事件循环内同步请求 `/api/show`。能力查询跳过临时条目，正式配置接管后才对外报告。

### 对话协议路由（chat_protocol）

三值语义（`agent/llm/protocol.py` 能力矩阵 + `agent/llm/responses/router.py` + 
`llm_client._should_fallback_from_responses`）：

- `responses` = **绝对走官方 /responses 接口**（openai/azure 一律 native 直连，不支持是配置错误、
  404 原样上抛；anthropic 等无官方端点的 api_type 经 litellm bridge 桥接）
- `auto` = openai/azure 优先 native Responses，端点未实现（404，经 classifier NOT_FOUND 判定）时记
  客户端级标记 `_responses_native_blocked` 并回退 chat_completions（本进程内后续直连；流式路径
  已产出增量则禁止回退）
- `chat_completions` = 传统通道
- base_url 以 `/responses`、`/chat/completions` 结尾时 URL 推断优先于配置（`resolved_chat_protocol`）；
  bridge 的唯一正当用途 = 非 openai 系 api_type 的 Responses 暴露

### 供应商内置工具与本地工具

在模型编辑器中打开账号连接提供的工具开关，或为普通连接填写 `builtin_tools`。每项可以是名称或带 `type` 的对象。清空列表即可关闭自动声明。智能体通过已有的模型配置工具读写同一字段。模型优先级、思考强度和回复速度各自独立。

- 只有带工具目录的对话才应用这项配置。强制本地函数、要求本地工具调用、禁止工具和无工具的内部请求都保留原有约束。仅实际发送的内置声明替换同名本地函数，桥接协议跳过不支持的声明。
- 供应商明确拒绝本次内置声明时，可去掉可选声明，以原来的本地工具目录再请求一次。服务端只读工具正常结束却没有正文或本地调用时也可这样恢复。完整的原生检索回执只在原连接上续用。本地工具仍由模型选择，按原权限和审批规则执行。没有可用的本地检索工具时，恢复目录本身不能证明完成了检索。
- 同一条回复的后续工具轮沿用该模型的降级结果。切换连接、更新模型配置或开始下一条回复后重新判断。恢复后仍然空白时，原模型路由决定是否尝试备用模型，继续遵守用途、优先级和按量计费限制。
- 已输出正文后断流、工具正在执行时中断、拒答、无法确认安全性的执行和手工强制开启的参数都不会按空结果自动重发。用户取消会停止继续请求。
- 「调用记录」和 `get_model_routing` 的历史步骤分别记录下发的类型、收到的事件、降级原因和中间请求用量。事件仅表示供应商报告过工具活动。额外请求可能消耗额度，返回的用量单独计入会话统计，最终上下文占用只使用最后一次回执。

新增供应商时，在 `agent/llm/protocol.py` 的 `BUILTINS` 登记声明类型、对应的回执类型和只读属性。未标为只读的工具默认禁止空结果重发。账号驱动通过 `ProviderSpec.features` 声明可用项，Chat Completions 的参数映射由连接目录的 `chat_builtins` 提供。原生 Responses 使用类型声明。协议选择和同名替换集中在 `builtin_tools.py`，恢复条件与次数集中在 `builtin_recovery.py`。


### 工具调用与交错思考

支持工具和推理的模型在工具轮默认回传本轮原生推理。模型自行决定何时思考、调用工具或直接回答。
这项适配不增加模型调用，不指定工具，不调整思考档位。服务端可能将历史推理计入后续输入用量。

- Chat Completions 在原 assistant 消息上回传 `reasoning_content`。支持百炼保留开关的端点在有历史推理时
  自动补充 `preserve_thinking`，显式设置优先。摘要模式用 `encrypted_content` 续推，密文按轮保留。
  正文中的 `<think>` 文本和展示摘要不能替代原生字段。
- Responses 按原顺序回放推理和调用。同一批内重复的调用 ID 只回放首次出现的位置，
  执行层仍核对全部原始调用，身份冲突时返回错误回执。自定义工具的自由文本原样交给
  实体的 `input` 字符串参数，结果用 `custom_tool_call_output` 与原调用配对。
  流式调用取首个终态的快照。终稿仅补发尚未显示的后缀，有修订时以终稿保存历史。
  Chat 与 Responses 都要求完整批次，取消、过滤、截断、名称缺失和混合了未完成调用的批次不会派发写操作。
  允许提前执行的只读调用仍按有序前缀预取，回收时核对调用 ID 和参数。
  实际服务档位取自终态，只有创建事件的回显时保持未知。
  对返回特殊 ID 的兼容网关，在同一连接上保留原生推理项与调用 ID。
- 结构化 `reasoning_details` 与带签名的 `thinking_blocks` 沿用原协议，避免重复发送纯文本。
  Anthropic 手动思考模式在带工具时合并交错思考与缓存请求头，adaptive 模式沿用服务端行为。

执行链内按实际模型、连接与协议核对来源，切换频道不会清空同一任务的工具链。
切换模型、后台钩子或子代理续跑保留正文和工具回执，剥离原任务专属推理。
网关明确拒收扩展时，只移除被拒的字段并在当前客户端记录限制。排查时同时核对后续请求与工具结果配对，
不要仅凭思考面板或最终回答判断回传成功。

### Responses 网关会话

`services/responses.py` 负责请求校验与生命周期 API，`services/responses_stream.py` 拥有流式执行任务、
有界事件队列与上游连接；路由层只编码 HTTP/SSE。会话以供应商 response ID 为唯一键，查询、
取消、删除和原生续接均使用该 ID，不生成另一套流式身份。无效或过期的上一轮 ID 在发送 HTTP
响应头前返回 404，跨供应商/端点使用返回 403。

终态事件先写入会话再发送给客户端，completed/failed/incomplete/cancelled 不得被后续事件覆盖。
缺失终态属于失败。取消运行中的流与客户端断流都会取消实际读取任务、关闭上游并等待清理；
原生后台响应继续使用供应商取消接口。活动任务不参与 TTL 淘汰，删除前先停止本地执行。

### 思考等级下发

工作区可为每个会话单独选择模型。每个模型分别保存全局思考档位和
`reply_reasoning_auto`，切换默认模型不改写这两项。工作区默认沿用模型设置，开启 Jev 后隐藏手动控件。
关闭 Jev 并取消「使用模型默认」后，才可选择当前协约支持的档位。只有开关的模型显示开关。
拖动时本地预览，松手后提交一次。手动选择只保留在当前页面的对应会话和模型，
切回默认会清除手动档位，刷新后新消息重新跟随模型设置。
手动档位优先于 Jev。更改会话选择会同步更新同模型的排队消息和正在处理的回复，从下一轮请求起生效。
自定义模型注册到 LiteLLM 时同步 `supports_reasoning`。同一模型名的多条路由共享能力上限，
每条路由仍由自己的开关和协约决定发送哪些档位。排查 Responses 档位丢失时，须核对
LiteLLM 转换后的 HTTP 请求体，仅查看客户端组装的 `reasoning.effort` 无法确认实际下发。
自动生成协约时，原生 Responses 的独立探测客户端会核对最后一次 HTTP 请求携带的档位。
缺失或被改写的档位不计入验证结果，普通对话不启用此检查。
已经发出的请求不做中断。消息正文、历史、稳定前缀和任务参数不携带会话偏好。
切换模型、故障转移和协议降级时，出站客户端按实际模型及协议重新核对可用档位。

### 生成和使用思考协约

启用模型的深度思考后，如果当前协议没有可用协约，思考等级锁定为跟随模型，Jev 开关不可用。
从工作区或模型配置点「自动生成协约（消耗额度）」，会用固定短样例验证七个标准档位，
包括关闭。检测不携带会话或工具，检查最终请求中的参数、有效正文和关闭时是否仍有推理内容。
通过仅代表接口接受了参数，服务商内部是否区分各档强度仍取决于具体实现。

- 工作区只在缺少协约时提供生成入口。模型配置可以重新生成自动协约、手动编辑 JSON 和设置默认档。
- 供应商的「补齐协约」只检测已启用且缺少协约的 Chat 模型，跳过已有协约、停用模型和其他类型。
  同一批最多并行处理三个模型，每个模型最多同时验证两档。保留原有的深度思考和 Jev 开关。
- 每个模型一次写入 `thinking`。参数被拒绝的档位不会加入协约。整批无有效档位、连接或额度异常、
  保存失败、验证期间配置发生变化时，保留该模型的原配置。手动协约不参与自动覆盖。
- 自动协约绑定端点、凭据、模型、请求模板和实际协议。旧版单档验证记录只在连接匹配时迁移。
  旧配置保留已保存的默认档，协约不支持时不向接口传该档位。
- Chat Completions 使用 `thinking` 的映射或开关。开关型只提供开启和协约明确支持的关闭。
  例如 `{"param":"enable_thinking","on":true,"off":false}`。同一个出站值只显示一个选项。
  Responses 仅采纳与其标准字段取值一致的映射。

### Jev 自动调节

Jev 自动调节默认关闭，需要至少两个有区别的可用档位。工作区「仅当前会话」的开关只作用于本会话。修改「模型默认」中的开关需要明确保存。
在模型配置页设置 `reply_reasoning_auto_rounds`（正整数，默认 5）。每次回复准备时与召回分级共用一次原生判断。
简短确认按其承接的实际工作判断。只有高把握的简单请求才降低思考，复杂任务可提高思考，
不确定、证据缺失或超时沿用原档位。显式召回策略始终保留。
回复中并入用户的新输入时，首轮的自动降档建议失效，后续请求恢复模型默认档。
手动选择和已有的高档建议继续按原规则生效。系统通知不会触发这一变化，也不额外调用 Jev。

每轮模型调用前按当前配置选择档位。第 6 轮起（上限为 5 时）自动建议失效，重新读取该模型的默认档位，
空值交给模型协议处理。同轮重试不多计轮数，手动档位不受轮数限制。关闭开关会阻止后续轮次使用自动建议，
包括旧客户端提交的 `auto`。中途开启不会补发判断请求，下一次新回复才会获得建议。
任务系统、心跳和 Cognee 使用自己的调用参数。定时任务优先使用调度指定的档位，其次为任务档位，
都未设置时先参考用途规则，再跟随实际调用的模型。

- 下发载体按 api_type 区分（litellm 行为差异）：openai 兼容通道 extra_body 由 SDK 展开进请求体顶层；
  anthropic 兼容通道直发 body 不展开 extra_body，故填顶层字段 + allowed_openai_params 白名单放行。
  缺少协约时不传额外的思考档位。已有开关型协约且未选档时，使用声明的 on 值
- litellm 暗坑：未收录模型顶层 reasoning_effort 可能被 drop_params 静默丢弃，必须走 extra_body/
  白名单透传
- Responses 路径按实际协议校验档位，通过标准 `reasoning.effort` 下发。
- `agent/llm/reasoning_probe.py` 负责隔离验证，模型管理器负责并发保护和原子提交。
- `agent/llm/reasoning.py` 定义七个规范档位和契约映射。`agent/llm/reply_reasoning.py` 统一计算可选档位及验证范围。

## 韧性与重试

| 机制 | 位置 | 说明 |
|------|------|------|
| 错误分类 | `agent/llm/resilience/classifier.py` | rate_limit/context_overflow/auth/not_found 等分类驱动重试/压缩/回退策略；账户级配额耗尽（如 `Token Plan` / `usage limit`）不做无效退避，直接进入候选回退 |
| 图片载荷解析恢复 | `agent/llm/image_recovery.py` + `agent/mind/execution/model.py` | 多图请求被拒绝时先隔离可确认损坏的内联图，再按需尝试兼容格式和文字证据。发送副本按图片引用标记缺失位置，同次执行中的新图仍可投送，原图和工具回执保留在执行记录中。 |
| 自适应退避 | `agent/llm/retry.py`（jittered_backoff） | 指数退避 + 抖动 |
| Retry-After 采信 | `retry.py::parse_retry_after` | litellm RateLimitError 携带 headers；支持秒数/HTTP 日期/毫秒变体。退避取 max(服务端指令, 本地抖动指数)；服务端要求 >60s（`RETRY_AFTER_WAIT_CAP`）视为本轮放弃当前候选转回退链 |
| 回退候选消息适配 | `llm_manager._messages_for_candidate` 和 `reasoning_replay` | 非 Anthropic 候选移除缓存断点和签名思考块。发送时核对推理来源与实际出站协议，不改写原始消息链。 |
| 内部调用流式空闲超时 | `llm_manager.chat_with_fallback(stream=True)` + `agent/llm/stream_aggregate.py` | 内部辅助调用（折叠/压缩摘要）可切流式通道：**每 chunk 独立空闲超时**（思考/输出增量都算活动），完全静默才判死；deadline 仅在尝试开始前/重试决策时检查。流式失败同样进错误分类/退避/回退链；聚合含 TTFT 与 usage |

## 用量与观测

主循环读取配置中心的 `llm_stream_enabled`。任务指定的 `_model_id` 由 `agent/mind/model_route.py`
在本地解析，不作为供应商参数。每次请求固定起始客户端，流式调用及其非流式恢复使用同一选择。
任务作用域内的媒体处理与预算使用选中的模型，嵌套会话保持独立。回退成功时，调用记录和
上下文快照按实际响应模型的输入窗口展示。

主调用流式失败后将已失败的客户端与异常交给统一恢复链，沿用错误分类：不可重试的失败
不再对同一客户端补发非流式请求，瞬态失败仍可恢复；模型回退开关、能力筛选、超限窗口筛选
及全部失败时保留原始异常的规则不变。失败记录仅在单次调用内有效，每个新调用仍优先选定模型。
工作区运行中的模型名表示首选模型，完成时以结束事件中的实际模型为准，与同次调用的用量一并更新；
没有模型字段的结束事件保留原名称，按调用 ID 配对，不覆盖并发调用。

候选重试及回退仍然超时时，执行循环给模型一次自主恢复机会。连续两次调用都超时则结束并记录失败。
成功响应会重置超时计数，工具轮次不限时也适用。连续输出截断时最多提示三次续写和一次拆分，
仍截断则结束，不执行残缺的工具调用。

- **用量归属**（`agent/llm/scope_usage.py`）：per-scope 累计 LLM 用量与 turns（`scope_usage` 表
  增量累加），`GET /api/status/usage` 查询。①委托链经 ContextVar 绑定父会话 scope，子代理
  reflect 的用量归属父会话；②`reflect:{uuid}` 一次性 scope 不建统计行（防孤儿行挤爆容量上限后
  新会话用量被静默丢弃）；③scope 解析链：anything.entity_scope > usage_scope 绑定 > 激活上下文。
  会话共用增量批次，每 `usage_stats_flush_every` 次模型调用、回复结束、心跳维护及正常关停时提交。
  由运行时注入批量写入函数，账本先于主库关闭。写入本身失败时恢复该批增量，调用方被取消时先等提交结果，
  防止已提交数据再次累加。成本总览汇总全部会话，`limit` 仅限制列表条数。
- **记账口径归一**：提取层按 `usage_prompt_includes_cache` 判定 prompt 是否含缓存（details 包装/
  DeepSeek 命中字段=含；仅原生 Anthropic 字段=不含），命中率一律 `cache_read / total_input_tokens`，
  scope_usage 累计前补回缓存量，输出 `prompt_miss_tokens = prompt - cache_read` 在两种口径下均成立
- **原始用量优先**（`response_parsing`、`responses.client`）按请求观察供应商原始计数。
  Chat 流的输入、输出和缓存读写可分帧返回，只有携带有效缓存字段的帧才参与口径判定。
  非流式 OpenAI 兼容 Chat 在 LiteLLM 镜像缓存字段前读取原始用量。原生 Responses 流在
  SDK 补算前识别缺失用量。旁路不可用时保留 SDK 解析结果，桥接流沿用其协议转换。
  显式零值有效，缺失或非法计数不等同于零。没有输入数时保留有效的输出量与总数，
  不计算缓存命中率。升级 LiteLLM 应验证两种协议的流式和非流式用量、并发隔离与提前关闭。
- **占用锚点归一**：上下文占用（压缩触发锚 / token 预算提醒 / usage_percent）一律用归一化
  `total_input_tokens`（+completion）——独占口径（原生 Anthropic）下原始 prompt_tokens 不含缓存
  读写，以其为锚会低估占用、压缩触发偏晚；think_loop 状态字段收敛为单一 `last_input_tokens`
- **记账单一权威**：`chat_with_fallback(record_usage=False)` 供主对话路径关闭管理器侧记账——
  主对话每次调用在缓存命中统计与 scope 成本账本双写是缺陷；内部辅助调用（guardian/summarize 等）
  默认仍由管理器记账
- **Responses 路径** `cache_observable` 动态判定（无缓存字段=不可观测，不谎报可测 0%）；
  context_usage 事件键统一 `cache_creation_input_tokens`
- **TTFT 首 token 计时**：`ChatResult.ttft_ms` + EVENT_THINKING_LLM_END——流式路径记首 delta
  到达时刻，与 duration_ms 相减即输出生成耗时（「排队慢」与「生成长」分别可诊断）；非流式为 None

## 内部辅助调用

| 机制 | 位置 | 说明 |
|------|------|------|
| 摘要专用模型与思考档 | `ModelInvoker.summarize_text` + `conversation_summary_model` / `conversation_summary_reasoning_effort`（cache/prompt 组） | 折叠/压缩摘要可指定更轻量模型与低思考档：模型经 `get_enabled_client` 解析（不存在/停用 WARNING 回落默认），effort 走 per-call options（调用方 > 模型配置；不支持思考自动忽略），失败走默认回退链韧性不降级。compressor 前缀复用路径刻意不动（KV 命中是其核心设计） |
| 压缩调用免尾锚点 | `prompt_cache.decorate_messages(tail_anchor=)` / `ModelInvoker.invoke(cache_tail_anchor=)` | 一次性调用（前缀+摘要指令不会再被原样重发）省略链尾增量断点——该断点写入的缓存条目永无读者（纯写入费）；层锚点保留照常吃缓存读。默认 True 不影响 reply/reflect 的增量缓存设计 |
| light_llm 通道 | `agent/memory/dedup.light_llm` 等 | 自动捕获事实与关系、去重合并、检索规划、日期便签归档和反思处理共用「配置中心 → 记忆 → 写入去重」的 `memory_light_model`。重试、失败和回退日志中的 `用途=memory_light_model/…` 标明具体步骤。Cognee 抽取由记忆页单独配置。 |
