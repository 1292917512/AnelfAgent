"""连接目录。一个声明同时驱动协议选择、默认地址、凭据边界和前端能力。

模型看到的请求由对应适配器生成，目录与凭据不进入提示词。
Token 用量不变。缓存沿用原有协议和模型前缀。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from agent.llm.url_utils import split_endpoint_suffix

from . import DRIVERS, ProviderSpec
from .endpoints import (
    ANTHROPIC,
    COHERE_CHAT,
    COHERE_EMBED,
    GEMINI_EMBED,
    HTTP,
    OLLAMA_CHAT,
    OLLAMA_EMBED,
    SDK,
    Endpoint,
)
from .openai_speed import OPENAI_SPEED
from .speed import SpeedAdapter


@dataclass(frozen=True, slots=True)
class ChatBuiltin:
    """把内置声明投影成 Chat Completions 端点的开关和可选参数。"""

    name: str
    flag: str
    options: str = ""


_COMPAT_SEARCH = (ChatBuiltin("web_search", "enable_search", "search_options"),)


@dataclass(frozen=True, slots=True)
class ProviderDefinition:
    api_type: str
    endpoint: str = ""
    common: bool = False
    key_header: str = ""
    extra_headers: tuple[tuple[str, str], ...] = ()
    next_page: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None
    account: ProviderSpec | None = None
    speed: SpeedAdapter | None = None
    chat_builtins: tuple[ChatBuiltin, ...] = ()
    chat: Endpoint = HTTP
    embedding: Endpoint = SDK
    native_responses: bool = False
    prompt_cache_key: bool = False

    @property
    def responses(self) -> Endpoint:
        """桥接请求沿用 Chat 传输，原生 Responses 接收 HTTP handler。"""
        return HTTP if self.native_responses else self.chat

    @property
    def chat_prefix(self) -> str:
        return self.chat.prefix or self.api_type

    def model_name(self, model: str, *, embedding: bool = False) -> str:
        """只剥离本协议的路由前缀，保留模型本身的命名空间。"""
        if self.account:
            # 账号通道只借用 OpenAI 的本地计数口径，不经 LiteLLM 发出请求。
            return model if model.startswith("openai/") else f"openai/{model}"
        prefix = (self.embedding.prefix or self.api_type) if embedding else self.chat_prefix
        head, sep, rest = model.partition("/")
        if head and sep and head in (self.api_type, self.chat_prefix, self.embedding.prefix):
            model = rest
        return f"{prefix}/{model}"

    def chat_tools(self, base_url: str) -> tuple[ChatBuiltin, ...]:
        """官方端点仅使用声明的参数。显式配置内置工具的自定义网关兼容旧参数。"""
        if self.chat_builtins or self.account:
            return self.chat_builtins
        endpoint, shape = split_endpoint_suffix(base_url)
        return _COMPAT_SEARCH if endpoint and endpoint != self.endpoint and shape != "messages" else ()

    @property
    def exportable(self) -> bool:
        """通用 SDK 可否直接使用这个连接的 URL 与密钥。"""
        return self.account is None

    @property
    def billing(self) -> str:
        return "subscription" if self.account else "metered"

    def headers(self, key: str, extra: dict[str, str] | None) -> dict[str, str]:
        """仅供通用连接探测使用。登录凭据只能由自己的驱动使用。"""
        if self.account:
            raise ValueError("请使用授权连接的模型列表")
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        if key and self.key_header:
            headers[self.key_header] = key
        return {**headers, **dict(self.extra_headers), **(extra or {})}

    def suggested_id(self, provider_id: str, remote: str, reserved: set[str]) -> str:
        """优先保留已有的普通连接短名，账号连接和同名模型使用供应商前缀。"""
        short = remote.rsplit("/", 1)[-1] or remote
        if not self.account and short not in reserved:
            return short
        base = f"{provider_id}/{remote}"
        candidate = base
        index = 1
        while candidate in reserved:
            index += 1
            candidate = f"{base}-{index}"
        return candidate

    def public(self) -> dict[str, Any]:
        return {
            "value": self.api_type,
            "group": "common" if self.common else "other",
            "default_base_url": self.endpoint,
            "auth": "account" if self.account else "api_key",
            "billing": self.billing,
            "external_credentials": self.exportable,
            **({"account": self.account.metadata()} if self.account else {}),
        }


def _after_last_id(data: dict[str, Any]) -> dict[str, Any] | None:
    if data.get("has_more") and data.get("last_id"):
        return {"limit": 1000, "after_id": data["last_id"]}
    return None


# 自定义兼容接口可复用已有协议，地址、密钥、代理仍按连接分别配置。
_DEFINITIONS = (
    ProviderDefinition("openai", "https://api.openai.com/v1", common=True, speed=OPENAI_SPEED, chat=SDK,
                       native_responses=True, prompt_cache_key=True),
    ProviderDefinition("anthropic", "https://api.anthropic.com/v1", common=True, key_header="x-api-key", chat=ANTHROPIC,
                       extra_headers=(("anthropic-version", "2023-06-01"),), next_page=_after_last_id),
    ProviderDefinition("ollama", "http://127.0.0.1:11434/v1", chat=OLLAMA_CHAT, embedding=OLLAMA_EMBED),
    ProviderDefinition("gemini", "https://generativelanguage.googleapis.com/v1beta", embedding=GEMINI_EMBED),
    ProviderDefinition("azure", chat=SDK, native_responses=True, prompt_cache_key=True),
    ProviderDefinition("deepseek", "https://api.deepseek.com/v1"),
    ProviderDefinition("groq", "https://api.groq.com/openai/v1"),
    ProviderDefinition("bedrock"),
    ProviderDefinition("vertex_ai"),
    ProviderDefinition("mistral", "https://api.mistral.ai/v1"),
    ProviderDefinition("cohere", "https://api.cohere.com/v2", chat=COHERE_CHAT, embedding=COHERE_EMBED),
    ProviderDefinition("huggingface", "https://router.huggingface.co/v1"),
    ProviderDefinition("cloudflare"),
    ProviderDefinition("openrouter", "https://openrouter.ai/api/v1", embedding=HTTP),
    ProviderDefinition("together_ai", "https://api.together.xyz/v1"),
    ProviderDefinition("fireworks_ai", "https://api.fireworks.ai/inference/v1"),
    ProviderDefinition("perplexity", "https://api.perplexity.ai", chat=SDK, embedding=HTTP),
    ProviderDefinition("cerebras", "https://api.cerebras.ai/v1", chat=SDK),
    ProviderDefinition("xai", "https://api.x.ai/v1"),
    ProviderDefinition("sambanova", "https://api.sambanova.ai/v1", chat=SDK, embedding=HTTP),
    ProviderDefinition("volcengine", "https://ark.cn-beijing.volces.com/api/v3", chat=SDK, embedding=HTTP),
    ProviderDefinition("dashscope", "https://dashscope.aliyuncs.com/compatible-mode/v1",
                       chat_builtins=_COMPAT_SEARCH, chat=SDK, embedding=HTTP),
    *(ProviderDefinition(key, spec.endpoint, account=spec, speed=spec.speed, prompt_cache_key=spec.prompt_cache_key)
      for key, spec in DRIVERS.items()),
)
CATALOG = {entry.api_type: entry for entry in _DEFINITIONS}
if len(CATALOG) != len(_DEFINITIONS):
    raise ValueError("供应商协议重复注册")

EXPORTABLE_TYPES = frozenset(key for key, entry in CATALOG.items() if entry.exportable)
CHAT_ENDPOINTS = {
    prefix: entry.chat for entry in _DEFINITIONS if entry.exportable for prefix in (entry.api_type, entry.chat_prefix)
}
