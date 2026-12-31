"""主思维的协作式会话切换。只有栈顶能推进，挂起者等原调用返回，不重放工具。

模型可见：已接手的会话也能在工具批次边界切换，恢复时由执行层附上结果。
Token 影响：每次切换复用普通回复，不为调度调用模型；同时保留的上下文有界。
缓存影响：各执行保留自身的前缀、工具链和上下文变量，调度状态不进入前缀。
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable, Coroutine, Iterator
from contextlib import contextmanager
from contextvars import Context, copy_context
from dataclasses import dataclass, field
from time import monotonic

from core.activity import current_activity_owner

_Outcomes = list[tuple[str, bool]]
_MAX_PAUSED = 4


@dataclass(slots=True)
class _Frame:
    scope: str
    task_name: str = ""
    targets: deque[str] = field(default_factory=deque)
    outcomes: _Outcomes = field(default_factory=list)
    since: float = field(default_factory=monotonic)
    context: Context | None = None
    task: asyncio.Task[bool] | None = None
    entered: bool = False
    yielded: asyncio.Future[None] = field(default_factory=lambda: asyncio.get_running_loop().create_future())
    resume: asyncio.Future[_Outcomes] | None = None

    def take_results(self) -> _Outcomes:
        results, self.outcomes = self.outcomes, []
        return results


class ConversationAttention:
    """由主 worker 唯一驱动。工具只登记意图，子执行显式交还控制权后才能推进其他会话。"""

    def __init__(self) -> None:
        self._stack: list[_Frame] = []

    def snapshot(self) -> list[dict[str, object]]:
        now = monotonic()
        return [
            {"scope": frame.scope, **({"task_name": frame.task_name} if frame.task_name else {}),
             "state": "active" if frame is self._stack[-1] else "paused",
             "elapsed_seconds": int(now - frame.since), "selected": list(frame.targets)}
            for frame in self._stack
        ]

    @contextmanager
    def enter(self, scope: str, *, allow_root: bool) -> Iterator[bool]:
        root = not self._stack
        if root and allow_root:
            owner = current_activity_owner.get()
            task_name = owner["owner_id"] if owner and owner["kind"] == "task" else ""
            self._stack.append(_Frame(scope, task_name=task_name))
        elif root or self._stack[-1].scope != scope or self._stack[-1].entered \
                or self._stack[-1].task is not asyncio.current_task():
            yield False
            return
        frame = self._stack[-1]
        frame.entered = True
        try:
            yield True
        finally:
            frame.entered = False
            if root:
                self._stack.pop()

    def owns(self, origin: str) -> bool:
        return bool(self._stack) and self._stack[-1].entered and self._stack[-1].scope == origin

    def is_paused(self, scope: str) -> bool:
        return any(frame.scope == scope for frame in self._stack[:-1])

    def request(self, scope: str, origin: str) -> bool:
        if not self.owns(origin) or len(self._stack) > _MAX_PAUSED or any(f.scope == scope for f in self._stack):
            return False
        targets = self._stack[-1].targets
        if scope not in targets:
            targets.append(scope)
        return True

    def defer(self, scope: str) -> None:
        for frame in self._stack:
            if scope in frame.targets:
                frame.targets.remove(scope)

    def has_targets(self, origin: str) -> bool:
        return self.owns(origin) and bool(self._stack[-1].targets)

    async def service(
        self, can_start: Callable[[str], bool], execute: Callable[[str], Coroutine[object, object, bool]],
    ) -> _Outcomes:
        """嵌套请求只挂起当前执行，最外层循环逐个接手或恢复，不递归调用回复函数。"""
        frame = self._stack[-1]
        frame.context = copy_context()
        if len(self._stack) > 1:
            frame.resume = asyncio.get_running_loop().create_future()
            frame.yielded.set_result(None)
            return await frame.resume

        try:
            while True:
                current = self._stack[-1]
                if current.targets:
                    target = current.targets.popleft()
                    if not can_start(target):
                        continue
                    child = _Frame(target)
                    self._stack.append(child)
                    assert current.context is not None
                    child.task = asyncio.create_task(
                        execute(target), name="session-reply", context=current.context.copy(),
                    )
                    current = child
                elif current is frame:
                    return frame.take_results()
                else:
                    assert current.resume is not None
                    current.yielded = asyncio.get_running_loop().create_future()
                    current.resume.set_result(current.take_results())
                    current.resume = None
                    current.context = None

                # 驱动者只等待正在执行的这一层。收到让路信号前绝不启动另一段回复。
                task = current.task
                assert task is not None
                await asyncio.wait((task, current.yielded), return_when=asyncio.FIRST_COMPLETED)
                if task.done():
                    self._stack.pop()
                    # 子会话单独停止时仍应恢复原工作。主工作取消由外层 finally 统一清理。
                    completed = not task.cancelled() and task.result()
                    self._stack[-1].outcomes.append((current.scope, completed))
        finally:
            # 取消自主工作或关闭时，由内向外释放会话所有权与回执上下文。
            while len(self._stack) > 1:
                child = self._stack[-1]
                if child.task is not None:
                    child.task.cancel()
                    await asyncio.gather(child.task, return_exceptions=True)
                self._stack.pop()
            frame.context = None
