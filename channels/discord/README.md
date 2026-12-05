# Discord

在 Discord Developer Portal 创建应用，添加 Bot 并取得 Bot Token。在 Anelf 的 Discord 频道设置中填写 `bot_token` 或设置 `ANELF_DISCORD_BOT_TOKEN`，再启用频道。使用 Bot 安装链接将应用加入服务器，授予 View Channel、Send Messages、Send Messages in Threads、Read Message History、Attach Files 和 Add Reactions 中实际需要的权限。

默认订阅消息正文。请在 Bot 设置启用 **Message Content Intent**，需要审批的账号先取得批准。关闭本地 `message_content_intent` 后，Discord 仍会提供私聊和直接提及等获准的内容。普通群聊事件由本地 `require_mention` 与 `unmentioned_trigger_percent` 判断是否唤醒，白名单同时作用于收发。[网关与权限](https://docs.discord.com/developers/events/gateway)

私聊目标是用户 ID，服务器文字频道与话题使用 `channel.<频道或话题ID>`。附件、回复、编辑、删除本机器人的消息和表情回应使用原会话。长文本分段发送，失败回执保留已发消息 ID。显式用户提及可以通知指定成员，普通文本中的全体或角色提及保持静默。[消息接口](https://docs.discord.com/developers/resources/message)
