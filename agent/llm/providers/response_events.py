"""读取 Responses 终态事件。兼容代理遗漏 MIME 标记或缓冲完整事件的情况。

模型看到的请求不变。Token 不增加，格式异常不会通过重放请求来修复。
缓存不受影响，异常信息只含协议分类，不拼入正文。
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
from httpx_sse import EventSource

from . import ProviderError


def _protocol(message: str) -> ProviderError:
    return ProviderError(message, category="protocol")


async def _event_stream(response: httpx.Response) -> AsyncIterator[dict[str, Any]]:
    async for event in EventSource(response).aiter_sse():
        if event.data == "[DONE]":
            return
        if not event.data:
            continue
        obj = json.loads(event.data)
        if not isinstance(obj, dict):
            raise _protocol("事件内容无效")
        obj.setdefault("type", event.event)
        yield obj


async def _with_prefix(prefix: bytes, remaining: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    yield prefix
    async for block in remaining:
        yield block


async def _identify(response: httpx.Response) -> AsyncIterator[dict[str, Any]]:
    """只从已建立的同一连接消费数据。未标注类型时先确认事件前缀，不将 HTML 当作回复。"""
    blocks = response.aiter_bytes()
    prefix = bytearray()
    async for block in blocks:
        prefix.extend(block)
        start = bytes(prefix[:4096]).removeprefix(b"\xef\xbb\xbf").lstrip()
        if not start and len(prefix) < 4096:
            continue
        if start.startswith(b"{"):
            break
        if start.startswith((b"data:", b"event:", b":", b"id:", b"retry:")):
            stream = _with_prefix(bytes(prefix).removeprefix(b"\xef\xbb\xbf"), blocks)
            marked = httpx.Response(200, headers={"content-type": "text/event-stream"}, content=stream)
            try:
                async for item in _event_stream(marked):
                    yield item
            finally:
                await marked.aclose()
            return
        if len(start) >= 6 or len(prefix) >= 4096:
            raise _protocol("未收到有效的事件流，请检查网络代理和服务器响应")
    if not prefix:
        raise _protocol("会员接口返回了空响应，请检查网络代理")
    limit = 16 * 1024 * 1024
    async for block in blocks:
        prefix.extend(block)
        if len(prefix) > limit:
            raise _protocol("非流式响应过大")
    if len(prefix) > limit:
        raise _protocol("非流式响应过大")
    obj = json.loads(prefix)
    if isinstance(obj, dict):
        if obj.get("error"):
            yield {"type": "error", "error": obj["error"]}
            return
        if obj.get("type") in ("response.completed", "response.failed", "response.incomplete", "error"):
            yield obj
            return
    raise _protocol("会员接口未返回预期的流式终态事件")


async def response_events(response: httpx.Response) -> AsyncIterator[dict[str, Any]]:
    media = response.headers.get("content-type", "").partition(";")[0].strip().lower()
    if media in {"text/html", "application/xhtml+xml"}:
        raise _protocol("会员接口返回了网页，请检查网络代理")
    source = _event_stream(response) if response.headers.get("content-type", "").partition(";")[0] == "text/event-stream" else _identify(response)
    try:
        async for item in source:
            kind = item.get("type")
            if not isinstance(kind, str) or not isinstance(item.get("response", {}), dict):
                raise _protocol("事件类型或响应无效")
            payload = item.get("response", {})
            if (kind == "response.completed" and not isinstance(payload.get("output"), list)
                    and not isinstance(payload.get("output_text"), str)):
                raise _protocol("回复终态缺少输出")
            yield item
    except (ValueError, UnicodeError) as exc:
        raise _protocol("会员事件流解析失败") from exc
