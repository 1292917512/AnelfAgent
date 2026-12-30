# 实时语音

实时传输枢纽、语音会话、全双工实时引擎、流式 ASR 与 TTS 管线的现状说明。修改 `core/realtime_hub.py`、
`agent/voice/`、`agent/realtime/`、`agent/tts/` 或 WS 语音数据面时按需阅读；声纹与音频库见
[声纹音频分册](audio-voiceprint.md)。

## 传输层

- **统一实时枢纽**（`core/realtime_hub.py`）：SSE（`web/routers/chat.py:/stream`）与 WebSocket
  （`web/routers/chat_ws.py:/chat/ws`）共享同一订阅/分发面。订阅者带身份（connection_id/
  client_kind=web|desktop）与 topic 过滤；帧按类型分级背压——增量帧队列满丢旧保新，终态帧
  （reply/media/turn_end/ui_command/approval_request/share）不可静默丢，腾不出位即判死订阅者
  （客户端重连 + /history 重同步）
- **WS envelope 协议**：上行文本帧 JSON `{"action", "request_id"?}`，二进制帧仅承载麦克风 PCM；
  下行 `{"type", ...}` 数据帧 + `{"type":"status"}` 结构化错误帧（错误码封闭集见模块头）。
  action：ping/send_message/interrupt/ui_answer/ui_state_report/voice_start/voice_end + 音频会话别名。
  client=desktop 单槽位「最新连接赢」（CONNECTION_SUPERSEDED 踢旧防双写），client=web 多开不踢；
  鉴权 cookie `_anelf_token` 或 `?token=`（WS 在握手时独立校验）
- **二进制音频帧**（`core/audio_frames.py`）：magic 4 字节 + LE uint32 采样率 + PCM16，采样率白名单
  {16000,24000,48000}。单帧最多 120 ms，帧头必须与握手采样率一致，丢弃坏帧时保持连接。Web 实时语音与桌面壳共用同一帧格式
- **WS 语音数据面**：voice_start 增加 mode=realtime——sink 挂本连接订阅队列（JSON 事件走下行泵，
  音频帧以 __audio__ 标记转二进制 PCM 帧直发，满时丢最旧保最新）；voice_end/断连统一收尾（实时优先）；
  **麦克风单会话纪律**（成段录音与实时通话互斥，双向 VoiceLeaseBusy）

## 语音会话（agent/voice/）

独立可插拔模块：MicLease 式租约（同 owner 同时一条语音连接，冲突显式拒绝）+ 输入预处理链 +
端点检测 + 看门狗兜底收束 + 成段写 WAV（workspace/uploads/voice/）。会话开启时绑定 VoiceDelivery，
成段随 utterance 交 `voice_sink_port`（LateBinding 端口，组合根施绑 `deliver_utterance`）。
成段广播 EVENT_VOICE_UTTERANCE。配置组 `voice` 热读取。

- **输入预处理链**（`agent/voice/preprocess.py`）：谱减降噪 → 自动增益 → 限幅：流式 STFT
  （sqrt-Hann 50% 重叠 OLA）纯 numpy 零依赖。降噪静音帧学稳态噪声谱（连续帧确认防开头语音误学）、
  有声帧减去稳态噪声。增益跟踪跨音节响度和峰值，缓慢提升弱声，强音快速收紧。限幅按固定跳距执行。
  voice_denoise / voice_agc 独立开关，全关字节直通零开销；flush() 收尾冲刷
- **端点检测**（`agent/voice/turn_detection.py`）：TurnDetector 协议 + 梯队实现（voice_turn_detector
  默认 auto：smart_turn→silero→energy 缺失自动降级）：
  - smart_turn = 语义端点：基座检测器触发 SPEECH_END 后进入候选等待，对尾部 8 秒音频本地推理
    「说完概率」（SmartTurn ONNX，Whisper log-mel 特征纯 numpy 提取），≥ threshold 才收束，否则
    复评、硬上限兜底（绝不挂死）；候选期用户重新开口即取消；模型缺失或连续 3 次推理失败熔断退化为
    纯 VAD。**推理离泵**：语义裁决经专用单线程池异步提交/后续帧收割——同步推理挂在 accept_pcm 上
    会卡麦克风帧泵
  - silero = v5/v6 模型级 VAD；energy = 零依赖兜底（`core/audio_frames.py::EnergyVad`：滑窗 10 分位
    数噪声地板 + 上行限速 + 迟滞双门限 + onset 连续帧确认 + DC 阻断）
  - 模型经本地模型资产解析（workspace/models/，见[运维分册](operations.md)）；模型加载失败冷却 60s
    允许重试
- **语音接入统一入口**（`agent/voice/deliver.py` + `services/voice.py`）：deliver_utterance 把语音段
  作为 VOICE MessageSegment 经 **AgentApp.send_message 统一入口**（→ Everything → pipeline → Mind）
  投递，与频道语音消息完全同路径，不发明第二条语音路径；services/voice 是 web 层纯门面

## 实时引擎（agent/realtime/）

Web 端由 `RealtimeVoiceClient` 管理通话和握手，`RealtimeAudio` 管理设备和播放时钟。
一次通话只申请一次采集设备。初始握手拒绝或超时会释放设备，接通后意外掉线才静音并尝试重挂。
显式挂断或页面卸载会取消握手与重试，之后才返回的输入轨道立即停止。
`AudioInput` 按标签页选用麦克风。若所选设备不可用，手动更换
或切回系统默认即可。通话由浏览器消除播放回声，级联模式通过 `voice_denoise` 和 `voice_agc`
控制降噪和增益。单独录音请求关闭浏览器的语音增强。
优先让浏览器按 16 kHz 采集。设备只接受原生采样率时，`pcm-capture.worklet.ts` 在音频线程
跨块重采样，按 60 ms 打包单声道小端 PCM16 和电平读数。点按支持指针、空格和回车。松开或失焦后先关麦，
再发送已采集的尾音与 `ptt_state` 松开事件。重新开麦会忽略上一轮迟到的音频帧。
主线程只在连接就绪且符合当前通话模式时上送。积压超过约一秒时提示用户，恢复后只送新帧。

### 主动采集片段

WebUI 的声音总览可录制麦克风或浏览器允许共享的播放音频。通过 HTTPS 或 localhost 打开，
在共享对话框中勾选音频。浏览器会同时要求选择画面，授权后立即停止视频轨道。可用的共享音源
由浏览器和系统决定，缺少音轨时结束本次采集。试听与丢弃只在浏览器内完成。

确认提交后，`POST /api/audio/capture` 接收 180 ms 至 60 秒的连续二进制通话帧，最后一帧可短于
60 ms。来源为 `microphone` 或 `shared`，采集时刻用 `started_ms` 传入。原音留存需要同时满足
`keep=true` 和 `realtime_keep_recordings`。转写仅进入[音频库](audio-voiceprint.md)，不启动通话。

### 播放确认和打断

状态机在 LISTENING、THINKING 和 SPEAKING 之间切换。`turn_id` 跟随一轮用户语音的转写和回复。
TTS 音频按最多 120 ms 分块，生产端等待有界队列空位。原生音频满载时优先丢弃旧音频，
保留打断和收束信号。打断同时撤回 WebSocket 排队中的旧音频，浏览器停止已排播的音源。

WebUI 的 `voice_start` 携带 `playback_ack: true`。服务端以 `audio_done` 和唯一
`playback_id` 结束下发，浏览器等本段所有音源自然结束再发 `voice_play_end`，携带原
`turn_id`、`playback_id` 和已播放样本数 `samples`。连接、轮次、编号与样本数全部匹配，
且合成完整时，才能标记 `confirmed`。这表示浏览器完成排播，无法判断用户是否听见。
不支持回执的客户端仍以完整下发为准，标记 `sent`。打断、缺帧、超时或者零产出都不会
触发 `voice_spoken`。断线宽限期间写端暂停，重挂时只续发待播数据。

### 级联管线（默认模式）

麦克风帧 → 端点检测 → 流式 ASR 定稿 → **AgentApp 统一入口**进思维（人格/记忆/工具全量生效，
与文字消息同一条大脑路径）→ event_bus 回复增量（scope 匹配仲裁，barge-in 后旧轮增量不再送 TTS）→
TTS 管线 → 下行音频帧；回复文本照常走频道事件流（语音只是第二种呈现）。

### 桌面操作与语音打断

普通通话沿用原有对话流程。只有语音消息实际发起了桌面输入，才用完整会话、原消息和执行轮次
关联操作。按键说话时，按下即停本轮桌面输入。自由通话确认插话后先暂停，等完整定稿排除回声。
独立的「停」「停止操作」在本地停止已有目标。说「停一下，改成上海」会停止旧输入并保留整句给思维，
转写省略逗号也能识别。
「不要停止」和「停止按钮在哪」照常对话。没有关联操作时，停止词也作为普通语音交付。
通话栏的停止按钮只针对当前操作编号。断线、换端或挂断撤回旧操作，重连不会自动重放。
通话栏区分已发送的步数、输入释放和效果确认，部分输入后先复核再继续。
网络拥塞时只保留最新待发进度，暂停和停止不等待进度下行。每次按键期间的音频缺帧分别上报。

按键通话可手动开启「桌面口令」，仅本连接开启后新按下的轮次有效。重连后需要重新按键，
重新开启口令不会授权先前录音。支持「查找搜索框」「聚焦搜索框」「往下滚一点」。
「再来一次」只复用 12 秒内在同一窗口观察到稳定变化的滚动。部分转写最多预取窗口几何信息。
定稿经过 Mind 原有工具目录、权限审批和执行记录。审批后、派发前再次核对原连接、轮次、调用参数和前台窗口。
控件重名、列表截断、焦点变化或缺帧时不会盲选，普通对话仍可继续。
完整输入与动作回看的边界见[操作实体](operations.md)。

### 原生三方言（realtime_mode=native）

默认级联模式让语音和文字共用 Anelf 的人格、记忆与工具。选择原生模式时，音频交给提供方直接回复。
`realtime_native_instructions` 可指定原生会话指令，留空时从人格档案取简述。原生会话不会读到
本地的全部记忆、工具结果和后续动态上下文。

| 方言 | 默认模型 | 点按收尾 | 切换断句 |
|---|---|---|---|
| [OpenAI Realtime](https://developers.openai.com/api/docs/guides/realtime-conversations) | `gpt-realtime-2.1` | 24 kHz PCM，提交缓冲后请求回复 | 更新当前会话的 `audio.input.turn_detection` |
| [Gemini Live](https://ai.google.dev/api/live) | `gemini-4-live` | 16 kHz PCM，用 `activityStart` 和 `activityEnd` 划分整段 | 重新握手配置活动检测 |
| [千问实时语音](https://help.aliyun.com/zh/model-studio/fun-audiochat-client-events) | `qwen-audio-3.0-realtime-plus` | 16 kHz PCM，提交缓冲后请求回复 | 首帧后不可修改断句方式，重新握手 |

`realtime_<方言>_model` 可填本地模型 ID 或远端模型名，显式选择优先于默认值。
`realtime_<方言>_ws_base` 可覆盖完整 WS 地址。握手前绑定远端模型、供应商地址和账号。
地址覆盖只复用协议安全级别、主机和端口均匹配的密钥。多个账号共用端点时使用本地模型 ID。
官方百炼端点还支持组件凭据 `dashscope` 和环境变量 `DASHSCOPE_API_KEY`。

`native/transport.py` 等待提供方确认会话，就绪后才允许收音。事件泵直接读取有界 WebSocket 缓冲。
`native/call.py` 管理点按开头与重采样尾样本。点按达到 `voice_min_utterance_ms`（原生下限 100 ms）
才发送，换端时放弃尚未松键的输入。重新握手会提示提供方对话已重置，不重放旧音频。
服务端断线时发 `rt_error`，仅 `closed: true` 结束本地通话并释放麦克风。

开启按键桌面口令后，可说「桌面任务，查看当前窗口」委托给 Anelf。只接受可关联到这次按键的用户定稿，
不会把助手字幕当作指令。高级项 `realtime_native_tools` 默认关闭。开启后会向提供方声明
`anelf_delegate`、`anelf_status` 和 `anelf_stop` 三个无参数函数，显式任务还要等对应委派请求。
工具回执只传状态和有限的执行事实，屏幕图像仍由 Anelf 视觉工具处理。任务受理、思维回复和桌面效果
分别显示。OpenAI 与千问按提交后的音频项编号配对，Gemini 只认无重叠的完整轮次。
取消、重复编号、迟到转写和带动作参数的请求不能重复派发。

### 仲裁与收束

| 机制 | 位置 | 说明 |
|------|------|------|
| 播报车道 | `agent/realtime/arbiter.py`（SpeakLane/Utterance）+ `RealtimeSession.lane` | 会话内全部 TTS 播报的串行化、优先级与归因：①单工车道——同一时刻至多一个「生产中」单元写播放队列，多来源绝不交错；②优先级抢占——回复抢占在播主动消息（取消其生产并清空未播音频，回复即时开声），主动消息绝不抢回复、彼此 FIFO 全播；③归因收尾——单元持单调 uid 逐块自检，被取代者不写帧/不迁状态/不重复 audio_done |
| 回复完成归因 | `reply_finalize.py`（EVENT_AFTER_REPLY 带 turn_id）+ `engine._on_after_reply/_settle_reply` | 增量和完成事件先剔除本通话已失效的语音消息编号，再按思维轮归因结算。对得上立即收尾语音流；归因不上宽限观察（1.5s，新增量到达即取消）后兜底结算——绝不因归因失败让回复「说不停」，也不误杀新一轮语音流 |
| 语音收束 | `StreamingTurn` 和 `engine._spawn_finalize` | 实时收音不等待网络。前后两段可分别定稿，按实际说话顺序投递给同一个思维入口。 |
| 插话确认 | `engine._route_cascade_frame` | 连续有声的样本达到 `realtime_barge_in_onset_ms` 才触发，静音收尾和网络等待不计入。点按时直接确认。 |
| 静默失败纪律 | `engine.py` | 一切失败必须下行成事件：无 ASR 启动拒绝、无 TTS 降级警告、空转写收帧、思维投递失败、回复出错、原生通道错误、TTS 零产出；纯工具轮 after_reply 后状态必回收 LISTENING；TTS 句级超时防提供者挂起；客户端 start 等 voice_ack 握手 |
| 通话路由补全 | `engine.session_for_scope`（基座匹配，#session 后缀不阻断）+ voice_spoken 移交引擎 | 多会话通话中主动消息不静默不播；voice_spoken 在实际播出完成时广播。轮末纯文本不在 deliver_text 重复路由——级联模式下回复增量已流入 TTS 车道（语音出口唯二：增量流 / send_message 自动路由） |
| 会话续命 | `engine._reattach` + `_by_user` 身份索引 + `realtime_reconnect_grace_seconds`（默认 5s） | 同一用户重新 voice_start 时接续既有会话而非重建：轮次令牌、端点检测与预处理状态、播放队列、车道与挂起回复全保留（chat_id 变化时挂起回复随迁）。断开后会话保留等重挂，超窗自动收线；宽限任务按用户身份去重。客户端意外断连按 400ms×次数 退避重连三次，显式挂断不重连 |

## 流式 ASR（agent/audio/streaming.py + entities/audiosync/）

StreamingAsrSession 协议（accept_pcm → partial/final 事件 + commit 定稿 + close 收口）。
流式提供者按注册优先级解析。一次收音可经过千问实时转写、百炼流式识别或 FunASR 滚动窗。
已定稿的分句按顺序合并。部分字幕只服务界面。无流式提供者、帧处理失败或定稿为空时，
用本段原音尝试整段转写。

- **一轮语音一条连接**（会话随轮生灭、commit 后即关——跨轮共享连接会让新一轮首帧混入上轮待
  commit 缓冲，造成定稿串字）；凭据按端点归属解析（llm_clients 同 host 供应商 → 组件凭据 →
  环境变量，经 _sdk 桥不越层），显式绕过环境代理
- **有界收音**　`agent/realtime/recognition.py` 的 `StreamingTurn` 保存单段 PCM。
  提供者按游标读取，缓慢时合并相邻小帧。段长受 `voice_max_utterance_s` 限制，
  按住说话或连续长句达到上限时接续下一段。短按未达到最短时长不启动转写。
- **顺序与收尾**　端点收束时先冲刷预处理尾音并封口，再开启下一轮。每段的流式任务独自管理
  开启、提交与释放，过期字幕不标给新轮。单会话最多保留四个待交付段，过载会提示。
  挂断时取消全部转写与收束任务。
- **开头语音**　按采样数保留最近约 300 ms，按实际起始和插话确认窗扩展。
  确认后只回补一次。语义端点检测仅在判断收束时复制最近八秒的音频快照。

## TTS 管线（agent/tts/）

级联通话按句传递清洗后的口播稿。该句首帧下行成功后才参与回声比对，出队前被打断的预取句不参与。
按键发言直接保留，自由通话按录音封口时间回查。文本回声过滤允许停顿和少量重复音节，保留改口和短选项。
首帧下行只说明该句已开始发送，整段播完仍由播报单元的完成回执确认。

流式提供者协议（TtsStream=PCM 块流+采样率声明）。仅在模型管理开启语音合成的失败切换时，
首字节前的失败可交给下一提供者；已输出音频的句子不会换音色重播。
`SentenceSplitter` 流式断句（CJK 标点/英文缩写与小数豁免/超长软切/短尾合并，
**首句窗口 6~36 字提前断句**——TTS 首请求不等第一个完整句，开声延迟缩到首个分句）+
`strip_for_speech` 朗读清洗（markdown/旁白剥离、CJK 空格规范化、emoji 剔除）；句级管线预取
（tts_prefetch_sentences）；压缩流经 ffmpeg 管道解码 PCM16。

- 内置模型提供者沿用配置 ID `openai`。配置了 TTS 模型时优先使用模型管理中的顺序，
  每个候选从同一条配置读取模型名、协议和凭据。开启失败切换后可依次使用后续模型和组件提供者。
  原生 PCM 边收边播；签名 URL 或内联音频协议按句读取 WAV 的实际采样率，再重采样至播放速率。
  edge-tts 提供 MP3 流解码；组件提供者包括 minimax HTTP
  （t2a_v2 流式 PCM 直出）/ minimax WS（双工长连接），经 `_sdk.register_tts_provider` 注册同链互备；
  百炼组件（entities/dashscope）见[声纹音频分册](audio-voiceprint.md)
- **抢占清场**：`playback.drop_pending` + `engine._on_delta` 提交回复时——回复抢占在播主动播报时
  清空其未播帧（含收束帧），回复音频紧跟当前已下发帧直落

## 通话与频道能力

- **实时语音是频道能力**（channel capability，`agent/channel/channel_types.py` REALTIME_VOICE +
  `agent/realtime/protocol.py`）：webui 频道第一个声明并实现；对外接入契约单一定义点（WS 控制流 +
  PCM 帧格式 + 下行事件表），外部客户端按协议连 /api/chat/ws 即可接入，能力探测经 /api/adapters
- **通话自动语音路由**（呈现形态归频道）：AI 统一经 send_message 发消息，出口层
  （`output_tools._speak_if_on_call` → `engine.speak_to_scope`）自动路由——通话会话的消息同步 TTS
  播出（她在说→追加队列；思考/空闲→新播报；用户说话中→不插播仅文字送达，结果注记 voice 字段）。
  AI 无需感知通话状态，无专用语音工具（voice 组仅 realtime_status）
- **语音形态消息**沿用频道聊天流。转写定稿的 `voice_transcript.cid` 与进入思维和历史的消息编号相同。
  主动播报完成时，`voice_spoken` 携带文字回复原本的 `chat_id` 与 `cid`，只标记对应气泡。
  语音路由仍按频道和用户查找通话，切换窗口、重挂和插话不改变这条回执的归属。
  说话人实体只参与召回，投递失败和超时收尾由原始语音轮次处理。
- **说话人标注**：语音轮次附说话人标注（声纹只读识别，命中已知人标注 `[语音 说话人:名 置信:x]`，
  未命中标注未注册；绑定了实体时追加机器可解析的 `[speaker_scope:...]` 标签驱动记忆召回，见
  [声纹分册](audio-voiceprint.md)；realtime_speaker_annotate 可关）
- **通话状态注入**　`agent/realtime/context.py` 在动态区提供通话模式、收音、转写、
  播放和重连状态。使用 `realtime_status` 可以查看当前通话的回执。Anelf 自行决定是否先回应、
  何时调用工具和如何表达。挂断后不注入。
- **通话入口**：聊天输入区通话条（`pages/chat/RealtimeCallBar.tsx`：开关/状态灯/实时转写/输入电平/
  输出音量）；声音页只保留能力管理面
