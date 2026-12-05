"""Slack 官方应用配置。"""

from typing import Literal

from pydantic import Field

from channels._shared.service_channel import HttpChatConfig


class SlackConfig(HttpChatConfig):
    bot_token: str = Field(
        default="",
        repr=False,
        description="Slack Bot User OAuth Token (xoxb)",
        json_schema_extra={"value_type": "password"},
    )
    mode: Literal["webhook", "socket"] = Field(default="webhook", description="Events API HTTPS 回调或 Socket Mode")
    signing_secret: str = Field(
        default="", repr=False, description="Webhook 的 Signing Secret", json_schema_extra={"value_type": "password"}
    )
    app_token: str = Field(
        default="",
        repr=False,
        description="Socket Mode 的 xapp Token，需 connections:write",
        json_schema_extra={"value_type": "password"},
    )
    allowed_channels: str = Field(default="", description="允许的群频道 ID，逗号分隔，留空允许全部")
    allow_dms: bool = Field(default=True, description="允许机器人私聊")


CONFIG_MODEL = SlackConfig
