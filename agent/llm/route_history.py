"""仅保存有上限的进程内路由诊断，不保存消息、账户、端点、异常原文或请求体。

模型看不到诊断记录。Token 仅复用返回的用量，不触发探测。
缓存与账本由原调用路径维护，本模块没有副作用。
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from copy import deepcopy
from threading import Lock
from typing import TYPE_CHECKING, Any

from agent.llm.providers import ProviderError
from agent.llm.resilience import classify_llm_error

if TYPE_CHECKING:
    from agent.llm.llm_client import LLMClient
    from agent.llm.providers.speed import SpeedRun
    from agent.llm.routing_policy import RoutingPolicy
    from agent.llm.types import ChatResult


_SKIPS = frozenset({
    "quota_paused", "background_blocked", "fallback_blocked", "metered_blocked",
    "not_in_pool", "changed", "disabled", "provider_off", "signed_out", "authorization",
    "credentials_error", "fallback_off", "window", "empty_pool", "unavailable",
})


def failure_code(exc: BaseException) -> str:
    if isinstance(exc, asyncio.CancelledError):
        return "cancelled"
    if isinstance(exc, ProviderError):
        if exc.code in _SKIPS or exc.code in {"builtin_no_output", "builtin_unsafe"}:
            return exc.code
        if exc.category in {"quota", "protocol", "auth", "param_error", "rate_limit", "context_overflow"}:
            return exc.category
        if exc.status in (401, 403):
            return "auth"
        if exc.status == 429:
            return "rate_limit"
        return "server_error" if exc.status >= 500 else "provider_error"
    return classify_llm_error(exc).category.value if isinstance(exc, Exception) else "unknown"


class RouteHistory:
    """每个管理器独立，最近的记录在前。并发读写只在提交快照时持锁。"""

    def __init__(self, limit: int = 80) -> None:
        self._lock = Lock()
        self._rows: deque[dict[str, Any]] = deque(maxlen=limit)

    def begin(self, purpose: str, *, kind: str = "chat") -> RouteTrace:
        return RouteTrace(self, purpose, kind)

    def append(self, entry: dict[str, Any]) -> None:
        with self._lock:
            self._rows.appendleft(entry)

    def recent(self, limit: int = 30) -> list[dict[str, Any]]:
        with self._lock:
            rows = list(self._rows)[:max(0, limit)]
        return deepcopy(rows)


class RouteTrace:
    def __init__(self, history: RouteHistory, purpose: str, kind: str) -> None:
        self._history = history
        self._purpose = purpose
        self._kind = kind
        self._started = time.monotonic()
        self._attempt_at = self._started
        self._steps: deque[dict[str, Any]] = deque(maxlen=32)
        self._current: dict[str, Any] = {}
        self._first = ""
        self._closed = False
        self.speed: SpeedRun | None = None
        self.builtin: dict[str, Any] = {}

    def attempt(self, client: LLMClient, policy: RoutingPolicy) -> None:
        self.speed = None
        self.builtin = {}
        cfg = client.config
        provider_id = str(getattr(cfg, "provider_id", ""))[:512]
        self._attempt_at = time.monotonic()
        self._current = {
            "model_id": str(getattr(cfg, "name", ""))[:512], "provider_id": provider_id,
            "billing": policy.billing(provider_id, getattr(cfg, "api_type", "")),
        }
        self._first = self._first or self._current["model_id"]

    def step(self, code: str = "", *, cancelled: bool = False) -> None:
        if not self._current:
            return
        state = "skipped" if code in _SKIPS else "failed" if code else "used"
        self._steps.append({
            **(self.speed.fields() if self.speed else {}),
            **self.builtin,
            **self._current, "outcome": "cancelled" if cancelled else state,
            "reason": code, "duration_ms": round((time.monotonic() - self._attempt_at) * 1000),
        })
        self._current = {}

    def complete(
        self, result: ChatResult | None = None, *, error: BaseException | None = None, cancelled: bool = False,
        effort: str = "",
    ) -> dict[str, Any]:
        if self._closed:
            return {}
        self._closed = True
        self.step(failure_code(error) if error else "", cancelled=cancelled)
        last = self._steps[-1] if self._steps else {}
        success = error is None and not cancelled
        summary: dict[str, Any] = {
            **{key: last[key] for key in ("requested_speed", "actual_speed", "speed_downgraded",
                                           "builtin_fallback", "builtin_tools", "builtin_events") if key in last},
            "purpose": self._purpose, "kind": self._kind, "requested": self._first,
            "model_id": last.get("model_id", ""), "provider_id": last.get("provider_id", ""),
            "billing": last.get("billing", ""), "fallback": success and self._first != last.get("model_id", ""),
            "status": "cancelled" if cancelled else "ok" if success else "failed",
        }
        usage = getattr(result, "usage", None)
        if result is not None:
            result.route = dict(summary)
        self._history.append({
            **summary, "at": time.time(), "duration_ms": round((time.monotonic() - self._started) * 1000),
            "steps": list(self._steps), "effort": effort or getattr(result, "reasoning_effort", None) or "",
            "reason": failure_code(error) if error else "",
            "input_tokens": usage.total_input_tokens if usage else None,
            "output_tokens": usage.completion_tokens if usage else None,
        })
        return summary
