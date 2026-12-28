"""LiteLLM 适配器的传输契约。只描述模型前缀、端点路径和客户端绑定方式。

模型看到的名称与协议由所选连接决定。传输层不添加输入 token，不影响稳定提示前缀。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from agent.llm.url_utils import split_endpoint_suffix

if TYPE_CHECKING:
    import litellm


@dataclass(frozen=True, slots=True)
class Endpoint:
    """SDK 使用公共会话，handler 接受独立连接池，固定共享客户端的适配器提供获取函数。"""

    client: Literal["sdk", "handler"] | Callable[[float | None], litellm.AsyncHTTPHandler]
    prefix: str = ""
    normalize: Callable[[str], str] | None = None

    def api_base(self, endpoint: str) -> str:
        """只转换请求地址，连接保存值和模型列表地址保持原样。"""
        base, _ = split_endpoint_suffix(endpoint)
        return self.normalize(base) if self.normalize else base


def _ollama_base(base: str) -> str:
    for suffix in ("/api/chat", "/api/generate", "/api/embed", "/api/embeddings", "/v1"):
        if base.endswith(suffix):
            return base.removesuffix(suffix)
    return base


def _cohere_endpoint(base: str, operation: str) -> str:
    # 显式 api_base 即最终地址。仅改写可识别的版本路径，保留自定义网关。
    version = base.removesuffix("/chat").removesuffix("/embed")
    return f"{version}/{operation}" if version.endswith(("/v1", "/v2")) else base


def _cohere_chat(_: float | None) -> litellm.AsyncHTTPHandler:
    from litellm.llms.custom_httpx.http_handler import get_async_httpx_client
    return get_async_httpx_client("cohere_chat", params={"ssl_verify": None})


def _gemini_embedding(timeout: float | None) -> litellm.AsyncHTTPHandler:
    from litellm.llms.custom_httpx.http_handler import get_async_httpx_client
    return get_async_httpx_client("vertex_ai", params={"timeout": timeout})


def _ollama_embedding(_: float | None) -> litellm.AsyncHTTPHandler:
    import litellm
    return litellm.module_level_aclient


SDK = Endpoint("sdk")
HTTP = Endpoint("handler")
ANTHROPIC = Endpoint("handler", normalize=lambda base: base.removesuffix("/v1"))
OLLAMA_CHAT = Endpoint("handler", "ollama_chat", _ollama_base)
OLLAMA_EMBED = Endpoint(_ollama_embedding, "ollama", _ollama_base)
COHERE_CHAT = Endpoint(_cohere_chat, "cohere_chat", lambda base: _cohere_endpoint(base, "chat"))
COHERE_EMBED = Endpoint("handler", "cohere_chat", lambda base: _cohere_endpoint(base, "embed"))
GEMINI_EMBED = Endpoint(_gemini_embedding)
