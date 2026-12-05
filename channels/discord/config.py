"""Discord 入站订阅、访问范围与本地唤醒配置。"""

from typing import Literal

from pydantic import Field

from agent.channel.group_trigger import GroupMentionConfig


class DiscordConfig(GroupMentionConfig):
    enabled: bool = Field(default=False, description="启用 Discord 机器人")
    bot_token: str = Field(default="", repr=False, description="Developer Portal 中的 Bot Token",
                           json_schema_extra={"value_type": "password"})
    message_content_intent: bool = Field(default=True, description="读取普通服务器消息正文，需在 Discord 启用 Message Content Intent")
    require_mention: bool = Field(default=True, description="服务器内按 @、回复机器人或未提及概率唤醒")
    allow_dms: bool = Field(default=True, description="接收与发送私聊")
    allowed_guilds: str = Field(default="", description="允许的服务器 ID，以逗号分隔，留空允许全部")
    allowed_channels: str = Field(default="", description="允许的文字频道或话题 ID，以逗号分隔。允许父频道也包含其话题")
    proxy_mode: Literal["system", "direct", "proxy"] = Field(default="system", description="Discord SDK 的 HTTP 代理选择")

    def permits(self, guild: int, channel: int, parent: int | None) -> bool:
        guilds = {s.strip() for s in self.allowed_guilds.split(",") if s.strip()}
        channels = {s.strip() for s in self.allowed_channels.split(",") if s.strip()}
        return (not guilds or str(guild) in guilds) and (
            not channels or str(channel) in channels or (parent is not None and str(parent) in channels)
        )


CONFIG_MODEL = DiscordConfig
