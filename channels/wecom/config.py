"""企业微信个人号配置。官方 CLI 在本频道数据目录独立管理授权。"""

from pydantic import Field

from channels._shared.service_channel import NativeGroupConfig


class WeComConfig(NativeGroupConfig):
    enabled: bool = Field(default=False, description="应用启动时自动连接", json_schema_extra={"tag": "startup"})
    unmentioned_trigger_percent: float = Field(
        default=0,
        ge=0,
        le=100,
        description="未 @ 本人时触发思考的概率（0–100%，0 关闭）",
        json_schema_extra={"visible_when": "require_mention", "min": 0, "max": 100},
    )
    my_name: str = Field(
        default="",
        json_schema_extra={"tag": "name"},
        description="本人在企业微信中的显示名，供群内 @ 识别和授权身份核对",
    )
    my_userid: str = Field(
        default="",
        json_schema_extra={"tag": "identity"},
        description="无法自动识别时填写本人的企业微信 CLI 成员 ID，须与扫码授权人一致",
    )
    dm_userids: str = Field(
        default="", json_schema_extra={"tag": "peers"}, description="要接收私聊的同事成员 ID，逗号分隔。留空不轮询私聊"
    )
    reply_to_ambiguous_dms: bool = Field(
        default=False,
        description="允许方向不明的私聊触发回复。平台可能把本人手动发的消息也标成对方发送，默认仅记录",
    )
    allow_groups: bool = Field(default=True, json_schema_extra={"tag": "groups"}, description="接收授权范围内的群消息")
    allowed_groups: str = Field(
        default="",
        json_schema_extra={"tag": "rooms", "visible_when": "allow_groups"},
        description="只接收指定群会话 ID，逗号分隔。留空接收全部可见群",
    )
    poll_interval_seconds: int = Field(default=15, ge=5, le=600, description="消息轮询间隔（秒），每个私聊单独查询")


CONFIG_MODEL = WeComConfig
