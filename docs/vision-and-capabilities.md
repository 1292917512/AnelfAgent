# 视觉与能力路由

视觉源框架、视频理解链路、能力提供者路由框架与检索核心域的现状说明。修改 `agent/vision/`、
`agent/capabilities.py`、`agent/retrieval/` 或平台组件包时按需阅读。

## 视觉源框架（agent/vision/）

- **framework**（VisualSource 基类 + 注册表）：来源组件化——`entities/screen`（mss 截屏）等经
  `_sdk.register_vision_source` 接入，外部帧经 `framework.push_external_frame` 统一入口汇入
  缓冲（三个门：web 端 POST /api/vision/push、http_api 频道 POST /api/vision/push 与
  WS /api/vision/stream 持续推流，契约一致）
- **外部源回看** 以 `source="project-ui"` 推入第一帧后，Web 与 AI 可列出 `external:project-ui`，
  用 `vision_look(source="external:project-ui")` 查看最新帧、尺寸与采集年龄。外部图片无本机桌面定位引用。
  名称最长 64 字符，支持文字、数字、空格、点、下划线、@ 和短横线。传静态 PNG、JPEG 或 WebP，
  格式需与 MIME 匹配，单帧限 20 MiB、4000 万像素。时间填 Unix 秒，不得超前本机时间一分钟。
  缓冲最多保留 64 个外部源，满后淘汰最久未接收的源。停用记录独立保留，重新启用后等待新的推送。
- **buffer**（分源判变）/ **watcher**（轮询循环）/ **capture**（帧契约 + 分块 dHash）/ **context**
  （变化驱动注入 + 注入轨迹）：视觉状态行与变化帧经 vision provider 注入（vision_context_inject
  可关），按会话与执行请求独立记录已见帧。首次读取或内容变化时最多补充三个源的画面，
  后续轮次补齐尚未呈现的源；同一请求不重发静态帧。轨迹仅存内存，最多保留 200 个请求。
  外部推送以本地收帧时间判活。每个源按捕获时间维护最新采样。捕获时间相同再比较本地接收时间，
  两者均相同时按进入管线的先后排序。状态行分别展示采样年龄和画面变化年龄。
  迟到帧可在有界历史内查询，静态采样刷新画面年龄，同一请求的图片去重以最近的内容变化为准。
  判变同时比较局部梯度、色块和屏幕定位信息。静态轮询核对像素指纹和原图文件后复用图片与定位引用。
  监视间隔参数只覆盖当前源本次监视（1–60 秒），传 0 恢复读取全局配置。停用源会等待监视结束。
- **本机取景** 用 `vision_look(monitor=2, region=[80,40,160,64])` 观察副屏原图内的局部像素。
  monitor 从 1 开始，0 表示虚拟桌面，省略时使用配置。也可用 `active_window=true` 截取当前前台窗口
  所在的屏幕矩形，默认在整个虚拟桌面内求交，画面仍可能包含浮层或遮挡。无法定位时停止。
  显示器选择仅对本次有效。返回的 `image_size`、`frame_ref` 可直接用于桌面定位，见 [操作](operations.md)。
- **工具**（vision 组，deferred bootstrap 激活）：vision_look/watch/sources + 生成系列
  （recognize_image/recognize_video/generate_image/edit_image/generate_video 常驻 always + 任务管理
  与 vision_config 配置工具 core）
- **视觉源激活体系**（`framework.py` disabled_sources/set_enabled + `vision_source_set` 工具）：
  持久化启停（vision_disabled_sources 配置，热读取）——停用即 watcher 拒启/vision_look 拒取/
  上下文注入排除/外部推送拒收；AI 与 Web 页签同源开关
- **生成能力组件**经 `_sdk.register_visual_provider` 接入

## 图片生成协议与多参考图

`MediaClient` 只负责通用参数、异步读取参考图、HTTP/SSE、凭据、代理和模型超时；
`ImageGenAdapter` 通过 `ImageGenParams` 构建请求并解析结果。平台专属协议由实体经
`_sdk.register_image_adapter` 注册，跟随模块事务回滚与热卸载。MiniMax 新旧图片协议位于
`entities/minimax/image_adapter.py`，配置与参数见[组件文档](../entities/minimax/README.md)。

图片 SDK 和视觉工具统一支持数量、扩展选项与有序多参考图，单图参数保持兼容。工具入口先
校验每个本地路径的沙箱权限，URL/Data URL/组件声明的文件引用交由协议处理；不支持多图的
协议明确拒绝，不静默丢图。模型 `extra_body` 为图片选项默认值，按次 `options` 优先，协议
实现保护标准输入不被扩展选项覆盖。`ImageResults` 保持地址列表兼容，并携带逐图诊断与用量。

图片请求使用模型配置的有限总时限，不叠加固定工具时限；显式工具 `_timeout` 和取消仍然
有效。网络中断或超时后结果未知的生成请求停止模型与提供者回退，防止重复提交；部分成功
保留逐图错误，并只保存成功产物。SSE 由组件汇总后复用同一工具返回契约，不增设后台任务系统。

## 图片输入与辅助识别

图片库 `StickerStore` 经实体 `register_lifecycle()` 托管。运行时先注册实体存储，再注册
向量回填与图片索引 worker；宿主逆序关停时先停 worker、后关库。连接初始化失败或被取消时
关闭尚未发布的连接，避免残留 SQLite 线程阻止进程退出。

主模型声明 `supports_vision` 时，入站图片直接进入所属 user 消息。`recognize_image(provider="auto")`
对本地路径、HTTP(S) URL 和图片 Data URL 使用同一路由：返回原图引用，工具执行层将图片追加到
本批全部 tool 回执之后，供下一轮主模型直接分析，不另起识图模型或后台任务。已在当前上下文中的
图片，包括 OCR、文字提取与细节分析，都由主模型直接处理；仅缺图时才调用工具加载。

入站图片、工具图片与 provider 画面共用 `agent/context/media.py` 的内容块组装，底层沿用
`agent/llm/image_utils.py` 的异步读取、下载与尺寸优化，不用文字识别结果替代原图。工具返回的
内联图片在文本预算加工前提取，Data URL 与图片编码不在 tool 文字回执中重复携带。
同批图片按工具调用顺序标注来源，每项最多六张不同图片，超限在回执标明数量。环境画面与当前
请求中的原图一起去重，最多采样三张。敏感工具图片仅供当前推理，快照和续跑记录中使用占位。
同一次内容块组装中重复来源只准备一次；加载后的相同图片按当前消息中的图像内容去重，不使用持久化的路径去重表。
同一路径内容变化会呈现新图，压缩后已无原图时允许重新加载；既有消息不因去重被修改。

`vision_format` 决定原图传输格式：支持 Base64 时优先读取或下载后内联；仅支持 URL 时直传原链接，
本地文件和 Data URL 无法交给 URL-only 端点，会明确提示格式不支持。下载失败只有在端点声明支持
URL 时才保留完整原链接直传，并说明图片未经过本地验证；否则明确告知未加载。失败不自动另起辅助
识别，也不由框架无限重试。

主模型不支持视觉，或调用方显式指定 `provider` 时，`recognize_image` 走辅助识别链；
`recognize_video` 保持视频识别链。辅助识别将媒体与调用方的分析要求交给提供者，默认
`background=true`，立即返回任务 ID；完成事实通过所属会话的内部通知或主动等待返回。
`background=false` 同步返回识别结果。该选项只影响辅助识别，不改变原生看图路由。
任务复用 `BackgroundTaskRegistry`：`check_background_tasks` 查询，`wait_background_tasks` 等待，
`terminate_background_task` 请求取消；进程关停回收协程，不持久化运行任务。
识图调用不继承整段会话；`prompt` 应说明识别目标和必要背景。本地路径、图片 Data URL 和远程
URL 共用异步准备流程，读取与压缩放工作线程，同次调用的模型回退复用准备结果。支持 Base64
的模型优先接收下载后的图片，仅支持 URL 的模型直接接收原链接；本地图片不会发送给 URL-only 模型。

配置中心 `model/describe` 的 `describe_image_reasoning_effort` 控制辅助识图思考档位，默认 `off`，
空值跟随模型配置；复杂分析可提高档位，SDK 调用可用 `options` 按次覆盖。它不影响主对话的原生
视觉请求。`describe_image_first_response_timeout` 默认 30 秒，限制等待首个有效思考/正文增量；
0 表示只使用模型超时。输出开始后遵循模型空闲超时，不因超过首响应时限中断正常输出。
空结果、输出截断和缺失结束标记均按失败处理，是否换模型由视觉识别的切换开关决定。
日志分别记录图片准备、首响应及模型完成耗时。

辅助识别默认按视觉模型与提供者优先级切换，显式关闭 `model_fallback_vision` 后首选失败即返回。
`vision_provider_priority.understand` 决定提供者顺序。`vision_understand_provider_policy`
按提供者名称保存选项，例如 `{"models":{"timeout":60,"fallback":true}}` 表示给整个内置模型链
60 秒，超时或失败后允许尝试下一提供者。单模型仍遵循其首响应与流式空闲时限。
`fallback=false` 会在该提供者尝试失败后停止跨提供者回退。显式指定提供者时只调用该提供者。
AI 可用 `vision_config(action="set", key="understand_provider_policy.models", value='{"timeout":60}')`
调整。成功回执包含实际提供者与模型标识。内置链的 `model` 是本地配置 ID，
`upstream_model` 是选中配置向供应商请求的模型名。模型内回退的按次原因在 `model_fallback_errors`，
跨提供者回退的来源与首选错误在 `fallback_from` 和 `primary_error`。提供者内部的模型链耗尽时，
`provider_model_errors` 将失败模型及其原因归在所属提供者下。

## 视频理解链路

- **supports_video 能力声明**（`LLMClientConfig.supports_video` + `vision/capabilities._run_video_understand`
  严格候选过滤）：视频识别链**仅投送声明 supports_video 的视觉模型**——整段视频 base64 体积大且
  多数视觉端点不接受 video block，未声明即视为不支持，无声明模型时报配置缺失引导显式开启（不做
  全链喷洒试错）。声明入口三处同源：llm_clients.json / Web 模型编辑器「视频理解」开关 / AI
  update_model_config
- **describe_video 直发 HTTP**（`llm_client.describe_video`）：不经过对话协议层与 litellm——两侧
  转换层都不认识 video block（litellm Anthropic 转换层校验拒绝；Responses 转换层无 video 映射）。
  anthropic 端点原生 video block（/v1/messages），其余端点 OpenAI 兼容 video_url block，端点不支持
  即以 HTTP 错误显式暴露供候选链回退。MiniMax 视频理解仅官方 Anthropic 兼容端点（须挂独立
  anthropic 供应商条目）

## 富媒体上下文注入

- **ProviderSnapshot 携带 `media: List[ContextMedia]`**（core 中立表达，kind=image/audio/video）；
  组装点按 kind 分派（协议物理约束）：clip 文本走 system 消息；image 在视觉模型下集中组 user
  角色多模态消息（image block 仅 user 角色可靠；等距抽样 ≤3 张保头中尾；图在文前），非视觉降级
  为标签；**audio/video 一律降级为标签并入 clip 文本**（litellm 对话转换层不接受这两类 block），
  AI 经既有媒体工具链处理——不静默丢媒体。位置在工具链之后、exec_context 之前，不触碰前缀。
  图片复用统一加载入口；URL 回退只保留一个完整地址的图片块，不把诊断用的截短地址当作图片源
- **ai_desktop 媒体契约**（`entities/ai_desktop/framework.py`）：DesktopModule 的
  `render_media() -> List[ContextMedia]`（默认空）；文本必须自足（降级路径只文本+标签生效）

## 能力路由框架（agent/capabilities.py）

CapabilityProvider 协议（name/capabilities/is_configured/run）+ CapabilityRouter（注册表 +
配置化优先级链 + 失败降级 + 错误聚合归因）。链语义：配置键（JSON 字典 {能力: [提供者]}）显式给出
非空链时严格按配置；否则默认链 + 声明该能力的已注册组件自动入链（即插即用）。

状态接口区分 `defaults`（自动发现）、`overrides`（显式配置）与 `chains`（生效链）。
界面只回写覆盖项，修改一种能力不会冻结其他能力的自动发现；恢复自动即删除该覆盖项。
提供者返回失败字典与抛异常同样属于失败，不能被路由器包装成成功。显式指定的提供者失败时
返回原有诊断；结果声明 `outcome=unknown` 时保留任务编号并停止回退，避免重复创建远端任务。
自动模式先跳过未配置或不支持本次操作的提供者。调用失败后，模型管理页对应类型的开关
同时决定是否尝试下一模型或下一提供者。图片和视频理解使用视觉识别策略，音色管理使用语音合成策略。

- 内部模型利用 = 各领域内置 `models` 提供者桥接 llm_clients.json 对应类型模型优先级链
- 第三方组件经 `_sdk` 注册桥接入同一路由
- **领域分层**：声音/视觉域只提炼能力接口，具体平台由组件实现并登记凭据（见
  [运维分册·组件凭据中心](operations.md)）；无组件/无凭据时链自动降级
- **视觉能力域**：understand（图片/视频理解，视频仅投送 supports_video 声明模型）/ image_gen /
  image_edit / video（生成+任务管理）；配置键 vision_provider_priority / vision_default_* /
  vision_style_presets（vision 组）
- **声音能力域**：tts（一次性合成，实时流式走 agent.tts 注册表互补）/ voice_mgmt / music
  （详见[声纹音频分册](audio-voiceprint.md)）
- **工作区路径统一**（`agent/utils/workspace.py` + `agent.approval.policy.workspace_paths_port`）：
  核心层工具的路径解析/沙箱校验/产物落盘（uploads）统一入口；沙箱准入经端口由 entities.filesystem
  施绑（sandbox_enabled + check_sandbox 组合判定），未施绑时仅接受绝对路径
- 旧媒体库/网络工具配置的残留迁移由 `agent/runtime/config_migrate.py`（bootstrap
  `migrate_legacy_configs` 节点）一次性导入，幂等

## 检索核心域（agent/retrieval/）

联网检索/网页读取/仓库文档/HTTP 请求/文件下载/文档重排序核心化：

- **providers**（能力×提供者矩阵：Provider ABC + SearchCap/ReaderCap/RepoCap/CrawlCap Protocol；
  builtin 轻量抓取、bigmodel、deepseek（Search/Fetch 按次计费）、SearXNG 自托管搜索、
  Crawl4AI 浏览器读取/抓取内置，组件经
  `_sdk.register_retrieval_provider` 接入，可启停；`config_group` 驱动提供者配置弹窗）
- **fetcher**（SSRF 防护与规则路由抓取）+ **extractor**（三层正文提取）+ **robots** + **rerank**
  （rerank 模型链）
- **工具组 retrieval**：web_search/web_fetch/web_crawl/repo_docs/web_request/extract_page_links/web_download
  常驻 always + retrieval_providers/rerank_search core；web_download 注册 timeout=300（AI 参数
  在此范围内生效）
- `web_crawl` 经 CrawlCap 分派，仅可用时装配；支持 CSS 正文区域、CSS 等待和有界滚动，
  不暴露任意脚本与跨调用会话。自托管配置、更新和网络边界见
  [本地检索服务](../deploy/retrieval/README.md)。
- `retrieval_services` 与 Web/CLI 共用部署管理器，写操作返回 ID 并可查询终态；Lifecycle 默认
  后台启动本地服务，缺失环境、部署阶段与结果通过可关闭的动态上下文提供者提示；成功结果保留五分钟，
  提供者只读内存，不执行 I/O，也不写入会话历史。
- 配置统一走 ConfigManager（retrieval_active/retrieval_disabled_providers/
  retrieval_bigmodel_api_key(password)/retrieval_deepseek_api_key(password)/
  retrieval_ssrf_protection，retrieval 组）
- 网络代理统一使用 [核心网络 SDK](network.md)，工具通过 `proxy_mode` 选择全局规则、直连或全局代理。
- **数据面**：`services/retrieval.py` + `/api/retrieval/*` + 视觉/声音能力状态端点；检索页
  （/retrieval）能力×提供者矩阵 + 抓取设置；视觉页「生成能力」页签 + 声音页「生成」页签共用
  `components/common/CapabilityChainPanel.tsx`

视觉预览按来源与帧时间生成资源 URL，停用源不参与预览。视觉配置沿用配置元数据控件，
字符串、JSON、枚举与数值保持声明类型；声音和视觉子页签按需加载。检索连通测试检查提供者
返回的语义错误，同时返回能力、提供者及耗时，HTTP 请求成功不等于检索成功。
