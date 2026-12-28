# Slack

创建 Slack App，设置 Bot Token 并订阅所需的 `message.channels`、`message.groups`、`message.im`、`message.mpim` 和 `app_mention`。机器人需要加入目标频道。按功能授予相应的 history、`app_mentions:read`、`chat:write`、`im:write`、`files:read/write` 和 `reactions:write` 权限。

Webhook 模式使用 Signing Secret，公开 HTTPS 入口为 `/api/channels/slack/events`。Socket Mode 使用具有 `connections:write` 的 App-Level Token。两者均在事件落入账号独立的本地收件箱后确认。私聊使用用户 ID，群聊使用频道 ID，回复原线程使用 Slack 的根消息时间戳。工作区和机器人 ID 会限定会话地址。切换账号后，旧地址仍可用来检索来源，发送时只接受当前账号地址或当前工作区的原生 ID。

[Events API](https://docs.slack.dev/apis/events-api/) · [Socket Mode](https://docs.slack.dev/apis/events-api/using-socket-mode/)
