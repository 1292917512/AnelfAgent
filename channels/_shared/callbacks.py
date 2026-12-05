"""频道自身认证的 JSON 回调与通用签名验证。"""

import base64
import hashlib
import hmac
import json
from typing import Any, TypeVar

from fastapi import HTTPException

from agent.channel.base import BaseChannel
from agent.channel.channel_types import ChannelStatus
from agent.channel.manager import get_channel_manager

T = TypeVar("T", bound=BaseChannel)


def active(channel_type: type[T]) -> T:
    channel = get_channel_manager().get(channel_type.channel_id)
    if not isinstance(channel, channel_type) or channel.status != ChannelStatus.RUNNING:
        raise HTTPException(503, "频道未就绪")
    return channel


def signed_json(raw: bytes, secret: str, supplied: str, *, base64_digest: bool = False) -> dict[str, Any]:
    mac = hmac.digest(secret.encode(), raw, hashlib.sha256)
    expected = base64.b64encode(mac).decode() if base64_digest else "sha256=" + mac.hex()
    if not secret or not hmac.compare_digest(expected.encode(), supplied.encode()):
        raise HTTPException(403, "无效的平台签名")
    try:
        obj = json.loads(raw)
        if not isinstance(obj, dict):
            raise ValueError("object required")
        return obj
    except ValueError as exc:
        raise HTTPException(400, "无效的事件正文") from exc
