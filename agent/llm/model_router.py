"""模型路由的候选顺序、能力筛选和发送前校验。

模型只看到适配后的原始请求。Token 不增加，跳过已失效的候选不会消耗额度。
缓存沿用所选客户端，路由状态不写入提示词。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from agent.llm.config import LLMClientConfig, ModelType
from agent.llm.providers import DRIVERS, ProviderError, get_driver
from agent.llm.routing_policy import RoutingPolicy

if TYPE_CHECKING:
    from agent.llm.llm_client import LLMClient


@dataclass(frozen=True, slots=True)
class Requirements:
    kind: ModelType = ModelType.CHAT
    tools: bool = False
    vision: bool = False
    accepts: Callable[[LLMClient], bool] | None = None

    def matches(self, client: LLMClient) -> bool:
        cfg = client.config
        return (
            cfg.active
            and self.kind.value in cfg.routing_types
            and (not self.tools or cfg.supports_tools)
            and (not self.vision or cfg.supports_vision)
            and (self.accepts is None or self.accepts(client))
        )


@dataclass(frozen=True, slots=True)
class Availability:
    """只读本地可用性。保留持久选择，临时暂停不改变优先级。"""

    state: str = "ready"
    until: float = 0

    def fields(self) -> dict[str, Any]:
        return {"availability": self.state, **({"paused_until": self.until} if self.until else {})}

    def require(self) -> None:
        if self.state == "paused":
            raise ProviderError("供应商请求已暂停，请检查用量后恢复", code="quota_paused", fallback=True)
        if self.state in {"disabled", "provider_off", "changed"}:
            raise ProviderError("候选模型已停用或能力已变化", code=self.state, fallback=True)
        if self.state == "credentials_error":
            raise ProviderError("无法读取本机账号凭据", code=self.state)
        if self.state != "ready":
            raise ProviderError("请先登录并允许使用账号额度", code=self.state)


def availability(cfg: LLMClientConfig, cache: dict[str, Availability] | None = None) -> Availability:
    if not cfg.connection_enabled:
        return Availability("provider_off")
    if not cfg.enabled:
        return Availability("disabled")
    if cfg.api_type not in DRIVERS:
        return Availability()
    if cache is not None and cfg.connection_id in cache:
        return cache[cfg.connection_id]
    try:
        status = get_driver(cfg).status()
        if not status["authorized"]:
            state = Availability("authorization" if status["signed_in"] else "signed_out")
        elif status["paused"]:
            state = Availability("paused", status.get("until") or 0)
        else:
            state = Availability()
    except ProviderError:
        state = Availability("credentials_error")
    if cache is not None:
        cache[cfg.connection_id] = state
    return state


@dataclass(frozen=True, slots=True)
class ModelRouter:
    clients: Mapping[str, LLMClient]
    priorities: Mapping[str, list[str]]
    default_chat: str
    policy: RoutingPolicy

    def ordered(self, needs: Requirements, *, exclude: str | None = None) -> list[LLMClient]:
        ids = self.priorities.get(needs.kind.value, [])
        if needs.kind == ModelType.CHAT:
            default = self.clients.get(self.default_chat)
            if default and default.config.can_be_default_chat:
                ids = list(dict.fromkeys((self.default_chat, *ids)))
        return [
            client for mid in ids
            if mid != exclude and (client := self.clients.get(mid)) is not None and needs.matches(client)
        ]

    def default(self) -> LLMClient | None:
        candidates = self.ordered(Requirements())
        # 创建客户端到补齐优先级之间也能选中已声明的对话模型。
        registered = {c.config.name for c in candidates}
        candidates.extend(c for mid, c in self.clients.items() if mid not in registered and Requirements().matches(c))
        return next((c for c in candidates if c.config.supports_tools), candidates[0] if candidates else None)

    def preferred(self, purpose: str, inherited: LLMClient, needs: Requirements) -> LLMClient:
        """未显式指定时读取用途首选。暂停和授权状态由派发层判定，避免绕过回退策略。"""
        rule = self.policy.rule(purpose)
        if needs.kind != ModelType.CHAT:
            return inherited
        for mid in rule.models:
            client = self.clients.get(mid)
            if client is not None and needs.matches(client):
                return client
        if not rule.include_remaining:
            raise ProviderError("本用途的专用候选中没有已启用且满足能力的模型", code="empty_pool")
        return inherited

    def standbys(self, purpose: str, kind: ModelType, available: list[LLMClient]) -> list[LLMClient]:
        rule = self.policy.rule(purpose)
        if kind != ModelType.CHAT or not rule.models and rule.include_remaining:
            return available
        by_id = {candidate.config.name: candidate for candidate in available}
        pool = [by_id.pop(mid) for mid in rule.models if mid in by_id]
        if rule.include_remaining:
            pool.extend(by_id.values())
        return pool

    def require(self, client: LLMClient, needs: Requirements, purpose: str, *, fallback: bool) -> None:
        if isinstance(getattr(client, "config", None), LLMClientConfig):
            self.policy.check(client.config, purpose, fallback=fallback, chat=needs.kind == ModelType.CHAT)
        self.check(client, needs).require()

    def check(self, client: LLMClient, needs: Requirements) -> Availability:
        """候选可能经过上一次调用或退避等待。每次实际请求都重新核对。"""
        cfg = getattr(client, "config", None)
        if not isinstance(cfg, LLMClientConfig):  # 注入的 ChatModel 只需满足调用协议。
            return Availability()
        if not cfg.active:
            return availability(cfg)
        if self.clients.get(cfg.name, client) is not client or not needs.matches(client):
            return Availability("changed")
        return availability(cfg)
