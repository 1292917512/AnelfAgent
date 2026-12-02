"""LiteLLM 调用边界的可选快照。

模型可见：原有协议请求；摘要仅供诊断。
Token 影响：零增量。
缓存影响：读取已装配的参数，保留工具和输入项目的原始顺序。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, TypedDict

from agent.llm.protocol import ChatProtocol, TransportMode

_PREFIX_FIELDS = ("instructions", "messages", "input", "tools", "tool_choice", "prompt_cache_key")


def _digest(value: object) -> str:
    data = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8", errors="backslashreplace")
    return hashlib.sha256(data).hexdigest()[:24]


def _field_digests(params: dict[str, Any]) -> dict[str, Any]:
    """列表保留项目顺序和 schema 属性顺序，可定位第一个不同的输入项。"""
    digests: dict[str, Any] = {}
    for key in _PREFIX_FIELDS:
        if key in params:
            value = params[key]
            digests[key] = [_digest(item) for item in value] if isinstance(value, list) else _digest(value)
    return digests


def _fingerprint(kwargs: dict[str, Any]) -> dict[str, Any]:
    fields = _field_digests(kwargs)
    body = kwargs.get("extra_body")
    if isinstance(body, dict) and (overrides := _field_digests(body)):
        fields["extra_body"] = overrides
    return fields


@dataclass
class RequestObservation:
    """单次逻辑调用私有的发送记录；重试依次追加，多个调用之间不共享。"""

    attempts: list[dict[str, Any]] = field(default_factory=list)

    async def record(
        self, kwargs: dict[str, Any], protocol: ChatProtocol, api_type: str, *, transport: TransportMode | None = None,
    ) -> None:
        attempt: dict[str, Any] = {
            "attempt": len(self.attempts) + 1, "model": kwargs.get("model"),
            "protocol": protocol.value, "api_type": api_type, "stream": bool(kwargs.get("stream")),
        }
        if transport is not None:
            attempt["transport"] = transport.value
        try:
            attempt["fields"] = await asyncio.to_thread(_fingerprint, kwargs)
            if kwargs.get("api_base"):
                attempt["endpoint_hash"] = _digest(kwargs["api_base"])
        except Exception as exc:
            # 高级客户端可接收非 JSON 对象；诊断失败不能改变真实请求的结果。
            attempt["observation_error"] = type(exc).__name__
        self.attempts.append(attempt)


class ObservationKwargs(TypedDict, total=False):
    request_observer: RequestObservation


def observation_kwargs(observer: RequestObservation | None) -> ObservationKwargs:
    """只在布防时向支持观测的客户端传递调用级句柄。"""
    return {"request_observer": observer} if observer is not None else {}
