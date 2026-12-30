# 视觉与能力路由

视觉源框架、视频理解链路、能力提供者路由框架与检索核心域的现状说明。修改 `agent/vision/`、
`agent/capabilities.py`、`agent/retrieval/` 或平台组件包时按需阅读。

## 视觉源框架（agent/vision/）

### 频道和实体接入

频道从 `agent.channel` 导入，实体从 `entities._sdk` 导入。两个入口共用相同的接口和实现。
组件负责连接、鉴权、选流、解码和抽样，核心接收单张静态图片，统一处理源目录、启停、
判变、回看和动态上下文。提供画面不会启动监视、唤醒对话或指定 Anelf 如何处理画面。

```python
from collections.abc import AsyncIterable

from agent.channel import open_vision_stream


async def publish(samples: AsyncIterable[bytes]) -> None:
    stream = open_vision_stream("room-42", display_name="直播间", mime_type="image/jpeg")
    try:
        async for jpeg in samples:
            if stream.enabled:
                await stream.push(jpeg)
    finally:
        stream.close()
```

- `channels.demo` 和 `entities.demo` 调用上例分别得到 `channel:demo:room-42` 和
  `entity:demo:room-42`。使用 `stream.key` 引用来源。同组件重开同名源会替换旧实例，
  旧句柄不能继续推帧或关闭新流。停用、注销或卸载会撤销在途的画面并清空该源缓冲。
- 推送使用 JPEG、PNG 或 WebP 编码的字节，大小、名称与时间约束同下方外部源。
  可在采集和编码前检查 `stream.enabled`，按观察所需频率逐帧等待 `push`。
  `captured_at` 用 Unix 秒，省略时取本地接收时间。并发推送遇忙、停止或被替换时返回
  `None`，成功时回执含 `source`、`path`、`changed` 和原图宽高。
- 组件推帧的 `path` 仅用于临时预览。静态帧可复用文件，未发布的旧帧离开采样窗口和判变基准、
  预览与后台读取结束后可释放。交给工具或对话的文件会保留。组件若要归档，应自行保存输入字节。
- 同一来源承载多场内容时，可传入 `stream_session` 标识场次，换场时重开来源。使用可公开的
  短标识，避免在其中包含签名或票据。标识随帧进入工具回执和动态画面。推送帧携带捕获时间，
  主动读取还提供本地读取起始时间 `read_started_at`，这两个时间点只能说明采集区间。
- 可传入 `read=async_read_frame`，异步函数无参数，返回图片字节或 `None`。
  仅在主动观察或开启监视时调用，同一流串行读取。纯推送流通过 `vision_look` 回看最新采样。
  `stream.watching` 表示此实例是否正在被轮询，`stream.revision` 是最近可预览画面的判变版本。
  `stream.capture_window` 只反映已经发布的最近帧，采集失败、被丢弃或被撤销的帧不会更新时间。
  组件界面可将版本用于刷新预览，值为 `None` 时不请求图片。读取状态不会启动采样。
  特殊设备可实现 `VisualSource` 并通过 `register_vision_source` 注册，示例见
  [本机屏幕](../entities/screen/__init__.py)。只有本机截屏能产生桌面定位引用。
- 短时语音可使用 `await transcribe_pcm(pcm, sample_rate=16000)`。参数是单声道 PCM16LE 字节与实际
  采样率，返回分段转写文本，无语音时返回空串，无可用 ASR 服务时抛出 `ProviderUnavailable`。
  调用复用现有 ASR 优先级和模型协议，临时 WAV 随调用释放，不执行声纹匹配或音频入库。
  需要解码时通过 `ffmpeg_bin()` 获取统一配置。按需取帧和短时听取的组合见
  [AcFun 直播](../channels/acfun/README.md)。

### 外部推送和观察

- Web 的 `POST /api/vision/push`、http_api 频道的同名 POST 和 `WS /api/vision/stream`
  使用 `push_external_frame` 接收 Base64 图片。外部端点只写入 `external` 命名空间。
- **外部源回看** 以 `source="project-ui"` 推入第一帧后，Web 与 AI 可列出 `external:project-ui`，
  用 `vision_look(source="external:project-ui")` 查看最新帧、尺寸与采集年龄。外部图片无本机桌面定位引用。
  名称最长 64 字符，支持文字、数字、空格、点、下划线、@ 和短横线。传静态 PNG、JPEG 或 WebP，
  格式需与 MIME 匹配，单帧限 20 MiB、4000 万像素。时间填 Unix 秒，不得超前本机时间一分钟。
  缓冲最多保留 64 个外部源，满后淘汰最久未接收的源。停用记录独立保留，重新启用后等待新的推送。
- **buffer**（分源判变）/ **watcher**（轮询循环）/ **capture**（帧契约 + 分块 dHash）/ **context**
  （变化驱动注入 + 注入轨迹）：视觉状态行与变化帧经 vision provider 注入（vision_context_inject
  可关），按会话与执行请求独立记录已见帧。首次读取或内容变化时最多补充三个源的画面，
  后续轮次优先补齐未呈现的源，再轮换变化的来源。同一请求不重发已呈现的静态帧。轨迹仅存内存，最多保留 200 个请求。
  提供者可通过 `ProviderSnapshot.on_presented` 接收本次成功模型请求中呈现的媒体下标，仅同步更新内存。
  预算淘汰、预览或调用失败不会触发回执。只送达文字时回执为空集，切换到支持图片的模型后仍可补图。
  画面引用按最终请求核对，包括复用历史图片和拒图重试。回执表示请求携带了该输入，不代表模型已正确理解。
  推送源以本地收帧时间判活，十分钟内仍在收帧的静态画面保持活跃。每个源按捕获时间维护最新采样。捕获时间相同再比较本地接收时间，
  两者均相同时按进入管线的先后排序。状态行分别展示采样年龄和画面变化年龄。
  迟到帧可在有界历史内查询，静态采样刷新画面年龄，同一请求的图片去重以最近的内容变化为准。
  判变同时比较局部梯度、色块和屏幕定位信息。静态轮询核对像素指纹和原图文件后复用图片与定位引用。
  监视间隔参数只覆盖当前源本次监视（1–60 秒），传 0 恢复读取全局配置。停用源会等待监视结束。
- **本机取景** 用 `vision_look(monitor=2, region=[80,40,160,64])` 观察副屏原图内的局部像素。
  monitor 从 1 开始，0 表示虚拟桌面，省略时使用配置。也可用 `active_window=true` 截取当前前台窗口
  所在的屏幕矩形，默认在整个虚拟桌面内求交，画面仍可能包含浮层或遮挡。无法定位时停止。
  显示器选择仅对本次有效。返回的 `image_size`、`frame_ref` 可直接用于桌面定位，见 [操作](operations.md)。
- **控件回看** 始终独立捕获控件所属的原窗口。成功时返回 `isolated_window=true`，后续引用沿用该窗口的
  坐标、进程实例和遮挡检查。此约束随帧传递，其他主动观察仍遵循用户选择的分享范围。
- **仅分享指定窗口**。操作页开启后，屏幕源的主动观察、监视和动作回看共用同一个窗口绑定。
  省略显示器参数，禁止单独指定桌面裁剪。Windows 用 PrintWindow，macOS 用系统单窗口截图，
  X11 需要已有 XComposite 重定向。独立捕获返回 `isolated_window=true`。
  收窄和解除范围都清空屏幕环并撤销在途捕获。局部校验样本仅留在本机内存，
  回看时中途取得的画面不进入对话、文件和视觉缓冲。
- **工具**（vision 组，deferred bootstrap 激活）：vision_look/watch/sources + 生成系列
  （recognize_image/recognize_video/generate_image/edit_image/generate_video 常驻 always + 任务管理
  与 vision_config 配置工具 core）
- **视觉源激活体系**（`framework.py` disabled_sources/set_enabled + `vision_source_set` 工具）：
  持久化启停（vision_disabled_sources 配置，热读取）——停用即 watcher 拒启/vision_look 拒取/
  上下文注入排除/外部推送拒收；AI 与 Web 页签同源开关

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

当主模型声明 `supports_vision` 并接受对应格式时，入站图片直接进入所属 user 消息。
`recognize_image(provider="auto")` 根据本次执行的实际接收模型决定是否直接交付原图。
工具执行层将可接收的图片追加到本批全部 tool 回执之后，供主模型直接分析，省去额外识图请求。
同一请求内的图片可直接复用。接收能力随工具调用作用域传递，调用完成、异常和取消时恢复。

入站图片、工具图片与 provider 画面共用 `agent/context/media.py` 的内容块组装，底层沿用
`agent/llm/image_utils.py` 的异步读取、下载与尺寸优化，不用文字识别结果替代原图。工具返回的
内联图片在文本预算加工前提取，Data URL 与图片编码不在 tool 文字回执中重复携带。
同批图片按工具调用顺序标注来源，每项最多六张不同图片，超限在回执标明数量。环境画面与当前
请求中的原图一起去重，最多新增三张。遇到重复或加载失败时只补一次空位，恢复原顺序并标注图名，
不再为补位额外下载远程图片。敏感工具图片仅供当前推理，快照和续跑记录中使用占位。
同一次内容块组装中重复来源只准备一次；加载后的相同图片按当前消息中的图像内容去重，不使用持久化的路径去重表。
同一路径内容变化会呈现新图，压缩后已无原图时允许重新加载；既有消息不因去重被修改。

`vision_format` 决定原图传输格式。支持 Base64 时优先读取或下载后内联。仅支持 URL 的端点
只接收 HTTP(S) 链接。本地文件和内联图片保留可供后续识别的引用。下载失败仅在端点声明支持
URL 时保留原链接直传，并说明图片未经本地验证。模型侧图片读取与下载上限为 32 MiB。

当主模型无法直接接收该图片，或调用方显式指定提供者时，`recognize_image` 走辅助识别链。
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

启用视觉模型的 `supports_video` 才能接收视频。`list_video_understanding_models()` 提供
符合条件的配置 ID，没有候选时跳过读取和下载。整段视频上限为 256 MiB，本地和远程共用
体积限制，网络读取还受总时限约束。直播持续观察应使用抽样帧接口。

`ModelAPI.describe_video` 复用模型配置和候选顺序。模型客户端按协议发送原生视频内容块，
Anthropic 兼容端点使用 `/v1/messages`，其他兼容端点使用 `/chat/completions` 的
`video_url`。视频内容块无法经过当前 Responses 转换层。端点不支持、响应截断、拒绝或
内容为空时按识别失败处理。MiniMax 视频理解使用支持该能力的 Anthropic 兼容端点。

`recognize_video` 显式声明媒体类型，支持无文件后缀的下载链接。组件的
`run("understand", **kwargs)` 收到 `is_video=True` 时应按视频处理。只支持图片的组件
抛出 `CapabilityNotSupported`，允许路由按规则跳过。

## 生成任务和文件保存

视频生成复用模型配置中的媒体协议。服务端已发放任务号后，轮询超时、查询异常或完成后暂缺
下载地址均返回 `outcome="unknown"` 和 `retryable=false`。将回执中的 `task_id` 和
`model_id` 一同交给 `query_video_task` 以查回原任务。即使调整了模型顺序，也只访问指定配置。
仅远端明确报告生成失败时才按切换规则选择下一候选。取消本地等待不会自动重提任务。

模型客户端与工作区工具共用 `agent/utils/media_files.py` 保存产物。远程图片和视频分块写入，
写完后原子发布。多张图片保存失败时，结果保留 `file_paths` 和从 1 开始的失败序号
`failed_indices`。`outcome="generated"` 表示远端已生成，请检查本地存储、下载链接和已有文件。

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

### 配置边界

- 模型管理统一维护协议、地址、凭据、能力、模型排序和按类型切换策略。只使用模型时，
  视觉和声音页保留自动即可。`agent/model_provider.py` 中的 `models` 提供者复用
  `ModelAPI`，任务管理等低层操作复用同一模型执行器。媒体域只保留操作参数和结果映射。
- 扩展若已有独立的识别或合成能力，通过频道或实体 SDK 的 `register_visual_provider` /
  `register_sound_provider` 接入。`CapabilityProvider` 声明名称、能力集合、配置状态、
  状态详情和执行方法。注册归属由 SDK 记录，模块卸载时只撤销本组件的注册。
- `CapabilityRouter` 的默认顺序是 `models` 在前，随后是声明了该能力的组件。
  指定提供者只执行该提供者。配置覆盖项为按能力索引的非空名称数组，去重后保留顺序。
  清空覆盖恢复自动，格式错误经 `config_errors` 展示并停止该能力的自动选择。
  `priority_key` 指示所属配置，`models` 的状态详情只展示类型、候选 ID、视频子集和切换开关。

状态接口区分 `defaults`（自动发现）、`overrides`（显式配置）与 `chains`（生效链）。
界面只回写覆盖项，修改一种能力不会冻结其他能力的自动发现；恢复自动即删除该覆盖项。
提供者返回失败字典与抛异常同样属于失败，不能被路由器包装成成功。显式指定的提供者失败时
返回原有诊断；结果声明 `outcome=unknown` 时保留任务编号并停止回退，避免重复创建远端任务。
自动模式先跳过未配置或不支持本次操作的提供者。调用失败后，模型管理页对应类型的开关
同时决定是否尝试下一模型或下一提供者。图片和视频理解使用视觉识别策略，音色管理使用语音合成策略。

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
