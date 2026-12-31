# 运维与实体设施

进程守护、崩溃恢复、重启交接、凭据中心、本地模型资产、操作实体与用户钩子的现状说明。修改
`entities/devops/`、`entities/operation/`、`entities/system/`、`agent/hooks/` 或守护脚本时按需阅读。

## 进程守护与关停

Electron APP、本机 Web 管理、环境安装和发布流程见[启动器说明](../app/README.md)。

| 机制 | 位置 | 说明 |
|------|------|------|
| 主循环停顿取证 | `core/loop_monitor.py` | 独立线程向主事件循环投递探针。超过 30 秒未响应时向进程标准错误输出一次全线程栈，循环恢复后重新布防。排查时先看主线程阻塞位置，再对照同刻各连接和 provider 的日志。 |
| 单实例守卫 | `core/instance_guard.py` + stop.sh / restart.sh | `logs/anelf.pid.lock` 操作系统文件锁防止同一检出双写；存活旧 PID（含升级前实例）拒绝接管，不发终止信号。POSIX 用 `bash stop.sh` 先核实双方项目归属，再依次向守护与应用发 SIGTERM，不能等守护退出才通知应用；共用默认 600s 等待预算，`ANELF_STOP_TIMEOUT_SECONDS` 可调，每 5s 输出等待 PID，超时失败但不强杀。restart.sh 只在停止成功后启动；锁文件不手工删除 |
| 重启看门狗 | `entities/devops/service.py` | 排定关停后 90s 检查，存在 `Lifecycle.shutdown_blockers()` 时每 30s 告警并继续等；只有全部关键资源关闭后才允许 `os._exit(42)` 处理残留非守护线程。关停请求发出后才布防；会话与主调度器也属于必须收尾的关键资源 |
| 崩溃守护与通报 | `start.sh`/`start.bat` 守护循环 + `core/crash_report.py` + crash_recovery | 致命信号退出（SIGSEGV 等，退出码 128+n；SIGKILL/SIGTERM 不重启）自动退避重启（5×次数秒，上限 60s），崩溃状态落盘 `logs/crash_state.json`，连续 5 次崩溃停止拉起防崩溃循环（稳定运行 ≥600s 后崩溃重置计数）；重启后 crash_recovery 消费崩溃状态并关联 macOS .ips 生成崩溃上下文——有回复检查点随中断元消息注入对应会话，无检查点经 PushHub 写全局通知并唤醒一轮思维；状态标记 reported 只通报一次。AI 详情查询走 devops `get_crash_report` 工具 / 面板 `/crash-info` |
| 登录自启（macOS） | `scripts/launch_agent.sh` + `~/Library/LaunchAgents/com.anelf.agent.plist` | 用户级 LaunchAgent：登录时由 launchd 拉起 `start.sh`，只在 `start.sh` 以非零退出后按 30s 间隔重试。`start.sh` 的退出码即契约：应用异常退出码原样返回（交外层重试），Ctrl+C、终止信号、外部结束与崩溃保护上限均为 0（保持停止，等人工处理）。守护收到 TERM/INT/QUIT 立即转给应用并等它关停，`./stop.sh` 仍是真停止（本次登录内不再拉起），登出与关机走优雅关停，`ExitTimeOut` 120s 内不强杀。`PATH` 取自执行 `install` 时的终端环境，工具位置变化后重新 `install`；仅登录后启动，不提供开机未登录即起 |
| 重启交接闭环 | `entities/devops/service.py`（交接落盘 + 宿主重启）+ RestartHandoffWatcher provider | AI 调 restart_app 等可传 `message` 给重启后的自己留言；交接（owner scope / 回复路由 / 留言）落盘 `<data_dir>/restart_handoff.json`（拒绝不写，已排定重复调用仅在留言非空时更新）；成功受理后立即请求宿主关停，由 `on_quiesce` 封闭主调度并通过 `InterruptRegistry` 中断全部在途回复/反思，不等待模型主动 end_reply；执行记录和检查点收尾完成后才释放存储。bootstrap 末尾 provider 消费交接（读即删只消费一次；超 1h TTL 仅清理不投递），延迟 5s 推送「重启成功 + 留言」并唤醒一轮思维。Web/API 重启与手动停止共用上述中断与安全收尾路径，仅不写 AI 交接 |
| 关停预算与存储保护 | `core/lifecycle.py` + `core/application.py` | 先同步触发 `on_quiesce` 封闭工作入口，再前置钩子和逆序清理；关停不新建记忆模型提取，持久化进度交后续心跳恢复。各组件记录开始与结束耗时。默认 45s 总预算只裁剪普通组件；`critical_cleanup=True` 的存储即使预算耗尽或外层取消仍等待关闭，失败则保留进程、依赖及实例锁并告警。Cognee 候选工作进程树可撤回并有界回收，不等同于强杀宿主；原生库仍须正常关闭。重复 SIGINT/SIGTERM 不升级强杀；后置解锁只在关键存储全部关闭后执行 |
| Web 绑定 fail-fast | `web/server.py::WebServerService._serve` | uvicorn 绑定失败不苟活——检测 `server.started` 请求优雅关停，半活实例（Agent 在跑而 WebUI 不可达）不再存活 |
| 实时引擎入 Lifecycle | bootstrap 注册 `realtime_engine`（cleanup=shutdown_all_sessions） | 进程退出不依赖 WS 断连的隐式清理；每会话有界（5s）收尾 |
| 子进程看护 | `entities/filesystem/child_guard.py` + shell_background 登记 | 后台命令在数据目录 runtime/shell_children.json 登记子进程与宿主的 PID 和创建时间。启动只回收身份吻合且宿主已退出的任务，关停只回收本实例的任务。身份无法核实时禁止按编号杀进程 |

同步工具关停时等待工作线程退出，避免先关闭其使用的存储；不会继续发起下一轮 LLM。
构建工具在请求重启前再次检查会话停止信号，已中断的构建完成后不会重新拉起服务。

网页运维的「更新并重启」拉取代码后调用 `web/frontend` 的 `npm run build`。构建入口先按当前锁文件增量同步运行和编译依赖，优先使用 npm 缓存，然后生成模块清单并编译。依赖下载或编译失败时，已有页面继续提供服务，可以从运维面板查看构建日志并重试。

macOS 登录自启的登记、查询与撤销：

```bash
scripts/launch_agent.sh install     # 生成并加载 plist；已加载时等同重启服务
scripts/launch_agent.sh status
scripts/launch_agent.sh uninstall   # 停止任务并删除 plist，应用优雅关停
```

## 组件凭据中心（core/provider_keys.py + config/provider_keys.json）

模块经 `register_provider_key` 声明凭据字段或专属授权编辑器，归属从实际注册模块解析。
实体从 `entities._sdk`、频道从 `agent.channel` 接入，核心功能直接使用 `core.provider_keys`。
Web 凭据目录按实体、频道、核心分类为等高摘要卡片；点击后才挂载字段或模块授权编辑器。
实体配置页与频道面板复用同一归属筛选视图。关闭编辑器前保护未保存草稿，保存失败保留输入。
字段只由模块声明，不自动添加 API Key。普通字段显示实际值，敏感字段仅返回掩码；保持原值无需
回填，清除需要显式操作后保存。每张卡片经一次请求原子保存变更，缺省字段保持不变。

通用字段仍写入 gitignored 的 `config/provider_keys.json`，Web、配置文件与 AI 凭据工具共用
单一真源。模块卸载保留已配置值，未登记字段全部按敏感信息处理；重载恢复声明。
自定义授权的存储、状态与接口由所属模块持有，目录不复制 token、不自动发起登录或网络探测。
专属授权条目的 `configured=null` 表示状态由模块编辑器查询，并非未配置。
本地模型资产管理保留在设置页面，不混入凭据列表。

**配置归位原则**：大模型类生成继续走 llm_clients 模型配置；实时/特殊协议的语音等模块凭据只走
凭据中心（dashscope 脱离 llm_clients 扫描，环境变量兜底），非凭据参数（模型名/音色/优先级）留
各自配置组。

**MCP server 凭据**：各 MCP server 凭据以字面量存 gitignored 的 `config/mcp_servers.json`
（stdio 走 env、远程走 headers，配置层不做环境变量展开）。百度小度双 MCP（`xiaodu-iot` 设备
控制 / `xiaodu` 智能终端）共用同一 ACCESS_TOKEN：有效期 30 天、隐式授权过期不可刷新，到期于
DuerOS 控制台（dueros.baidu.com/dbp/mcp/console）重新授权并同步更新两条 entry。

## 本地模型资产（agent/model_assets.py + /api/local-models）

- 登记制资产（id/来源/版本/SHA-256 固定，如 silero_vad、smart_turn）；落盘 workspace/models/
  （AI 工作路径内，文件工具可直接查看）；流式下载 + 哈希校验 + 原子替换 + 进度可查，同资产并发
  请求合并单飞，下载中拒绝删除；直连受限网络自动回退镜像源（model_asset_mirror：auto 回退
  hf-mirror / off / 自定义前缀）
- Web 设置页「本地模型」页签与 AI 工具 `list/download/delete_local_model`（voice 组 core）同一
  管理面——语音端点降级时 AI 可自主补装模型恢复满配
- **运行时安装**：`entities/system/python_service.py::install_packages/uninstall_packages` + 工具
  `install/uninstall_python_packages`（environment 组）；uv 管理环境自动走 uv pip、其余走 pip；
  模型缺运行时依赖（onnxruntime）时面板一键安装

## GPU 模型层启停（voicehub :10096 / face :10097）

模型层启停——进程常驻不死、模型显存可释放、下次推理自动重载（跑大模型前一键腾显存）：

- **GPU 状态/释放客户端**（`entities/audiosync/client.py::gpu_status/gpu_unload`）：GET /gpu/status
  聚合四组件加载态；POST /gpu/unload 走 JSON body {"targets":[...]}（缺省全部）——**必须走 body**：
  query 形态传无效 targets 会被静默当作全部卸载
- **声音页 GPU 卡**（`entities/audiosync/router.py` + ServiceStatus.tsx 插槽）：四 worker 行 +
  全部释放（ConfirmDialog）；查询仅在 funasr reachable 时启用
- **face 引擎释放**（`agent/vision/face/engine.py::unload` + POST /face/engine/unload）：face 独立
  服务，单独释放；/health 的 loaded 字段解析（None=老服务未上报）
- 归因纪律：web 层错误映射一致（未配置→503、服务失败→502）

## 操作实体（entities/operation/）

操作目录包含不可删除的内置桌面动作（`desktop.*`）和 MCP 关联操作（`mcp.{server}.{工具}`）。
注释和启停状态只更新显式传入的字段，一次原子写入。重新关联保留停用状态。若目录损坏，
暂停执行并保留原文件，修复目录后再操作。

- **关联 ≠ 执行通道**：MCP 关联是**语义索引**——把常用工具提升为带注释的一等操作注入操作态势，
  让 AI 在操作语境直接知道「有哪些语义化能力」；**实际执行仍走 mcp:<server> 工具组**
  （activate_tool_group 激活）——不设第二执行通道
- **桌面执行边界**：`desktop.py` 管理独占控制与接管，`desktop_process.py` 管理协议，
  `desktop_worker.py` / `desktop_actions.py` 在独立进程中执行分步输入。输入与后续回看共用控制权，
  跨会话争用直接返回未开始，不排队。`core.process.managed_process` 回收进程树；Windows 使用
  Job Object，POSIX 使用进程组。控制器经 Lifecycle 注册，关停先禁止新动作，再等待输入释放。
- **停止与接管**：实体 SDK 和频道 SDK 均提供 `get_execution_signal()` 与
  `request_execution_stop(scope=..., run_id=..., reason=...)`，共用 InterruptRegistry。
  run_id 只匹配仍在执行的轮次；省略目标时只使用当前上下文。受理停止请求不代表资源已释放。
  `desktop_control(action, revision)` 与 Web `/api/entity/operation/control` 共用控制器；
  stop 停止当前操作，takeover 停止并保留用户控制权，release 交回 AI，不自动重放。
  revision 取自 `operation_status` 的 `desktop.control`，过期请求拒绝执行。
- **用户接管**。Windows 区分物理输入和注入输入。macOS 已授权「输入监控」时，
  只在动作期间监听事件来源，来自执行进程以外的输入会停止动作。
  两种方式都不保存键值或阻止用户输入。缺少权限或平台不支持时，先在操作页显式接管。
  `operation_user_takeover` 控制自动接管，`operation_action_timeout_seconds` 为动作及回看总预算
  （默认 30 秒）。两项均由模块配置注册，Web 与 AI 共用配置入口。
- **执行回执**。记录已发出的输入步骤、工作进程退出、输入释放与后续画面状态。
  `input_outcome` 区分未开始、部分发出、全部发出和结果未知。取消或异常保留
  部分完成信息，输入完成不代表目标应用达到预期。工作进程失联时仅尝试松开本次动作明确按住的键。
  缺少持键记录或释放失败时，`input_released=false`，控制权交给用户，旧控件、截图引用和预览失效。
  请先检查按键、鼠标和目标应用，再交回控制权并重新观察。操作历史在进程内最多保留 50 条。
- **看屏验证联动**：desktop_act(verify=auto/on/off) → `_sdk.vision_look("screen")` 视觉桥——动作
  成功后经视觉工具权限检查再回看。captured 表示取得截图，denied 表示拒绝回看，unavailable 表示未取得，
  业务结果由 AI 判断。回看沿用所见屏幕与区域，局部取景期间换窗口会停止回看。
  将 `vision_look` 或回看返回的 `frame_ref` 连同图片内像素坐标传给 `desktop_act`，局部图以左上角为原点。
  工作进程复核显示器布局、指针定位所需像素尺寸及可用的前台窗口身份，再转换为桌面坐标。
  引用须仍在帧缓冲且不超过 `operation_frame_max_age_seconds`（默认 120 秒）。失效时须重新观察。
  点击、拖动两端及首次滚动会以原始像素的 4×4 分块均值核对局部。移动鼠标后和双击的第二次按下前，
  重新枚举显示器并核对落点。像素一一对应时单点只读目标小块，缩放截图和拖动用同一完整帧校验。
  不传引用时，这些动作使用绝对桌面坐标，必须落在最近一次有效观察范围内。仅移动不要求点击基准。
  `verify=off` 只关闭事后看屏，保留执行前检查。焦点变化会打断长输入并保留部分回执。
  跨平台快捷键用 `primary+s` 等，macOS 对应 Command，其他平台对应 Ctrl。
  滚动按格计，Windows 按 [WHEEL_DELTA](https://learn.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-mouse_event)
  换算。拖动由执行器持有并释放一次鼠标键，分步移动使用 `dragTo(mouseDownUp=False)`。
- **按控件操作**。`desktop_inspect(query="", limit=12)` 读取当前前台窗口的可操作控件，
  按角色或名称筛选，最多返回 24 个。结果提供 `control_ref`、动作和焦点状态，
  遇到系统标记的密码字段会跳过。控件名称属于应用内容。遍历受时间、深度和节点数限制，
  `truncated` 表明可能还有其他控件。观察不附图，不读取输入框的值。
  在同一会话用 `desktop_act(action="press", control_ref=...)` 触发控件，
  或用 `focus` 聚焦，再用 `type` 向已聚焦的可编辑控件输入。
  `control_ref` 与 `frame_ref` 互斥，共用时效配置。停止、接管或服务重启后需重新查询控件。
  执行前按原路径复核窗口、控件身份和动作。发生变化时停止，由 Anelf 决定是否重新观察。
  控件回看独立捕获查询时匹配的原窗口。返回的 `frame_ref` 继续绑定该窗口和进程实例，
  用它点击时还须确认落点没有被其他窗口遮挡。身份无法确认、前台切换、窗口移动或独立捕获失败时，
  保留输入事实，返回 `verification=unavailable`，不附其他窗口或整屏画面。
- **分步确认**。回看在 `operation_settle_ms` 内等待重绘稳定，默认 450 ms，设为 0 可立即取景。
  用最后一帧复核稳定性并只发布这帧。`effect=confirmed` 只确认焦点、开关变化或指针到达，证据见 `evidence`。
  `changed`、`unchanged`、`unstable`、`unknown` 分别表示变化、未变、仍在重绘和缺少证据。
  `target_changed` 相对本次动作原图比较落点，`changed_since_last` 相对视觉源最近观察。
  工具同批内若前一步未获确认，后续 `desktop_act` 返回 `EFFECT_UNCONFIRMED`，可重新观察再规划。
  如先输入后提交，先核实输入到达，再决定是否发送回车。
- **操作页的分享与指路**。选择「选择分享窗口」后在 4 秒内切换到目标窗口。只允许这个进程实例
  的这一个前台窗口，输入须带引用，坐标还须实际命中该窗口。切窗、被遮挡、独立捕获失败或
  应用重启时暂停相关动作，绝不回退整屏。选择「开启只指路」后，只在面板标注原图落点或控件示意框，
  不派发桌面输入。两种模式可组合，覆盖当前进程所有会话，重启后重置。只有用户可以在面板切换。
  切换模式会撤销原定位引用和预览，需重新观察。限制仅适用于本机屏幕源与桌面动作，
  不清除历史消息、既有截图文件，也不限制独立的文件、命令或 MCP 工具。
- **系统接口**。Windows 使用 UI Automation 和 Unicode 键盘事件。
  macOS 的辅助功能授权用于 AX 控件及 Quartz 输入，屏幕录制、输入监控各自单独授权。
  Linux 控件依赖桌面会话的 AT-SPI 和 D-Bus，坐标与键盘输入需要 X11，非 ASCII 文本还需 AT-SPI。
  应用的辅助功能支持可能不同，按需结合取景和回执判断效果。文本输入不会读写剪贴板。
- **按需态势注入**（provider：operation，priority 36）：仅操作活跃窗口内有执行才注入
  （operation_context_window_seconds 默认 600s 滑动续期），静默期零注入；分段预算 + skip-not-stop；
  未关联 server 的工具清单不进注入。已关联项优先展示可用工具，近期回执仅说明执行进度、
  输入释放、回看与结果是否明确，避免把外部工具正文当成系统指令。
- **按需查询**。`operation_status()` 包含桌面状态、最近三次回执及最多 12 个服务、合计 32 个工具名。
  用 `operation_status(server=...)` 查看 `more_tools` 中某个服务的完整目录，按 `next_offset`
  翻页并保留原来的 `server` 参数。翻页或指定服务时会跳过桌面探测。
  `list_operations(query=..., offset=...)` 按关键词查找已关联的操作，每页 16 条。
- **AI 工具面**：desktop_inspect / desktop_act / desktop_control / list_operations / register_mcp_operation / remove / update /
  operation_status（operation 组）

## 实体操作态势注入（entities/_ops.py + 文件/SSH 追踪）

- **持续终端**（`shell_terminal` / `ssh_terminal`）适合需要保留环境、回答交互提示的工作。
  open 可带首行命令，返回的 terminal_id 只在当前会话和当前运行实例内有效。send 发送单行并回车，
  read 按顺序取走新增文本，interrupt 发 Ctrl+C，close 释放终端。list 可找回尚未关闭的终端。
  每次输入按原命令工具重新检查权限。终端不用于输入密码或密钥。不要把收到输入、暂时安静或远端
  断开解释成命令成功。退出码属于整个 Shell，需要逐命令退出码时使用一次性命令。
  每种终端每会话最多 4 个，单实例最多 16 个，每个保留最近 65536 个未读字符，溢出回报
  dropped_chars。心跳回收已结束且五分钟未使用的会话记录，工作中的程序由 Anelf 决定何时关闭。
  本地使用 POSIX PTY 或 ConPTY，SSH 复用连接并新开独立 PTY 通道，互不覆盖一次性命令目录。
- **本地命令**（`core/process.py`、`entities/filesystem/foreground.py`）按进程组或 Job 回收子进程。
  Shell 和 Python 前台执行使用文件分流，按块处理长输出，保留首尾和可读取的全文路径。
  中断和超时返回已收到的内容并标记结果未知。后台命令到达预期时长只提醒，由 Anelf 决定是否终止。
  `run_shell_command` 的 `shell` 参数只选本次解释器，`work_dir` 相对工作区或为绝对路径，
  显式指定时不改后续工作目录。省略时沿用会话上次确认的目录，失效或超出已启用的沙箱时重置。
- **命令退出状态**（`entities/_command.py`）由本机 Shell、Python 进程与 SSH 共用。
  `run_shell_command` 和 `ssh_exec` 默认只接受退出码 0。查询命令有明确的其他正常状态时，
  可用 `expected_exit_codes` 声明额外退出码，实际值仍在本机 `returncode` 或远端 `exit_code` 中。
  退出码只说明进程的退出状态，复合命令还需核对各步输出与产物。停止等待 SSH 会关闭本次通道，
  远端进程是否退出仍需核实。SSH 连接名按实体配置解析，本机 SSH 客户端使用自己的主机配置。
- **操作回报装饰器**（`ToolOp` / `track_ops`）：工具执行后把操作事实（scope/工具/目标/成败/耗时）
  回报给实体的态势追踪器；实体侧以 `track_fs_op`/`track_ssh_op` 绑定，单点接入。
  失败判定复用 `core.tool_results`，退出码与 stdout/stderr 证据进入有界摘要，不另设判定规则
- **文件操作态势**（`entities/filesystem/ops_context.py`，provider `fs_ops`）：按会话追踪当前 Shell
  目录 + 活跃目录 + 最近操作流水；停止操作超 `os_context_ttl_seconds`（默认 600s）注入自动消失。
  **目录说明文档规则**：当前目录优先、最近活跃目录其次，按 `os_context_doc_names`（默认
  AGENTS.md,README.md，仅纯文件名防路径引导）注入，mtime 缓存自动失效，配额受限；可关
- **SSH 认证**（`entities/ssh/`）在「连接管理」先选择密码或私钥。选择私钥后，可填写 Agent 主机上的
  私钥路径、粘贴私钥或上传文件。面板和 `ssh_add` 新增时均拒绝重名，修改已有连接请使用面板的「编辑」。
  粘贴和上传共用 `private_key` 字段，支持单份 OpenSSH 或 PEM 文本私钥（最多 64 KiB）。
  浏览器保存时只提交文件内容。也可通过 `ssh_add` 提交 `private_key`，建议在面板导入以避免密钥进入对话。
  新增时 `password`、`private_key` 和 `key_path` 三选一。切换认证方式并成功保存后会移除原凭据。
  旧配置如同时有密码与私钥，仍使用私钥且不回退到密码。只修改名称或描述会保留原凭据。
  变更目标或凭据会断开该连接的所有路由，下次使用时重新认证。
  导入的私钥与对应口令加密保存在运行 Agent 的系统用户目录 `~/.anelfagent/ssh/`。
  `entities/ssh/connections.json` 仅以 `key_ref` 引用导入的私钥，首次加载时自动迁移旧的内嵌私钥。
  Windows 使用当前用户的 DPAPI。macOS、Linux 等平台使用 Fernet，独立密钥文件
  `~/.anelfagent/keys/ssh.key` 仅限当前用户访问（0600），不要随密文一起分发。
  请另行保管原始私钥，换机、更换系统用户或丢失本机密钥后重新导入。移除和替换只清理受管密文，
  不会改动路径指向的外部文件。登录密码与外部路径的口令沿用原有配置方式，建议使用 `${ENV_VAR}`。
- **SSH 启动恢复** 每条连接首次成功建连后记住 `auto_connect`，包括执行命令或传输文件时按需建立的连接。
  Agent 重启时，已启用的 SSH 工具组按当前默认网络策略在后台恢复这些连接，不重放命令或重开终端。
  手动断开、删除或更改主机、端口、用户名会取消恢复。停机、意外掉线和启动时连接失败会保留设置。
  离线时可在连接列表取消启动时自动连接。没有恢复标记的旧配置需先成功连接一次。
- **SSH 操作态势**（`entities/ssh/ops_state.py`，provider `ssh_ops`）：按 (会话, 连接) 追踪——只展示
  本会话近期操作过的主机（与全局花名册 provider `ssh_status` 分工）；远程目录说明文档操作成功后
  经旁路通道后台抓取，按连接目标、目录和读取配置复用，渲染零远程 I/O。
  `ssh_remote_doc_cache_seconds` 到期后不再展示旧内容，下一次成功操作再读取，最短复用窗口 30 秒。
  上传同名说明文件会立即刷新。操作记录保留失败证据及耗时，
  并明确每次命令是新非交互会话；export、别名、虚拟环境激活不跨命令持久，不根据登录名猜测 sudo 权限
- **SSH 远程目录持久跟踪**（`manager.py`）：ssh_exec 命令经 POSIX pwd 捕获尾块包装（brace 组内 cd
  失败则无标记、退出码语义不变），连接可复用，捕获目录只对同一工作会话的后续命令生效。
  本地与远端都以最近派发的目录跟踪命令为准，旧回执不能覆盖新目录。显式断开清空该连接所有目录。标记缺失
  且有目标目录时（可能 cd 失败或命令提前 exit）清除持久目录；不把请求目录冒充已确认目录，非 POSIX 远端可关
- **SSH 执行回执**：AI 与 Web 共用退出码、原始输出、登录身份、请求/已确认目录、网络策略与耗时。
  非零码通过统一错误设施附摘要与核查指引，不等同 SSH 断线，也不保证复合命令未生效；
  未发出执行请求时才允许重连重试一次。提交确认丢失、执行中断或超时标记结果未知，保留已收到的
  有界输出。关闭通道不能证明远端任务已停止。`raw=true` 可向非 POSIX 登录 Shell 原样提交，
  该次不使用、不更新已跟踪目录，不能同时指定 `work_dir`。

## 文件扫描与读取防线（entities/filesystem/scan.py）

- **扫描剪枝**：os.walk 按目录名剪枝（默认 .git/node_modules/__pycache__/.venv/dist/build/各类
  缓存，`search_exclude_dirs` 可配置）——不进结果也不再向下遍历；glob 语义（裸 `*.png` 任意深度、
  `**/` 零目录语义）；内容模式跳过二进制扩展名与 >2MB 大文件；结果 path 保持绝对路径
- `search_files` 在遍历目录和读取文件时检查本次调用的时间预算。提前收尾的回执包含已有命中，
  并设置 `timed_out=true`、`truncated=true`。此时即使零匹配，也应缩小目录后再判断文件是否存在。
- **二进制嗅探**（`looks_binary`，前 8KB NUL 采样）：read_file 扩展名表之外的内容级防线——文本
  读取走 `errors="replace"` 永不抛解码异常；命中返回 `{"type":"binary"}` JSON 引导媒体工具

## AI 桌面订阅额度

百炼 Token Plan 额度由 `entities/ai_desktop/modules/subscription/bailian.py` 调用官方
`bl usage token-plan --output json` 只读查询。Bailian CLI 是可选依赖，环境设置显示安装状态与
[安装指南](https://bailian.aliyun.com/cli/install.md)。模型 API Key 不能替代控制台授权。

各平台默认关闭，Web 的 AI 桌面设置和 AI 的 `ai_desktop_modules` 共用配置。AI 可先 `list`
查看配置，再以 `action=set_config, module=subscription, name=provider_bailian_enabled,
value=true` 启用平台（其他平台短名见配置清单）。未启用的平台不查询、不显示、不注入上下文；
关闭立即隐藏，已发出的只读查询允许完成。

百炼在组件凭据卡片扫码登录，额度面板提供跳转入口，授权写入 `ConfigPaths` 配置目录下的 `ai_desktop/bailian/config.json`，
重启后复用，不创建模型 Key，也不改变模型配置。点击登录直接通过阿里云扫码接口获取二维码，
扫码后在弹窗确认控制台授权；已开启额度监控时刷新额度。授权不隐式开启监控。无需浏览器、截图或额外运行包；已有依赖随 `uv sync`
安装。扫码 Cookie 和票据只保留在有界 HTTP 会话内，取消、过期或组件卸载时回收；二维码只传输
一次，后续仅轮询状态。网络请求使用统一网络 SDK。需要额外身份验证的账号提示前往官方控制台
处理，不绕过验证。授权保存成功与额度查询成功分开呈现，额度刷新失败不会要求重新扫码。

也可在运行应用的同一系统用户下执行 `bl auth login --console`；未保存组件专用授权时复用此
CLI 会话。授权失效后暂停查询，更新凭据文件或重新扫码后恢复，不反复向 AI 提醒登录。

供应商通过各自的凭据解析与采集函数返回统一快照；并发查询、单家失败隔离。界面与模型注入
共享缓存，百炼未登录时只显示登录入口。月度用量比例按 0～1 转为剩余百分比，缺失值保持未知。

## Python 环境和包管理（`entities/system/`）

- 系统页的宿主 Shell 来自进程环境。一次性命令与交互终端各自的默认值由 `core.shell_env` 决定，
  可在系统页及 `get_system_info` 的 `command_shell`、`terminal_shell` 核对。显式选择以命令回执为准。
- 开发工具检测显示当前 PATH 中的实际程序，可展开路径。PATH 中存在 pip 只代表能找到该命令。
  检查项目所用 Python 的 pip 和包版本时，以 Python 页或 `get_python_status` 为准。
- 环境识别共用 `core/python_env.py`。按解释器入口定位目标，保留虚拟环境的符号链接，避免同一
  基础解释器的不同环境被合并。uv 查询与变更均指定 `--python`，Conda 清单按完整前缀读取。
- `list_python_packages` 先按规范化包名过滤，再分页。继续查询时保持 `query`，将 `next_offset`
  作为下一页的 `offset`。每次读取当前清单，安装或卸载后应从第一页重新查。
- pip 主索引按环境变量、`install`、`global` 的顺序读取，同时考虑 `no-index`。禁用与未知状态
  分开报告。设置和重置后读取有效配置进行确认。uv 使用独立的索引配置。

## 工具面纪律

- **文件读取与写入基线**：`read_file` 显式调用始终返回请求窗口，不能用 scope 缓存中的
  「曾读过」替代模型当前可见的正文。读取与编辑工具在默认工具目录中共同常驻，避免写入前的
  必需读取依赖历史召回或分组发现。默认按行分页；长行返回字符窗口，使用
  `offset_unit="char"` 配合 `offset/limit` 续读（位置从 1 开始，按规范化正文的 Unicode 字符计数）。
  两种窗口共用字符覆盖记录，同一正文的已展示范围可累计，
  局部回读不撤销已有覆盖，内容变化则重建覆盖。内部展示回执经结果管线脱敏、截断、落盘预览和
  整轮预算后才登记实际保留的原文片段；代码编排以成功交付给脚本的数据为准，工作流以实际落账
  的数据为准。仅注册表执行、日志预览或 Shell 读取不建立该凭据。
  写入/编辑/追加共用完整读取与正文冲突检查，成功后刷新基线；时间戳触碰不误拒，保留或回拨
  时间戳也不能绕过内容比较。长行片段可续读，但没有覆盖的正文仍不能视为已读。
  需要指定编码时，续读参数同时包含偏移和编码，请一并传给下一次读取。
  同一进程内三种操作按路径串行完成核对、原子写入和基线更新。文件带 BOM 时保留签名与
  字节序，无签名时沿用已确认读取的编码。若预览中出现解码替代字符，可指定正确的
  `read_file(encoding=...)` 重读。原文或新内容无法无损往返时不写入。
  局部编辑和追加保留未修改区域的原始换行，只有整行删除才连带删除行尾。同一级容错匹配
  命中多处时，提供更多上下文明确目标，或通过 `replace_all=True` 替换该级别的全部命中。
  上下文压缩后，文件实体按最近展示或编辑的位置重新核对片段，复用原编码和规范化字符位置。
  局部片段发生变化时提供重读坐标，完整小文件可展示当前版本。恢复材料只放在工具链尾部，
  不扩展已读范围或更新写入基线。一次性反思结束时释放其文件记录。
- **目录浏览**：平铺与递归列表都限制展示项数；递归沿用 `search_exclude_dirs`，保留目录入口但
  不展开依赖、缓存等噪声目录或符号链接。结果截断时缩小路径或使用 `search_files`；显式指定
  排除目录仍可查看其内容，不另设一套排除配置。
- **失败摘要**：优先保留结构化错误与 stderr/stdout 中的诊断，通用 notes 在缺少实际输出时兜底；
  退出码与成功/失败语义保持原样，不通过提示文本猜测执行成功。
- **前台命令输出**。Shell 与 Python 的 stdout 超过 30000 字符时返回首尾预览及 `persisted`。
  stderr 在 Shell 中超过 2000 字符、在 Python 中超过 1000 字符时返回首尾预览及独立的
  `persisted_stderr`。完整文本保存在工作区的 `.tool-results/`，可用 `read_file` 分段取回。
  保存失败时回执仍包含预览和原始退出码。
- **只读并发标记**：纯读工具标 `concurrency_safe`——与写工具同轮混发时不再被切进串行批，并行
  机会不流失
- **声明超时对齐**：工具注册的 timeout 必须覆盖 AI 可传参数上限（如 web_download(timeout=300)）；
  未声明落入全局默认 60s 会提前掐断 AI 传的更大值（与 MCP call_timeout 同款错配）

## 代码编排实体（entities/codebox/，沉睡分组 `code`）

一次性子进程跑模型写的 Python（cwd=workspace，子进程自设 rlimit 内存/CPU）。宿主通过
`core.process.managed_process` 建立进程树归属后发送启动帧；正常完成、超时、取消和异常均回收整棵树
（Windows Job Object / POSIX 进程组），停止输出读取任务后由管理器排空管道，最后删除临时脚本；
stdin/stdout JSON 行协议桥接注册表工具（runner.py 纯 stdlib 按路径直执）；每次子调用过统一审批门
+ `EntityRegistry.execute_tool`；输出/编排/交互类工具脚本内不可用（排除即「脚本不能回复用户」）；
脚本内用 `tools.list('工具名')` 获取实时参数声明。子调用结果完整交付，超过传输上限时明确报错，
可按工具支持的分页参数分段读取。脚本中断不会回滚子调用，`call_counts` 与最近十二步 `receipts`
区分工具执行状态和脚本自身结果。应优先核实未知操作，避免重复执行已经完成或受理的步骤。

`run_python` 和 `ssh_exec` 可显式指定 `run_in_background=true`。任务 ID 只代表受理，
实际结果由后台任务注册表交还原会话。等待期间有来信可提前返回，后台任务继续运行。
等待结束、停止等待和停止任务是独立操作。否决 OS 级沙箱的决策见
[设计决策](design-decisions.md)。

## 用户 hook 事件面（agent/hooks/ + services/hooks.py + web/routers/hooks.py）

`config/hooks.json` 声明 tool_pre/tool_post/reply_end 脚本。条目字段为
matcher（工具名 glob）、command、timeout（1–60 秒）、enabled、mode（sync/async）。
同步脚本按顺序等待；只有同步 tool_pre 的 exit 2 能阻止调用（stderr 为理由，deny 优先）。
异步脚本进入有界队列，不阻塞主流程，也不改写或撤销已投递的消息。
总开关 `hooks_enabled` 在 system/hooks 组，空配置零开销。

脚本 stdin 收到 JSON 事件，同时提供 HOOK_EVENT/HOOK_TOOL 环境变量。
后台最多 4 条并发、64 条在途；输出各保留 16 KiB，超时/取消回收所创建的进程树。
宿主由 Lifecycle 管理，关停取消未完成脚本。后台失败写入执行记录，不误作工具拒绝。

钩子页提供执行流程、自动召回、脚本配置和 LLM 钩子观测。脚本保存时沿用运行时
校验并规范化写盘；测试实际执行已保存脚本，并等待后台脚本结果。测试不受总开关影响，
事件的 enabled=false 条目仍跳过。样例见 `config/hooks.example.json`。

`core/hooks.py` 统一发布运行模式、来源会话、轮次、耗时和结果。工作区按轮次展示，
钩子页在内存保留最近 100 次执行；进程重启后清空。消息正文不经钩子自动投递。
LLM 钩子由独立宿主负责上下文与模型预算，见[思维分册](mind-architecture.md)。
