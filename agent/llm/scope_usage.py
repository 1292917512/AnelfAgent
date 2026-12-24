"""按会话累计模型调用与已结束的回复，由运行时注入增量写盘回调。

模型可见：用量归属仅用于观测与请求的缓存路由。
Token 影响：统计不增加任何模型输入。
缓存影响：临时反思沿用父会话归属，不改动正文或工具顺序。
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
from contextvars import ContextVar, Token
from typing import TYPE_CHECKING

from core.async_helper import finish_owned, spawn
from core.config import get_config_int, register_configs_safe
from core.lifecycle import Lifecycle
from core.log import log

if TYPE_CHECKING:
    from agent.llm.types import UsageInfo

usage_scope_var: ContextVar[str] = ContextVar("usage_scope", default="")


def bind_usage_scope(scope: str) -> Token:
    """绑定用量归属 scope（返回 token 供 reset_usage_scope）。"""
    return usage_scope_var.set(scope)


def reset_usage_scope(token: Token) -> None:
    """复位 bind_usage_scope 的绑定。"""
    usage_scope_var.reset(token)


def current_usage_scope() -> str:
    """读取当前绑定的用量归属 scope（未绑定为空串）。"""
    return usage_scope_var.get()


def is_ephemeral_scope(scope: str) -> bool:
    """一次性反思使用父会话记账，不独立建行。"""
    return scope.startswith("reflect:")


_UsageBatch = Mapping[str, Mapping[str, int]]
_UsageWriter = Callable[[_UsageBatch], Awaitable[None]]
_MAX_SCOPES = 200


class ScopeUsageStats:
    """缓冲所有会话的增量，回复结束、达到调用阈值或生命周期收尾时合并提交。"""

    def __init__(self, flush_callback: _UsageWriter | None = None) -> None:
        self._acc: dict[str, Counter[str]] = {}
        self._flush_callback = flush_callback
        self._lock = asyncio.Lock()
        self._scheduled = False
        self._pending_calls = 0
        self._write_failed = False

    def _entry(self, scope: str) -> Counter[str] | None:
        if not scope or is_ephemeral_scope(scope):
            return None
        if scope not in self._acc:
            if len(self._acc) >= _MAX_SCOPES and (not self._flush_callback or self._write_failed):
                log("用量账本暂不可写，缓冲区已满，未记录新会话", "WARNING", tag="统计")
                return None
            self._acc[scope] = Counter()
        return self._acc[scope]

    def record(self, scope: str, usage: UsageInfo) -> None:
        """按真实输入统一计量，原生 Anthropic 的缓存读写计入输入一次。"""
        if (entry := self._entry(scope)) is None:
            return
        prompt = usage.total_input_tokens
        entry.update(
            llm_calls=1, prompt_tokens=prompt, completion_tokens=usage.completion_tokens,
            total_tokens=prompt + usage.completion_tokens, cache_read_tokens=usage.cache_read_input_tokens,
        )
        self._pending_calls += 1
        self._schedule_flush()

    async def finish_turn(self, scope: str) -> None:
        """无模型用量的回复也计轮次，随本批合并提交迟到的后台用量。"""
        if (entry := self._entry(scope)) is not None:
            entry["turns"] += 1
        await self.flush()

    def _schedule_flush(self) -> None:
        if self._scheduled or self._flush_callback is None or not self._pending_calls:
            return
        threshold = max(1, get_config_int("usage_stats_flush_every", 20))
        if self._pending_calls < threshold and len(self._acc) < _MAX_SCOPES:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        self._scheduled = True
        spawn(self._flush_scheduled(), name="scope_usage.flush")

    async def _flush_scheduled(self) -> None:
        try:
            await self.flush()
        finally:
            self._scheduled = False
        if not self._write_failed:
            self._schedule_flush()

    async def flush(self) -> None:
        """调用方被取消时也先确认提交结果，避免重试已经提交的增量。"""
        if self._flush_callback is None:
            return
        async with self._lock:
            if self._acc:
                await finish_owned(asyncio.create_task(self._commit(self._flush_callback)))

    async def _commit(self, write: _UsageWriter) -> None:
        """写入期间的新调用进入下一批。只有写入本身失败或取消时才恢复快照。"""
        batch, self._acc = self._acc, {}
        self._pending_calls = 0
        try:
            await write(batch)
        except (Exception, asyncio.CancelledError) as exc:
            for key, delta in batch.items():
                self._acc.setdefault(key, Counter()).update(delta)
            if isinstance(exc, asyncio.CancelledError):
                raise
            self._write_failed = True
            log(f"会话用量写入失败，保留 {len(batch)} 个会话等待重试: {exc}", "WARNING", tag="统计")
        else:
            self._write_failed = False

    def snapshot(self) -> dict[str, dict[str, int]]:
        """只返回尚未写盘的用量。"""
        return {scope: dict(delta) for scope, delta in self._acc.items()}


def current_stats() -> ScopeUsageStats | None:
    """未启动完整运行时的独立模型调用不持有会话账本。"""
    stats = Lifecycle.get("scope_usage")
    return stats if isinstance(stats, ScopeUsageStats) else None


_SCOPE_USAGE_CONFIGS = {
    "mind/usage": {
        "usage_stats_flush_every": {
            "description": "每 N 次模型调用合并写入会话用量，回复结束、心跳维护和正常关停时也会提交。",
            "default": 20,
            "advanced": True,
            "unit": "次",
        },
    },
}

register_configs_safe(_SCOPE_USAGE_CONFIGS)
