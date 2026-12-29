"""LiteLLM 调用边界的可选快照。

模型可见：原有协议请求；摘要仅供诊断。
Token 影响：零增量。
缓存影响：读取已装配的参数，保留工具和输入项目的原始顺序。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Any, TypedDict

from agent.llm.builtin_recovery import BuiltinRun, builtin_event
from agent.llm.protocol import ChatProtocol, TransportMode
from agent.llm.providers import ProviderError
from agent.llm.providers.speed import SpeedRun
from agent.llm.reasoning import dispatched_effort
from agent.llm.request_prefix import RequestPrefix
from agent.llm.route_history import RouteTrace
from agent.llm.types import UsageInfo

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
    # 原生回放时 input 由同一对象交给 SDK 合并，避免重复散列整条工具链。
    if isinstance(body, dict) and "input" in body and body["input"] is kwargs.get("input"):
        body = {key: value for key, value in body.items() if key != "input"}
    if isinstance(body, dict) and (overrides := _field_digests(body)):
        fields["extra_body"] = overrides
    return fields


@dataclass
class RequestObservation:
    """单次逻辑调用私有的发送记录；重试依次追加，多个调用之间不共享。"""

    attempts: list[dict[str, Any]] = field(default_factory=list)
    capture_fields: bool = True
    on_dispatch: Callable[[str, str], Awaitable[None]] | None = None
    protocol: ChatProtocol | None = field(default=None, init=False)
    reasoning_effort: str | None = field(default=None, init=False)
    model: str = field(default="", init=False)
    fallback_window: int | None = field(default=None, init=False)
    cache_key: str = field(default="", init=False, repr=False, compare=False)
    prefix: RequestPrefix | None = None
    phase: str = ""
    prefix_change: dict[str, Any] = field(default_factory=dict, init=False)
    _working_prefix: RequestPrefix | None = field(default=None, init=False, repr=False)
    _first_attempt: dict[str, Any] = field(default_factory=dict, init=False, repr=False)
    attempt_count: int = field(default=0, init=False)
    # 已向调用方交付不可重放的增量，或服务端已开始执行工具。外部空闲超时也要尊重该标记。
    replay_blocked: bool = field(default=False, init=False)
    route_trace: RouteTrace | None = field(default=None, init=False, repr=False)
    speed: SpeedRun | None = field(default=None, init=False, repr=False)
    speed_report: dict[str, Any] = field(default_factory=dict, init=False)
    builtin_disabled: set[str] = field(default_factory=set, repr=False)
    builtin: BuiltinRun | None = field(default=None, init=False, repr=False)
    intermediate_usage: list[UsageInfo] = field(default_factory=list, init=False, repr=False)

    def settle_usage(self, scope: str | None = None) -> None:
        """中间回执单独计费，避免把两次输入合成一次上下文占用。最终回执由原调用方统计。"""
        if not self.intermediate_usage:
            return
        from agent.llm.scope_usage import current_stats, current_usage_scope

        owner = current_usage_scope() if scope is None else scope
        if owner and (stats := current_stats()) is not None:
            for usage in self.intermediate_usage:
                stats.record(owner, usage)
        self.intermediate_usage.clear()

    def block_replay(self) -> None:
        self.replay_blocked = True
        if self.speed:
            self.speed.started = True

    def guard_replay(self, error: Exception) -> None:
        """消费流的外层也可能先超时，不能把已开始的请求交给下一层重试。"""
        if self.replay_blocked:
            if isinstance(error, ProviderError) and not error.fallback:
                raise error
            raise ProviderError("已收到部分回复或开始执行工具，停止自动重试", category="protocol") from error

    def observe_event(self, kind: str, data: dict[str, Any]) -> str:
        name = builtin_event(kind, data)
        if name:
            self.block_replay()
            if self.builtin:
                self.builtin.observed.add(name)
        return name

    def observe_chat_message(self, message: Any) -> None:
        """拒答或尚未拼齐的本地调用不能被当成一次可恢复的空搜索。"""
        if self.builtin and any(getattr(message, name, None) for name in ("refusal", "tool_calls", "function_call")):
            self.builtin.unsafe = True
            self.block_replay()

    async def record(
        self, kwargs: dict[str, Any], protocol: ChatProtocol, api_type: str, *, transport: TransportMode | None = None,
        thinking: dict[str, Any] | None = None,
    ) -> None:
        # 同一逻辑调用可能经协议降级、模型回退。只在实际参数变化时更新实时展示。
        self.replay_blocked = False
        if self.builtin:
            self.builtin.dispatched(kwargs)
        effort = dispatched_effort(kwargs, responses=protocol == ChatProtocol.RESPONSES, thinking=thinking)
        model = str(kwargs.get("model") or "")
        changed = self.reasoning_effort != effort or self.model != model
        self.protocol, self.reasoning_effort, self.model = protocol, effort, model
        if changed and self.on_dispatch:
            await self.on_dispatch(model, effort)
        self.attempt_count += 1
        if self.prefix is not None:
            try:
                if self._working_prefix is None:
                    self._working_prefix = replace(self.prefix)
                self.prefix_change = self._working_prefix.compare(
                    kwargs, protocol=protocol.value, api_type=api_type,
                    transport=transport.value if transport else "", effort=effort,
                )
            except Exception as exc:
                self.prefix_change = {"observation_error": type(exc).__name__}
            if self.attempt_count == 1:
                self._first_attempt = {"protocol": protocol.value, **self.prefix_change}
        if not self.capture_fields:
            return
        attempt: dict[str, Any] = {
            "attempt": len(self.attempts) + 1, "model": kwargs.get("model"),
            "protocol": protocol.value, "api_type": api_type, "stream": bool(kwargs.get("stream")),
        }
        if transport is not None:
            attempt["transport"] = transport.value
        if self.prefix_change:
            attempt["prefix_change"] = self.prefix_change
        try:
            attempt["fields"] = await asyncio.to_thread(_fingerprint, kwargs)
            if kwargs.get("api_base"):
                attempt["endpoint_hash"] = _digest(kwargs["api_base"])
        except Exception as exc:
            # 高级客户端可接收非 JSON 对象；诊断失败不能改变真实请求的结果。
            attempt["observation_error"] = type(exc).__name__
        self.attempts.append(attempt)

    def confirm_prefix(self) -> None:
        """只有可比较的成功请求可以成为下一次逻辑调用的参照。"""
        if self.prefix and self._working_prefix and "observation_error" not in self.prefix_change:
            self.prefix.accept(self._working_prefix)

    @property
    def request_change(self) -> str:
        """按成功调用分组，重试或路由参数同时变化时不单独归因于工具。"""
        if self.attempt_count > 1:
            return "retry"
        if self.prefix_change.get("changed_fields"):
            return "settings"
        if "observation_error" in self.prefix_change:
            return "unknown"
        return str(self.prefix_change.get("tool_change", ""))

    def cache_diagnostics(self) -> dict[str, Any]:
        """末次发送对比前次尝试。重试时另留首发相对上次成功请求的变化。"""
        if self.protocol is None:
            return {}
        return {
            "protocol": self.protocol.value, "phase": self.phase,
            "attempts": self.attempt_count, **self.prefix_change,
            **({"first_attempt": self._first_attempt} if self.attempt_count > 1 and self._first_attempt else {}),
            **(self.builtin.diagnostics() if self.builtin else {}),
        }


class ObservationKwargs(TypedDict, total=False):
    request_observer: RequestObservation


def observation_kwargs(observer: RequestObservation | None) -> ObservationKwargs:
    """只在布防时向支持观测的客户端传递调用级句柄。"""
    return {"request_observer": observer} if observer is not None else {}
