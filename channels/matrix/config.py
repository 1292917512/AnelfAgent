from pydantic import Field

from channels._shared.service_channel import HttpChatConfig


class MatrixConfig(HttpChatConfig):
    homeserver: str = Field(default="", description="Matrix homeserver 的 HTTPS 地址")
    access_token: str = Field(default="", repr=False, json_schema_extra={"value_type": "password"})
    encryption: bool = Field(default=True, description="为 access token 对应的独立 Matrix 设备保存密钥并启用端到端加密")
    trusted_devices: str = Field(
        default="", description='已从独立渠道核对的设备指纹，JSON 格式 {"@用户:服务器":{"设备ID":"Ed25519指纹"}}'
    )
    allow_unverified_devices: bool = Field(
        default=False, description="允许 SDK 将加密密钥共享给未验证设备。关闭时需要已验证的设备"
    )
    allowed_rooms: str = Field(default="", description="允许的房间 ID，逗号分隔，留空允许已加入的房间")


CONFIG_MODEL = MatrixConfig
