from pydantic import Field

from channels._shared.service_channel import HttpChatConfig


class GoogleChatConfig(HttpChatConfig):
    service_account: str = Field(
        default="",
        repr=False,
        description="Chat 应用的 Google 服务账号 JSON",
        json_schema_extra={"value_type": "password"},
    )
    audience: str = Field(default="", description="Chat API 配置中的认证受众，填写完整 HTTPS 回调地址或项目编号")
    bot_user: str = Field(default="", description="应用实际的 users/... 资源名，用于精确识别 @")
    pubsub_subscription: str = Field(
        default="",
        description="接收普通空间消息时填写 Pub/Sub push 订阅资源名，订阅包含消息资源数据的 Workspace Events",
    )
    pubsub_audience: str = Field(
        default="", description="Pub/Sub OIDC 受众，通常为公开 HTTPS /api/channels/google_chat/pubsub"
    )
    pubsub_identity: str = Field(default="", description="获准投递该订阅的服务账号邮箱")
    allowed_spaces: str = Field(default="", description="允许的 spaces/... 资源名，逗号分隔，留空允许全部")


CONFIG_MODEL = GoogleChatConfig
