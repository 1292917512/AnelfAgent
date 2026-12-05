from pydantic import Field

from channels._shared.service_channel import NativeGroupConfig


class IrcConfig(NativeGroupConfig):
    server: str = ""
    port: int = Field(default=6697, ge=1, le=65535)
    nickname: str = "AnelfAgent"
    rooms: str = Field(default="", description="自动加入的频道名，逗号分隔")
    sasl_user: str = ""
    sasl_password: str = Field(default="", repr=False, json_schema_extra={"value_type": "password"})
    server_password: str = Field(default="", repr=False, json_schema_extra={"value_type": "password"})


CONFIG_MODEL = IrcConfig
