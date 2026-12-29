"""嵌入协议适配。SDK 以外的原生请求和对应兼容地址由同一处解析。

模型可见：原生文本使用 texts，多模态使用 contents，保留每项的输入顺序。
Token 影响：只按配置的批量上限切分，不拼接或重复输入。
缓存影响：不修改对话前缀，响应经公共向量校验后才可复用。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from agent.vector_space import VectorSpace

if TYPE_CHECKING:
    import httpx

    from agent.llm.config import LLMClientConfig


@dataclass(frozen=True, slots=True)
class EmbeddingRoute:
    """SDK 消费兼容地址，支持原生协议的调用方可使用相应的请求函数。"""

    compatible_endpoint: str
    native: Callable[
        [httpx.AsyncClient, LLMClientConfig, bool, list[str] | list[dict[str, str]]],
        Awaitable[object],
    ] | None = None


def embedding_route(config: LLMClientConfig) -> EmbeddingRoute:
    """显式协议允许自定义网关，自动识别和地址转换仅适用于官方原生端点。"""
    url = (config.base_url or "").strip()
    parts = urlsplit(url)
    official = parts.hostname == "dashscope.aliyuncs.com" and "compatible-mode" not in parts.path.split("/")
    protocol = (config.embedding_protocol or "").strip().lower()
    if protocol == "dashscope_native" or not protocol and official:
        compatible = "https://dashscope.aliyuncs.com/compatible-mode/v1" if official else url
        return EmbeddingRoute(compatible, _dashscope_request)
    return EmbeddingRoute(url)


def embedding_space(config: LLMClientConfig) -> VectorSpace:
    """用协议实际消费的模型标识与端点判定向量兼容性。"""
    from .catalog import CATALOG

    if embedding_route(config).native:
        mode = "multimodal" if config.supports_vision else "native"
        model, endpoint = config.model, config.base_url
    else:
        mode = "sdk"
        model = config.litellm_embed_model
        endpoint = CATALOG[config.api_type].embedding.api_base(config.base_url)
    return VectorSpace.from_model(config.api_type, model, endpoint, mode, config.embedding_dims)


async def _dashscope_request(
    http: httpx.AsyncClient,
    config: LLMClientConfig,
    multimodal: bool,
    inputs: list[str] | list[dict[str, str]],
) -> object:
    kind = "multimodal-embedding" if multimodal else "text-embedding"
    url = f"{config.base_url.rstrip('/')}/services/embeddings/{kind}/{kind}"
    payload: dict[str, Any] = {
        "model": config.model,
        "input": {"contents" if multimodal else "texts": inputs},
    }
    if config.embedding_dims > 0:
        payload["parameters"] = {"dimension": config.embedding_dims}
    headers = {"Content-Type": "application/json"}
    if config.api_key:
        headers["Authorization"] = f"Bearer {config.api_key}"
    headers.update(config.extra_headers)
    response = await http.post(url, json=payload, headers=headers)
    response.raise_for_status()
    return response.json().get("output", {}).get("embeddings")
