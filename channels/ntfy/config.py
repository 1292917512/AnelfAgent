from pydantic import Field

from channels._shared.service_channel import HttpChatConfig


class NtfyConfig(HttpChatConfig):
    server: str = "https://ntfy.sh"
    input_topic: str = Field(default="", description="订阅的入站主题")
    output_topic: str = Field(default="", description="回复发布到的独立主题")
    token: str = Field(default="", repr=False, json_schema_extra={"value_type": "password"})
    nickname: str = Field(default="AnelfAgent", description="主题中用于唤醒的 @ 名称")
    require_mention: bool = False


CONFIG_MODEL = NtfyConfig
