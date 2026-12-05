from pydantic import Field

from channels._shared.service_channel import HttpChatConfig


class LineConfig(HttpChatConfig):
    access_token: str = Field(
        default="",
        repr=False,
        description="Messaging API Channel access token",
        json_schema_extra={"value_type": "password"},
    )
    channel_secret: str = Field(
        default="",
        repr=False,
        description="Messaging API Channel secret，回调路径 /api/channels/line/webhook",
        json_schema_extra={"value_type": "password"},
    )
    public_url: str = Field(default="", description="发本地图片时使用的公开 HTTPS 频道根地址，含 /api/channels/line")


CONFIG_MODEL = LineConfig
