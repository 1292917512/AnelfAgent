# 测试与 CI

测试体系、防膨胀规约与 CI 矩阵的现状说明。写新测试或改 CI 前按需阅读。

## 测试体系

测试面分两类：

- **分层套件** `tests/`：`tests/unit/` 纯 mock/纯函数/tmp_path 快速单测，按被测层分目录
  core/agent/services/web；`tests/integration/` 真实应用组装或需外部凭证（需凭证的用例
  env-gated 自动 skip，如 `LLM_CACHE_E2E=1` 的缓存健康门）
- **模块内套件** `<模块>/tests/`：`entities/<name>/tests`、`channels/<id>/tests`，测试随模块目录走，
  删除模块即整体拔出零残留；跨模块共享件测试留在 `tests/unit/entities/`

目录归属由仓库根 `conftest.py` 自动打 `unit`/`integration` marker（模块内 tests/ 自动 unit）。
根 conftest 全局隔离 ConfigManager（指向 tmp_path），**新测试不得读写真实 `config/`**。

模块自带浏览器测试放在 `panels/e2e/` 或 `frontend/e2e/`，使用 `*.spec.mts` 显式声明 ESM。
这些目录不在 `web/frontend/package.json` 的模块类型边界内，`.ts` 会被按 CommonJS 加载；
与核心测试共同加载共享 fixture 时会出现命名导出错误。提交模块浏览器测试前需运行完整
`npm run test:e2e`，单文件运行不能覆盖这种跨模块加载冲突。

```powershell
uv run pytest                          # 全量
uv run pytest tests/unit               # 分层单测
uv run pytest entities/minimax/tests   # 单模块
uv run pytest -m integration           # 集成
```

全量回归可加 `-n auto --maxschedchunk=1`。pytest-xdist 按小批次分派用例，多个 worker 可以分担
同一文件中相邻的慢用例。调试单个用例时用默认的串行模式。

默认召回评测可用 `uv run python scripts/eval_memory_recall.py` 在临时库运行，包含纠正事实、同名、多目标和无结果用例。
对自有记忆库评测时显式传 `cases.json --db <数据库路径>`，脚本读取 SQLite 一致性快照。
默认按手动检索的展示摘录计分。加 `--auto` 使用单句自动筛选、材料去重和动态消息渲染。
`relevant` 指定目标键，`expect` 指定任一可接受的原文片段，`empty` 表示应无结果，三者选一。
可用 `path` 和 `line` 限定原文，`forbid` 标注不应出现的冲突片段，`group` 分组核算。
需要核对磁盘原件时传 `--notes-root` 和 `--uploads-root`。合成记录可带 `embedding`，问题可带预编码的
`vector`。外部库使用预编码查询时还须在语料顶层提供与索引一致的 `vector_space` 指纹。
候选覆盖统计筛选前是否找到目标，`Hit@k` 和 `MRR@k` 只计可见摘录，明确目标 ID 另报宏平均
`Recall@k`。无结果、冲突、向量状态、材料字符量和本地检索至渲染的 P95 分开报告。
该脚本不调用外部模型，也不模拟整轮上下文裁剪或生成回答。

### 桌面和语音的隔离验证

在 Mac 项目根目录运行以下命令。常规测试使用合成音频、模拟屏幕和隔离输入记录。
macOS 还会用真实 AX 数据类型和 Quartz 键盘事件核对接口，在提交事件前拦截，不需要向工作窗口打字。

```sh
uv run pytest -q entities/operation/tests/test_desktop_execution.py \
  entities/operation/tests/test_desktop_native.py entities/screen/tests \
  tests/unit/agent/realtime/test_desktop.py tests/unit/agent/realtime/test_shortcuts.py \
  tests/unit/agent/realtime/test_native_transport.py
```

Windows 可用 `$env:ANELF_TEST_WIN_DESKTOP='1'` 单独运行
`uv run pytest -q entities/operation/tests/test_desktop_windows.py`。该测试在非输入桌面创建自己的
窗口和控件，检查独立位图、遮挡命中、密码字段排除和开关回读。不会切换用户桌面。

**Mac 真机验收**建议使用空闲的、已登录的测试账号，打开空白文本编辑窗口 A 和一个无敏感内容的窗口 B。
按需仅向被测应用授予[辅助功能](https://support.apple.com/guide/mac-help/allow-accessibility-apps-to-access-your-mac-mh43185/mac)
和[屏幕录制](https://support.apple.com/guide/mac-help/control-access-to-screen-and-system-audio-recording-mchld6aa7d23/mac)
权限。在工作中只运行上面的隔离测试。下列验收会实际使用前台焦点和输入设备。

| 检查 | 预期结果 |
|---|---|
| 开启只指路，选择分享窗口 A。在内屏和可用的外屏各定位一次，移动窗口后再次用旧图 | 标记对准目标，未实际点击。旧引用失效，需重新观察 |
| 用 B 遮住 A 的目标或切换到 B，再尝试旧位置、控件回看 | 禁止误点，回看不附 B 的画面。缺少捕获权限时没有整屏回退 |
| 只在 A 内退出只指路，试输入「中文🌱」，拖选文本并滚动 | 输入字符完整，拖选起终点正确，松开后鼠标键无残留 |
| 在按键通话里让助手慢速输入一段测试文字，中途按下说话键；自由通话另试「停一下，改成上海」 | 旧输入停止并释放，保留部分进度。改口完整进入对话，不重复已输入内容 |
| 结束桌面任务后问「停止按钮在哪」 | 正常回答，无桌面停止或输入事件 |

## 前端持续负载测量

前端持续负载验收使用生产构建和隔离 API 数据，显式启用后运行；常规 CI 跳过耗时测量：

```powershell
cd web/frontend
npm run build
$env:CI='1'
$env:FRONTEND_SOAK='1'
$env:FRONTEND_SOAK_SECONDS='600'
npx playwright test e2e/performance.spec.ts --project desktop --workers 1 --retries 0
```

测试按真实时间持续投递 Web 消息、实时过程和不同路径的文件变更，采集 Chromium GC 后堆大小、
DOM/监听器计数、主线程耗时、事件到两次动画帧的延迟及刷新恢复时间；结束时验证展开历史后的释放。
JSON 报告与截图保存在测试产物中。此测量隔离模型和网络延迟，不能当作真实模型端到端响应时间；
比较版本时使用相同机器和构建模式，避免同时运行其他重负载任务。

代码密集历史的刷新测量可设置 `$env:FRONTEND_RENDER_BENCH='1'`，运行
`npx playwright test e2e/code-performance.spec.ts --project desktop --workers 1 --retries 0`。
该测量使用 40 条、每条 120 行代码的隔离历史，记录首次加载耗时、长任务、帧间隔、GC 后堆大小
及 DOM 数量；常规浏览器回归另行验证滚动、展开后高亮和完整原文复制。

## 测试防膨胀规约（写新测试前逐条自查）

1. **先查共享层再动手**：think_loop 替身用 `tests/helpers/think_loop_fakes.py`
   （FakeMind/FakePFC/FakeToolAssembly/FakeContext/text_result/tool_result/run_think_loop），禁止在新文件复制这些样板；
   Mind 替身的特化行为以子类扩展实现
2. **fixture 分层复用**：`tests/unit/conftest.py` 提供 `store`（MemoryStore），
   `tests/unit/agent/conftest.py` 提供 `sqlite` 基座，`tests/unit/agent/mind/conftest.py` 提供
   `anything`/`deliver_mock`——同名需求直接注入，禁止本地重建同构 fixture
3. **同主题微测试并入既有文件**，不新建文件；实体/频道的测试放模块内 `<模块>/tests/`（随模块整体
   拔出），分层套件内跨目录测别的模块的测试放在被测模块目录下（如 think_loop 集成测试归 mind/）
4. **被新用例取代的旧用例必须删除**；死代码（生产零调用的函数）不保留测试覆盖
5. 合并 = 移动 + 去样板，断言语义不缩水；语义各异的替身/工厂不强行合并（合并产物比各自更复杂时
   不合并）

## CI（.github/workflows/ci.yml）

按平台与职责拆分的门禁：

- `changes` 对 push 比较推送前的提交，对 PR 比较目标提交与合并结果。改名同时计入新旧路径，
  缺少比较基线时运行全部门禁。分流规则集中在 `scripts/ci_paths.py`。
- `lint` 运行全仓 Ruff、import-linter 和生产代码 mypy。宿主平台的全仓检查覆盖严格的
  `core/`，另两个目标平台单独检查 `core/` 的平台条件分支。
- `tests` 按模块生成矩阵。每个实体运行整个模块（含嵌套测试），跨实体共享套件每个 Python
  版本只运行一次。实体或频道的共享件、模块删除及缺少独立测试目录时运行该组全量回归。
  `core/`、`agent/`、`tests/`、启动入口、Python 版本和依赖锁等横切改动触发全量测试。
  services 和 web 后端各有专属任务。频道运行时脚本和负载也触发对应模块回归。
  `acp/` 或 `channels/http_api/` 的 Python 改动运行 `tests/unit/acp`，召回评测脚本和语料改动运行对应回归。
  Linux 由 Python 3.11 运行选定套件并收集分支覆盖率。普通后端推送选中 `all` 时，Python 3.12
  由 Windows 跑单元、模块与应用套件，Linux 补跑集成、进程、文件系统和存储等跨平台套件。
  新增只在 Linux 生效的测试时检查 `scripts/ci_paths.py` 的 `LINUX_PLATFORM_PATHS`。
  PR、手动运行、比较基线缺失，以及 CI、解释器、依赖锁或启动入口变化时，Linux 两版执行相同套件。
  已按模块缩小的测试仍在两个版本运行。本地默认用仓库指定版本，版本相关变更再补测另一版本。
- `frontend` 覆盖 `web/frontend/`、`channels/*/frontend/`、实体面板及其资源，
  以及根目录的 `eslint.config.mjs`、`.nvmrc`。Linux 和 Windows 各运行一次静态检查、模块与组件回归。
  浏览器回归由两个 Linux runner 并行运行，每个分片使用本机的生产构建和两个 Playwright worker。
  Playwright 自动划分所有项目的用例，失败截图和 trace 按分片上传。
- `docs`（AGENTS.md ≤500 行门禁——防止工作区指令再膨胀，长期指导迁移到 docs/）
- `desktop` 从桌面端锁文件安装开发依赖，独立运行类型检查、原生壳单测和 Chromium 界面冒烟测试。
  桌面和 Web 任务按系统、架构和 Playwright 浏览器版本共用下载缓存。
- `windows-unit-tests` 使用隔离的配置和数据目录运行单元与模块测试。涉及启动器或后端全量回归时，
  同时运行 `app/tests`，覆盖实际 Windows 批处理入口。
- Linux 桌面回环在专用 Xvfb 与独立 D-Bus 会话中运行。X11 窗口确认收到局部截图对应的点击与键盘事件，
  GTK 窗口验证 AT-SPI 控件调用。仅此隔离步骤设置 `ANELF_TEST_XVFB=1`，日常测试不向用户桌面发送输入。
  macOS 原生测试创建 AX 值和 Quartz 键盘事件，在投递前截获，不依赖用户授权。
  同一任务还运行文件编辑、读取基线和差异测试，覆盖字节序、混合换行及同一路径并发追加。
- `macos-index-recovery` 和 `windows-index-recovery` 各用两个 worker 离线验证真实 Ladybug
  进程中断、文件系统快照恢复及升级兼容契约。Windows 普通回归同时运行，两个任务通过同一个
  `NATIVE_INDEX_TEST` 路径划分用例，诊断日志和 JUnit 报告各自上传。`windows-tests` 汇总本次
  启用的 Windows 任务，任一分片失败都会使这个门禁失败。

仅修改 `docs/` 下的 Markdown 时运行 `changes` 和 `docs`，`workflow_dispatch` 手动触发全量。
各 job 通过 `timeout-minutes` 限时，覆盖率产物按套件上传。本地一键镜像 `scripts/check.sh`（--fast 仅静态门禁 / --skip-fe / --skip-browser /
--skip-test / 透传 pytest 参数）。

共享锁文件使用 PyPI 官方来源，CI 通过 `uv sync --locked` 安装，禁止在 CI 中重新解析依赖。
本地需要镜像时可通过 `UV_DEFAULT_INDEX` 设置，但不提交因此产生的镜像锁文件；更新依赖后
须核对锁文件的版本和下载来源，避免开发机网络配置影响其他部署环境。

## CI 与测试教训

| 教训 | 说明 |
|------|------|
| 分层契约的版本差异 | 实体在函数内 `from agent.approval.gate import ...` 本地 import-linter 旧版不检（惰性 in-function import 漏网），CI 新版检出违层——**实体访问 agent 一律收编 `_sdk` 惰性桥，且以新版 import-linter 验证** |
| 凭据依赖测试 | 凡触达凭据解析链的测试必须桩 `_resolve_api_key` 层——本机有凭据所以绿、CI 无凭据必 RuntimeError |
| CI 调试 | 仓库公开时 `actions/runs` API + check-runs annotations 无需登录即可读失败用例（ci.yml 的 ::error 注解设计）；容器复现要防代理注入（小写 http_proxy 污染 proxy 相关测试）与 slim 镜像缺 git 的假象 |
