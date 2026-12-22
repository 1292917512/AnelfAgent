"""会话级长期记忆读写限制。

模型在动态区获知限制，保留本轮工作上下文，按需决定读写。
受限时增加一条短说明，关闭时省去记忆检索和笔记内容。
不向稳定前缀追加状态，关闭时移除记忆来源。
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Literal, Protocol

from core.latebind import LateBinding
from core.tool_context import request_trace

MemoryMode = Literal["normal", "read-only", "off"]


class SessionPolicy(Protocol):
    """原文与记忆策略的读取和写入排序接口。"""

    has_exclusions: bool

    def known_mode(self, scope: str) -> MemoryMode: ...
    def commit_lock(self, scope: str) -> asyncio.Lock: ...
    async def pending_mode(self, scope: str, ids: frozenset[int]) -> MemoryMode: ...
    async def exclude_pending(self, scope: str, ids: frozenset[int], mode: MemoryMode) -> None: ...
    async def valid_sources(self, rows: list[dict]) -> bool: ...
    async def cancelled_sources(self, ids: tuple[int, ...]) -> dict[int, tuple[str, float]]: ...


sessions_port: LateBinding[SessionPolicy] = LateBinding("memory.sessions")
_rank = {"normal": 0, "read-only": 1, "off": 2}


@dataclass
class MemoryBoundary:
    scope: str
    floor: MemoryMode
    inputs: frozenset[int]


_parents: ContextVar[tuple[MemoryBoundary, ...]] = ContextVar("memory_limits", default=())


def mode_for(scope: str) -> MemoryMode:
    """查询会话实际策略，独立维护任务使用其自身的范围。"""
    return sessions_port.get().known_mode(scope) if sessions_port.bound else "normal"


def effective_mode(scope: str) -> MemoryMode:
    modes = [mode_for(scope), mode_for(request_trace().get("scope", ""))]
    for parent in _parents.get():
        parent.floor = max(parent.floor, mode_for(parent.scope), key=_rank.__getitem__)
        modes.append(parent.floor)
    return max(modes, key=_rank.__getitem__)


@contextmanager
def memory_boundary(scope: str, inputs: frozenset[int] = frozenset()) -> Iterator[None]:
    token = _parents.set((*_parents.get(), MemoryBoundary(scope, effective_mode(scope), inputs)))
    try:
        yield
    finally:
        _parents.reset(token)


async def observe_inputs(scope: str, ids: frozenset[int], *, private: bool = False) -> None:
    parents = _parents.get()
    if not parents or parents[-1].scope != scope:
        return
    turn = parents[-1]
    if not sessions_port.bound:
        if private and turn.floor == "normal":
            turn.floor = "read-only"
        return
    sessions = sessions_port.get()
    new_ids = ids - turn.inputs
    turn.inputs |= ids
    floor = effective_mode(scope)
    if ids and floor != "off":
        floor = max(floor, await sessions.pending_mode(scope, ids), key=_rank.__getitem__)
    if private and floor == "normal":
        floor = "read-only"
    if floor != turn.floor or private:
        new_ids = turn.inputs
    turn.floor = floor
    if new_ids and floor != "normal":
        await sessions.exclude_pending(scope, new_ids, floor)


def session_preview(scope: str, text: str) -> str:
    """跨会话只公开允许记忆的来源正文。"""
    return text if mode_for(scope) == "normal" else ""
