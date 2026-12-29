"""可选的账号供应商。标准 API Key 供应商沿用原有客户端和配置。

模型只收到目标供应商适配后的请求。注册表不增加 token，也不改提示缓存。
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from agent.llm.builtin_specs import BUILTIN_TOOL_TYPES
from core.network import ProxyMode

from .openai_speed import CHATGPT_SPEED, account_speeds
from .speed import SpeedAdapter

if TYPE_CHECKING:
    from agent.llm.config import LLMClientConfig, ProviderConfig
    from agent.llm.llm_client import LLMClient
    from agent.llm.request_observation import RequestObservation
    from agent.llm.types import ChatStreamDelta


class ProviderError(RuntimeError):
    """经过脱敏的供应商错误。已输出或拒绝授权的请求不能自动重放。"""

    def __init__(
        self, message: str, *, fallback: bool = False, code: str = "", status: int = 0, category: str = "",
        param: str = "",
    ) -> None:
        super().__init__(message)
        self.category = category
        self.fallback = fallback
        self.code = code
        self.status = status
        self.param = param


class AccountDriver(Protocol):
    def status(self) -> dict[str, Any]: ...
    async def login(self) -> None: ...
    async def cancel(self) -> None: ...
    async def logout(self) -> bool: ...
    async def catalog(self) -> list[dict[str, Any]]: ...
    async def resume(self) -> None: ...
    def stream(
        self,
        client: LLMClient,
        messages: list[dict],
        *,
        options: dict | None = None,
        tools: list[dict] | None = None,
        tool_choice: Any = None,
        request_observer: RequestObservation | None = None,
    ) -> AsyncGenerator[ChatStreamDelta, None]: ...


@dataclass(frozen=True)
class ProviderSpec:
    title: str
    endpoint: str
    usage_url: str
    factory: Callable[[str, ProxyMode], AccountDriver]
    features: tuple[str, ...] = ()
    protocol: str = "responses"
    usage_scope: str = ""
    disconnect_help_url: str = ""
    speed: SpeedAdapter | None = None
    prompt_cache_key: bool = False
    speed_lookup: Callable[[str, str], dict[str, str] | None] | None = None

    @property
    def builtin_tools(self) -> frozenset[str]:
        return BUILTIN_TOOL_TYPES.intersection(self.features)

    def metadata(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "usage_url": self.usage_url,
            "features": list(self.features),
            "builtin_tools": sorted(self.builtin_tools),
            "protocol": self.protocol,
            **({"usage_scope": self.usage_scope} if self.usage_scope else {}),
            **({"disconnect_help_url": self.disconnect_help_url} if self.disconnect_help_url else {}),
        }


def _chatgpt(connection_id: str, proxy_mode: ProxyMode) -> AccountDriver:
    from .chatgpt import ChatGPT

    return ChatGPT(connection_id, proxy_mode)


# 不在导入阶段创建目录、监听器、连接或客户端。
DRIVERS = {
    "chatgpt_plan": ProviderSpec(
        "ChatGPT",
        "https://api.openai.com/v1",
        "https://chatgpt.com/settings/usage",
        _chatgpt,
        ("web_search", "summary", "verbosity"),
        usage_scope="registration",
        speed=CHATGPT_SPEED,
        prompt_cache_key=True,
        speed_lookup=account_speeds,
        disconnect_help_url="https://help.openai.com/en/articles/20001542-using-your-chatgpt-plan-in-other-apps-and-sites",
    ),
}


def get_driver(config: ProviderConfig | LLMClientConfig) -> AccountDriver:
    if not config.connection_id or config.api_type not in DRIVERS:
        raise ProviderError("请先配置账号供应商")
    return DRIVERS[config.api_type].factory(config.connection_id, config.proxy_mode)
