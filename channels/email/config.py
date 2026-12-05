from typing import Literal

from pydantic import Field

from channels._shared.service_channel import ServiceConfig


class EmailConfig(ServiceConfig):
    address: str = Field(default="", description="机器人邮箱地址")
    username: str = Field(default="", description="邮箱登录名，留空使用邮箱地址")
    password: str = Field(
        default="", repr=False, description="邮箱应用专用密码", json_schema_extra={"value_type": "password"}
    )
    imap_host: str = ""
    imap_port: int = Field(default=993, ge=1, le=65535)
    smtp_host: str = ""
    smtp_port: int = Field(default=465, ge=1, le=65535)
    smtp_security: Literal["tls", "starttls"] = "tls"
    mailbox: str = "INBOX"
    poll_seconds: int = Field(default=30, ge=5, le=600)
    allowed_senders: str = Field(default="", description="接收的发件地址，逗号分隔，留空允许全部")


CONFIG_MODEL = EmailConfig
