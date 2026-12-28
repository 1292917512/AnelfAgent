"""通过 LiteLLM 实测工具与图片输入。

模型可见：独立探测分别携带测试工具或内嵌 PNG，只有请求体保留了对应字段才确认支持。
Token 影响：复用两次探测，不增加额外模型调用或正文。
缓存影响：不进入对话历史或稳定前缀，观察仅保留测试字段是否出现。
"""

from __future__ import annotations

import base64
from typing import Any, Dict

import httpx
import litellm

from agent.llm.config import (
    API_TYPE_ANTHROPIC,
    API_TYPE_AZURE,
    API_TYPE_GEMINI,
    API_TYPE_OLLAMA,
    API_TYPE_OPENAI,
    litellm_model_name,
)
from agent.llm.model_info import ensure_ollama_metadata
from agent.llm.network import ModelHTTPClient, ModelHTTPHandler, model_request
from agent.llm.providers.catalog import CATALOG
from agent.llm.url_utils import litellm_api_base
from core.network import ProxyMode
from core.sanitizer import sanitize_text


def _make_test_png(size: int = 64) -> bytes:
    import struct
    import zlib as _zlib

    def _chunk(chunk_type: bytes, data: bytes) -> bytes:
        crc = _zlib.crc32(chunk_type + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    scanline = b"\x00" + (b"\xff\x00\x00" * size)
    raw_data = scanline * size
    idat = _zlib.compress(raw_data)
    return (
            b"\x89PNG\r\n\x1a\n"
            + _chunk(b"IHDR", ihdr)
            + _chunk(b"IDAT", idat)
            + _chunk(b"IEND", b"")
    )


_TEST_TOOL_NAME = "get_current_time"


class _ProbeEvidence:
    """核实适配器最终是否保留测试字段，不保存请求体或凭据。"""

    def __init__(self) -> None:
        self.image = base64.b64encode(_make_test_png())
        self.tools_sent = False
        self.image_sent = False

    async def observe(self, request: httpx.Request) -> None:
        if request.method != "POST":
            return
        body = await request.aread()
        self.tools_sent = _TEST_TOOL_NAME.encode() in body and (b'"tools"' in body or b'"functions"' in body)
        self.image_sent = self.image in body


async def probe_capabilities(
        base_url: str,
        api_key: str,
        model: str,
        api_type: str = API_TYPE_OLLAMA,
        timeout: float = 120.0,
        proxy_mode: ProxyMode = "system",
) -> Dict[str, Any]:
    """探测模型是否支持 tools 和 vision（通过 litellm）。

    HTTP 客户端和 SDK 缓存的 handler 共用模型请求级网络路由。
    返回的详情文本一律经脱敏，避免异常中夹带的凭证泄露到 Web 层。
    """
    litellm_model = litellm_model_name(api_type, model)
    if api_type == API_TYPE_OLLAMA:
        ensure_ollama_metadata(litellm_model)

    probe_kw: Dict[str, Any] = {
        "api_base": litellm_api_base(base_url, api_type),
        "api_key": api_key,
        "timeout": timeout,
        "temperature": 0.7,
    }

    evidence = _ProbeEvidence()
    client = ModelHTTPClient(lambda: proxy_mode, timeout)
    client.event_hooks["request"].append(evidence.observe)
    provider = CATALOG.get(api_type, CATALOG[API_TYPE_OPENAI])
    handler = None if provider.chat_sdk else ModelHTTPHandler(lambda: proxy_mode, 1, timeout)
    if handler is not None:
        probe_kw["client"] = handler
        handler.client.event_hooks["request"].append(evidence.observe)

    result: Dict[str, Any] = {
        "supports_tools": False,
        "tools_detail": "",
        "supports_vision": False,
        "vision_detail": "",
    }

    try:
        async with model_request(client, api_type):
            result.update(await _probe_tools(litellm_model, probe_kw, evidence))
            result.update(await _probe_vision(litellm_model, probe_kw, evidence, api_type))
    finally:
        await client.aclose()
        if handler is not None:
            await handler.client.aclose()
    return result


def _error_detail(exc: Exception, *, prefix: str = "检测失败") -> str:
    """生成脱敏的探测失败详情（litellm 异常文本可能夹带凭证）。"""
    status = getattr(exc, "status_code", "")
    if status:
        return f"不支持 (HTTP {status})"
    return f"{prefix}: {sanitize_text(str(exc))}"


async def _probe_tools(
        litellm_model: str, probe_kw: Dict[str, Any], evidence: _ProbeEvidence,
) -> Dict[str, Any]:
    test_tool = [{
        "type": "function",
        "function": {
            "name": _TEST_TOOL_NAME,
            "description": "获取当前时间",
            "parameters": {"type": "object", "properties": {}},
        },
    }]
    try:
        resp = await litellm.acompletion(
            model=litellm_model,
            messages=[{"role": "user", "content": "现在几点了？请调用工具获取。"}],
            tools=test_tool,
            tool_choice="auto",
            max_tokens=2048,
            **probe_kw,
        )
        if not evidence.tools_sent:
            return {"supports_tools": False, "tools_detail": "未在实际请求中确认测试工具，无法验证工具调用"}
        has_calls = bool(resp.choices[0].message.tool_calls)
        return {
            "supports_tools": True,
            "tools_detail": (
                "模型返回了 tool_calls，支持原生工具调用"
                if has_calls
                else "端点接受了 tools 参数，本次未返回工具调用"
            ),
        }
    except Exception as exc:
        return {"supports_tools": False, "tools_detail": _error_detail(exc)}


_BASE64_ONLY_TYPES = frozenset({API_TYPE_OLLAMA})
# 已知支持 URL 形式图片输入的官方端点类型（探测只实测 base64，URL 按供应商能力推定）
_URL_VISION_KNOWN_TYPES = frozenset({
    API_TYPE_OPENAI, API_TYPE_AZURE, API_TYPE_GEMINI, API_TYPE_ANTHROPIC,
})


async def _probe_vision(
        litellm_model: str, probe_kw: Dict[str, Any],
        evidence: _ProbeEvidence, api_type: str,
) -> Dict[str, Any]:
    data_uri = f"data:image/png;base64,{evidence.image.decode('ascii')}"
    img_value: Any = data_uri if api_type in _BASE64_ONLY_TYPES else {"url": data_uri}
    vision_content: list[dict] = [
        {"type": "text", "text": "这张图片是什么颜色？用一个词回答。"},
        {"type": "image_url", "image_url": img_value},
    ]
    try:
        resp = await litellm.acompletion(
            model=litellm_model,
            messages=[{"role": "user", "content": vision_content}],
            max_tokens=256,
            **probe_kw,
        )
        if not evidence.image_sent:
            return {"supports_vision": False, "vision_detail": "未在实际请求中确认测试图片，无法验证视觉输入"}
        answer = resp.choices[0].message.content or ""
        # 探测仅实测了 base64（data URI）形式；URL 形式只对已知官方
        # OpenAI 兼容端点推定支持，自定义/代理端点保守按 base64，
        # 避免把 URL 图片直发给不支持的端点导致 400
        if api_type in _BASE64_ONLY_TYPES:
            fmt = "base64"
        elif api_type in _URL_VISION_KNOWN_TYPES:
            fmt = "both"
        else:
            fmt = "base64"
        return {
            "supports_vision": True,
            "vision_detail": f"端点接受了图片输入，返回: \"{answer[:80]}\"",
            "vision_format": fmt,
        }
    except Exception as exc:
        return {"supports_vision": False, "vision_detail": _error_detail(exc, prefix="不支持")}
