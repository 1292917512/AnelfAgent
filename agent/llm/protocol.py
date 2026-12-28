"""LLM 协议能力矩阵：Chat Completions / Responses。"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import FrozenSet

from agent.llm.builtin_specs import BUILTIN_ITEMS, BUILTIN_TOOL_TYPES, BUILTINS, BuiltinSpec
from agent.llm.providers.catalog import CATALOG

__all__ = [
    "BUILTINS", "BUILTIN_ITEMS", "BUILTIN_TOOL_TYPES", "CHAT_PROTOCOLS", "BuiltinSpec",
    "ChatProtocol", "ProviderCapability", "TransportMode", "get_provider_capability",
    "is_native_responses_provider", "resolve_chat_protocol",
]


class ChatProtocol(str, Enum):
    """模型对话协议。"""

    CHAT_COMPLETIONS = "chat_completions"
    RESPONSES = "responses"
    AUTO = "auto"


class TransportMode(str, Enum):
    """Responses 实际传输模式。"""

    NATIVE = "native"
    BRIDGE = "bridge"
    UNSUPPORTED = "unsupported"


@dataclass(frozen=True, slots=True)
class ProviderCapability:
    """单个 api_type 的 Responses 能力声明。"""

    create: TransportMode
    stream: TransportMode
    retrieve: TransportMode
    delete: TransportMode
    cancel: TransportMode
    compact: TransportMode
    previous_response_id: TransportMode
    builtin_tools: TransportMode


_NATIVE = ProviderCapability(
    create=TransportMode.NATIVE,
    stream=TransportMode.NATIVE,
    retrieve=TransportMode.NATIVE,
    delete=TransportMode.NATIVE,
    cancel=TransportMode.NATIVE,
    compact=TransportMode.NATIVE,
    previous_response_id=TransportMode.NATIVE,
    builtin_tools=TransportMode.NATIVE,
)

_BRIDGE = ProviderCapability(
    create=TransportMode.BRIDGE,
    stream=TransportMode.BRIDGE,
    retrieve=TransportMode.UNSUPPORTED,
    delete=TransportMode.UNSUPPORTED,
    cancel=TransportMode.UNSUPPORTED,
    compact=TransportMode.UNSUPPORTED,
    previous_response_id=TransportMode.UNSUPPORTED,
    builtin_tools=TransportMode.UNSUPPORTED,
)

_UNSUPPORTED = ProviderCapability(
    create=TransportMode.UNSUPPORTED,
    stream=TransportMode.UNSUPPORTED,
    retrieve=TransportMode.UNSUPPORTED,
    delete=TransportMode.UNSUPPORTED,
    cancel=TransportMode.UNSUPPORTED,
    compact=TransportMode.UNSUPPORTED,
    previous_response_id=TransportMode.UNSUPPORTED,
    builtin_tools=TransportMode.UNSUPPORTED,
)

CHAT_PROTOCOLS: FrozenSet[str] = frozenset(item.value for item in ChatProtocol)

def get_provider_capability(api_type: str) -> ProviderCapability:
    """返回指定 api_type 的 Responses 能力矩阵。"""
    provider = CATALOG.get(api_type)
    if provider is None or not provider.exportable:
        return _UNSUPPORTED
    return _NATIVE if provider.native_responses else _BRIDGE


def is_native_responses_provider(api_type: str) -> bool:
    return get_provider_capability(api_type).create == TransportMode.NATIVE


def resolve_chat_protocol(
    configured: str,
    *,
    api_type: str,
) -> ChatProtocol:
    """解析模型配置中的 chat_protocol。

    auto：openai/azure 优先 Responses（native 直连；端点未实现 /responses
    时由 LLMClient 记忆 404 并回退 chat_completions），其余 api_type 回退
    chat_completions。显式 responses 即绝对走官方 /responses 接口
    （非 openai 系 api_type 无官方端点，经 litellm bridge 桥接）。
    """
    value = (configured or ChatProtocol.CHAT_COMPLETIONS.value).strip().lower()
    if value not in CHAT_PROTOCOLS:
        raise ValueError(f"无效的 chat_protocol: {configured}")
    protocol = ChatProtocol(value)
    if protocol != ChatProtocol.AUTO:
        return protocol
    if is_native_responses_provider(api_type):
        return ChatProtocol.RESPONSES
    return ChatProtocol.CHAT_COMPLETIONS
