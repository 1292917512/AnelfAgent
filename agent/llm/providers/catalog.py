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
    prefix: str = ""
    common: bool = False
    key_header: str = ""
    extra_headers: tuple[tuple[str, str], ...] = ()
    next_page: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None
    account: ProviderSpec | None = None
    speed: SpeedAdapter | None = None
    chat_builtins: tuple[ChatBuiltin, ...] = ()
    # 此类 Chat 适配器的 client 参数要求 SDK 对象，代理和连接池经 model_network 传递。
    chat_sdk: bool = False
    # 部分向量适配器与同一供应商的 Chat 使用不同的客户端类型。
    embedding_handler: bool = False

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
    ProviderDefinition("openai", "https://api.openai.com/v1", common=True, speed=OPENAI_SPEED, chat_sdk=True),
    ProviderDefinition("anthropic", "https://api.anthropic.com/v1", common=True, key_header="x-api-key",
                       extra_headers=(("anthropic-version", "2023-06-01"),), next_page=_after_last_id),
    ProviderDefinition("ollama", "http://127.0.0.1:11434/v1", prefix="ollama_chat"),
    ProviderDefinition("gemini", "https://generativelanguage.googleapis.com/v1beta"),
    ProviderDefinition("azure", chat_sdk=True),
    ProviderDefinition("deepseek", "https://api.deepseek.com/v1"),
    ProviderDefinition("groq", "https://api.groq.com/openai/v1"),
    ProviderDefinition("bedrock"),
    ProviderDefinition("vertex_ai"),
    ProviderDefinition("mistral", "https://api.mistral.ai/v1"),
    ProviderDefinition("cohere", "https://api.cohere.com/v2", prefix="cohere_chat", embedding_handler=True),
    ProviderDefinition("huggingface", "https://router.huggingface.co/v1"),
    ProviderDefinition("cloudflare"),
    ProviderDefinition("openrouter", "https://openrouter.ai/api/v1", embedding_handler=True),
    ProviderDefinition("together_ai", "https://api.together.xyz/v1"),
    ProviderDefinition("fireworks_ai", "https://api.fireworks.ai/inference/v1"),
    ProviderDefinition("perplexity", "https://api.perplexity.ai", chat_sdk=True, embedding_handler=True),
    ProviderDefinition("cerebras", "https://api.cerebras.ai/v1", chat_sdk=True),
    ProviderDefinition("xai", "https://api.x.ai/v1"),
    ProviderDefinition("sambanova", "https://api.sambanova.ai/v1", chat_sdk=True, embedding_handler=True),
    ProviderDefinition("volcengine", "https://ark.cn-beijing.volces.com/api/v3", chat_sdk=True, embedding_handler=True),
    ProviderDefinition("dashscope", "https://dashscope.aliyuncs.com/compatible-mode/v1",
                       chat_builtins=_COMPAT_SEARCH, chat_sdk=True, embedding_handler=True),
    *(ProviderDefinition(key, spec.endpoint, account=spec, speed=spec.speed) for key, spec in DRIVERS.items()),
)
CATALOG = {entry.api_type: entry for entry in _DEFINITIONS}
if len(CATALOG) != len(_DEFINITIONS):
    raise ValueError("供应商协议重复注册")

EXPORTABLE_TYPES = frozenset(key for key, entry in CATALOG.items() if entry.exportable)
