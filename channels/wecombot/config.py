"""企业微信智能机器人的长连接配置。"""

from pydantic import Field

from channels._shared.service_channel import HttpServiceConfig


class WeComBotConfig(HttpServiceConfig):
    bot_id: str = Field(default="", description="企业微信智能机器人「API 模式 → 长连接」中的 Bot ID")
    secret: str = Field(
        default="",
        repr=False,
        description="与 Bot ID 配套的长连接 Secret",
        json_schema_extra={"value_type": "password"},
    )
    bot_name: str = Field(default="", description="机器人显示名，填写后可去掉群消息开头的 @机器人名")
    allow_dms: bool = Field(default=True, description="接收机器人单聊")
    allow_groups: bool = Field(default=True, description="接收群里 @ 机器人的消息")
    allowed_users: str = Field(default="", description="允许的发送者 userid，逗号分隔，留空允许全部")
    allowed_groups: str = Field(default="", description="允许的群 chatid，逗号分隔，留空允许全部")


CONFIG_MODEL = WeComBotConfig
