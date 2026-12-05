from pydantic import Field

from channels._shared.service_channel import HttpChatConfig


class WhatsAppConfig(HttpChatConfig):
    phone_number_id: str = Field(default="", description="WhatsApp Business 电话号码资源 ID")
    access_token: str = Field(default="", repr=False, json_schema_extra={"value_type": "password"})
    app_secret: str = Field(default="", repr=False, json_schema_extra={"value_type": "password"})
    verify_token: str = Field(
        default="",
        repr=False,
        description="/api/channels/whatsapp_cloud/webhook 的验证口令",
        json_schema_extra={"value_type": "password"},
    )
    graph_version: str = Field(default="v27.0", pattern=r"^v[0-9]+\.[0-9]+$", description="Meta Graph API 版本")


CONFIG_MODEL = WhatsAppConfig
