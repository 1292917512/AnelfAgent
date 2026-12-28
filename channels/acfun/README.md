# AcFun 直播

在频道页登录 AcFun，开启直播模式并添加主播 UID。已观察的房间会接收弹幕和事件。
能拿到播放地址时，房间卡片会显示视觉源名称。弹幕连接和媒体取样独立，打开卡片不会拉流。

## 观察和听取

| 操作 | 入口 | 行为 |
| --- | --- | --- |
| 查看房间 | `acfun_live_status()` | 查看弹幕、连接状态、`media.source`、最近采样时间和错误 |
| 看一帧 | `vision_look(source="channel:acfun:room-1001")` | 按需返回当前画面。请将示例来源替换为实际房间的 `media.source` |
| 持续观察 | 房间卡片的“持续观察画面”或 `vision_watch(action="start", source=...)` | 使用统一视觉监视器，变化画面按视觉设置进入动态上下文 |
| 听一小段 | `acfun_live_listen(uid="1001", seconds=5)` | 从请求时起采集 1 到 10 秒，返回实际时长、是否有人声和转写，最长 500 字 |
| 停止看画面 | 房间卡片的“停止观察画面”或 `vision_watch(action="stop", source=...)` | 停止周期取帧，保留房间、最近预览和主动观察能力 |
| 退房 | `acfun_live_unwatch(uid="1001")` 或移除房间 | 取消在途采样，撤销源、监视与预览。关闭直播模式会断开全部房间 |

Anelf 也可以通过 `acfun_live_mode` 和 `acfun_live_watch` 管理观察列表。
通过频道发送评论或弹幕时，单次最多五段，超限会在第一段发出前说明所需段数。
同一直播间只有一批弹幕可在发送中，部分发出或回执不明时仍遵守房间冷却。

直播画面和转写不单独唤醒会话。点名弹幕、礼物等是否唤醒沿用频道各自的配置。
关闭频道状态注入只影响直播文字摘要，画面注入由统一视觉设置管理，听取是独立的显式工具调用。

直播间以平台事件时间统计最近五分钟收到的观众弹幕，保留的正文样本量由
`live_recent_window` 控制，面板和当前房间最多展示其中八条。其他会话只看到简短概况，
Anelf 可按需要用 `acfun_live_status` 查看详情。弹幕、礼物、画面和听取结果按
`stream_session` 核对场次。采集区间使用 Unix 秒，听取区间不含转写时间，传输延迟仍可造成偏差。

通知中心按类别轮询。第一次只记录已有通知，后续回查至已见位置，按旧到新交给会话。
每类每轮最多请求 `poll_max_pages` 页，响应异常或派发失败时仅推进到已处理的位置。
重复页、页数用尽或原来的通知消失时，频道状态会记录可能的缺口和该类最近发生时间。

## 运行条件与数据范围

- 音视频采样需要可执行的 FFmpeg。可通过系统 PATH 或 `audio_ffmpeg_bin` 配置路径。
  仅连接 AcFun 的 HTTPS FLV 拉流域名，优先低码率，拒绝跳转。账号凭据不会转发给直播 CDN。
- 听取沿用现有 ASR 服务的优先级与模型配置。若配置的是云端服务，请注意选取的短音频会交给该服务。
  临时 WAV 随请求释放，不写入音频库，不做声纹识别。转写和已经发给模型的图片遵循正常对话记录规则。
- 下播、移除房间或频道停止会释放媒体资源。同场弹幕重连沿用当前视觉源。
  播放地址过期仅在同场次续取一次，换场不沿用旧画面。缺少支持的播放地址时可继续接收弹幕。

## 只读连通性检查

常规测试运行 `uv run pytest channels/acfun/tests`。有 FFmpeg 时，可用
`uv run pytest channels/acfun/tests/probe_live.py -k local_audio` 对本地静音 FLV 做解码回归。
另有独立的在线检查，需要指定一位正在公开直播的
主播 UID 和可用的 FFmpeg。它使用 SDK 新建的访客会话，验证进房回执、主动观察、JPEG 解码和退房。
检查不会读取已保存账号、发送弹幕或调用模型，不能代替已登录账号的权限验收。

```powershell
$env:ACFUN_LIVE_TEST_UID = "1001"
uv run pytest -q -s channels/acfun/tests/probe_live.py
```

```sh
ACFUN_LIVE_TEST_UID=1001 uv run pytest -q -s channels/acfun/tests/probe_live.py
```
