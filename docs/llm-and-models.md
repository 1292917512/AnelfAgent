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

### 工具调用与交错思考

支持工具和推理的模型在工具轮默认回传本轮原生推理。模型自行决定何时思考、调用工具或直接回答。
这项适配不增加模型调用，不指定工具，不调整思考档位。服务端可能将历史推理计入后续输入用量。

- Chat Completions 在原 assistant 消息上回传 `reasoning_content`。支持百炼保留开关的端点在有历史推理时
  自动补充 `preserve_thinking`，显式设置优先。摘要模式用 `encrypted_content` 续推，密文按轮保留。
  正文中的 `<think>` 文本和展示摘要不能替代原生字段。
- Responses 对带推理或工具调用的响应按原顺序回放完整 `output`，再追加工具结果。
  流式调用取完成事件的快照。对返回特殊 ID 的兼容网关，在同一连接上保留原生推理项与调用 ID。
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

工作区和模型配置页共用同一个默认对话模型。每个模型分别保存全局思考档位和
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

Jev 自动调节默认关闭，需要至少两个有区别的可用档位。工作区的开关即时保存到当前模型。
在模型配置页设置 `reply_reasoning_auto_rounds`（正整数，默认 5）。每次回复准备时与召回分级共用一次原生判断。
简短确认按其承接的实际工作判断。只有高把握的简单请求才降低思考，复杂任务可提高思考，
不确定、证据缺失或超时沿用原档位。显式召回策略始终保留。
回复中并入用户的新输入时，首轮的自动降档建议失效，后续请求恢复模型默认档。
手动选择和已有的高档建议继续按原规则生效。系统通知不会触发这一变化，也不额外调用 Jev。

每轮模型调用前按当前配置选择档位。第 6 轮起（上限为 5 时）自动建议失效，重新读取该模型的默认档位，
空值交给模型协议处理。同轮重试不多计轮数，手动档位不受轮数限制。关闭开关会阻止后续轮次使用自动建议，
包括旧客户端提交的 `auto`。中途开启不会补发判断请求，下一次新回复才会获得建议。
任务系统、心跳和 Cognee 使用自己的调用参数。定时任务优先使用调度指定的档位，其次为任务档位，
都未设置时跟随实际调用的模型。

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
- **流式 usage 旁路全字段优先**（`response_parsing.install_usage_tap`/`_merge_sink`）：litellm
  对未收录模型的流式 chunk 会用本地 tiktoken 估算**伪造 usage**（prompt 虚高 ~1.8 倍、completion
  清零、缓存 details 丢弃）；旁路捕获原始 chunk 全量字段，见过原始 usage 即全字段以其为准。
  非流式与 native Responses 路径 usage 透传正常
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
