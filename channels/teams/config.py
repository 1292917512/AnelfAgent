from pydantic import Field

from channels._shared.service_channel import HttpChatConfig


class TeamsConfig(HttpChatConfig):
    app_id: str = Field(
        default="",
        description="Azure Bot 的 Microsoft App ID；消息端点为 /api/channels/teams/activities。接收未 @ 群消息需相应 RSC 权限",
    )
    tenant_id: str = Field(default="", description="Microsoft Entra 租户 ID（单租户机器人）")
    app_secret: str = Field(
        default="", repr=False, description="应用客户端密钥", json_schema_extra={"value_type": "password"}
    )


CONFIG_MODEL = TeamsConfig
