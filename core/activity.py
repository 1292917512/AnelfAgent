"""执行过程的轮次归属与生命周期事件，不参与模型上下文或追踪开关。"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Mapping
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, AsyncIterator, Iterator, Literal, TypedDict

from core.event_bus import event_bus
from core.log import current_log_actor
from core.observation import ExecutionObservation
from core.tool_context import request_trace

EVENT_ACTIVITY_STARTED = "activity_started"
EVENT_ACTIVITY_FINISHED = "activity_finished"
EVENT_ACTIVITY_CONTEXT = "activity_context"
EVENT_ACTIVITY_UPDATE = "activity_context_update"
EVENT_ACTIVITY_STEP = "activity_step"
EVENT_BACKGROUND_TASK_UPDATED = "background_task_updated"
ACTIVITY_TEXT_LIMIT = 16000
current_activity_id: ContextVar[str] = ContextVar("activity_id", default="")
activity_ancestors: ContextVar[tuple[str, ...]] = ContextVar("activity_ancestors", default=())
current_activity_owner: ContextVar[dict[str, str] | None] = ContextVar("activity_owner", default=None)


def tool_step_id(payload: dict[str, Any], generation: int = 0) -> str:
    """工具 ID 仅在一次模型响应内唯一，展示步骤还需区分执行轮次。"""
    return f'tool:{payload.get("iteration", generation)}:{payload.get("tool_id", "")}'


def tool_step_status(payload: Mapping[str, Any]) -> Literal["interrupted", "deferred", "failed", "completed"]:
    """工具结束事件中，取消优先，未派发的暂缓没有执行成败。"""
    if payload.get("cancelled"):
        return "interrupted"
    if payload.get("outcome") == "deferred":
        return "deferred"
    return "completed" if payload.get("success") else "failed"


def model_step_status(payload: Mapping[str, Any]) -> Literal["cancelled", "failed", "completed"]:
    """模型取消和失败可能没有异常文本，终态以显式结果为准。"""
    if payload.get("cancelled"):
        return "cancelled"
    return "failed" if payload.get("success") is False or payload.get("error") else "completed"


class ActivityInitiator(TypedDict):
    """触发执行的消息发送者，仅用于展示，不参与身份授权。"""

    id: str
    name: str


class ActivityLimit(TypedDict):
    """实际触发的执行限制及配置键；不持有前端路由或展示文案。"""

    kind: str
    value: int
    config_keys: list[str]


@contextmanager
def activity_owner(*, kind: str, label: str, owner_id: str = "", scope: str = "", trigger: str = "") -> Iterator[None]:
    """为任务及嵌套执行声明可展示的身份，随异步调用树传递。"""
    token = current_activity_owner.set({"kind": kind, "label": label, "owner_id": owner_id, "origin_scope": scope, "trigger": trigger})
    try:
        yield
    finally:
        current_activity_owner.reset(token)


@dataclass
class TurnTiming:
    """从收到输入起计算单调时间偏移，嵌套执行独立计时。"""
    origin: float
    offsets: dict[str, int] = field(default_factory=dict)

    def mark(self, name: str) -> None:
        self.offsets.setdefault(name, max(0, round((time.monotonic() - self.origin) * 1000)))


_timing: ContextVar[TurnTiming | None] = ContextVar("turn_timing", default=None)


def current_turn_offsets(turn_id: str) -> Mapping[str, int] | None:
    """给同一轮次的观测者提供实时只读视图，不在事件中传递可变对象。"""
    timing = _timing.get()
    if timing is None or current_activity_id.get() != turn_id:
        return None
    return MappingProxyType(timing.offsets)


def mark_turn(name: str) -> None:
    timing = _timing.get()
    if timing is not None:
        timing.mark(name)


@dataclass
class ActivityHandle:
    """执行轮次的最终状态。"""

    status: str = "completed"
    error: str = ""
    turn_id: str = ""
    limit: ActivityLimit | None = None
    started_at: float = field(default_factory=time.time)
    through_message_id: int = 0


@dataclass
class ActivityStep:
    """过程阶段的结果摘要，仅供观测，不参与执行决策。"""

    detail: str = ""
    status: Literal["done", "error", "interrupted"] = "done"


@asynccontextmanager
async def activity_step(name: str) -> AsyncIterator[ActivityStep]:
    """发布等待或处理阶段的开始与终态，异常与取消保持原语义。"""
    step = ActivityStep()
    identity = {"id": uuid.uuid4().hex, "turn_id": current_activity_id.get(), "name": name, "ts": time.time()}
    observation = ExecutionObservation()
    try:
        with observation:
            await event_bus.emit(EVENT_ACTIVITY_STEP, {**identity, "status": "running"})
            yield step
    finally:
        await event_bus.emit(EVENT_ACTIVITY_STEP, {
            **identity, "status": "interrupted" if observation.cancelled else "error" if observation.error else step.status,
            "duration_ms": round(observation.elapsed_ms), "detail": step.detail,
            "error": str(observation.error or ""),
        })


@asynccontextmanager
async def activity_scope(
    turn_id: str, scope: str, *, label: str = "", kind: str = "reflection",
    trigger: str = "", initiator: ActivityInitiator | None = None,
    can_stop: bool = False, message_id: str = "", received_ns: int = 0, queued_ns: int = 0,
) -> AsyncIterator[ActivityHandle]:
    """为并行及嵌套执行绑定独立轮次，并在所有退出路径发出终态。"""
    parent_id = current_activity_id.get()
    ancestors = (*activity_ancestors.get(), parent_id) if parent_id and kind != "conversation" else ()
    lineage = activity_ancestors.set(ancestors)
    token = current_activity_id.set(turn_id)
    handle = ActivityHandle(turn_id=turn_id)
    timing = None
    if kind == "conversation" and received_ns:
        timing = TurnTiming(time.monotonic() - max(0, time.time_ns() - received_ns) / 1e9)
        if queued_ns >= received_ns:
            timing.offsets["queued"] = round((queued_ns - received_ns) / 1e6)
        timing.mark("started")
    clock_token = _timing.set(timing)
    try:
        await event_bus.emit(EVENT_ACTIVITY_STARTED, {
            "turn_id": turn_id, "scope": scope, "started_at": handle.started_at,
            "origin_scope": request_trace().get("scope", scope),
            "parent_id": parent_id, "actor": current_log_actor(),
            "trigger": trigger, "initiator": initiator,
            "can_stop": can_stop, **({"message_id": message_id} if message_id else {}),
            "label": label, "kind": kind, **(current_activity_owner.get() or {}),
        })
        yield handle
    except asyncio.CancelledError:
        handle.status = "cancelled"
        raise
    except BaseException as exc:
        handle.status = "failed"
        handle.error = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        try:
            await event_bus.emit(EVENT_ACTIVITY_FINISHED, {
                "turn_id": turn_id, "status": handle.status, "error": handle.error, "limit": handle.limit,
                **({"timing_ms": dict(timing.offsets)} if timing else {}),
                **({"through_message_id": handle.through_message_id} if handle.through_message_id else {}),
            })
        finally:
            _timing.reset(clock_token)
            current_activity_id.reset(token)
            activity_ancestors.reset(lineage)
