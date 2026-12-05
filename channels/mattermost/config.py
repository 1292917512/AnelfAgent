from pydantic import Field

from channels._shared.service_channel import HttpChatConfig


class MattermostConfig(HttpChatConfig):
    server_url: str = Field(default="", description="Mattermost 实例地址，包含实际部署子路径")
    bot_token: str = Field(
        default="", repr=False, description="Bot Access Token", json_schema_extra={"value_type": "password"}
    )
    allowed_channels: str = Field(default="", description="允许的群频道 ID，逗号分隔，留空允许全部")
    allow_dms: bool = Field(default=True, description="允许私聊")


CONFIG_MODEL = MattermostConfig
