"""语音输入与该消息实际发起的桌面操作关联。每个通话持有自己的目标，按完整会话和运行编号撤销。

模型可见：只有命中当前桌面任务的完整停令在本地处理，其余语音走原有定稿路径。
Token：停令不额外发起推理，进度和释放回执只下发到通话端。
缓存：不注入常驻提示，不改稳定前缀。
"""

from __future__ import annotations

import asyncio
import re
import unicodedata
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from agent.execution_control import execution_control_port, request_execution_stop
from core.log import log

if TYPE_CHECKING:
    from agent.realtime.session import RealtimeSession
    from agent.realtime.shortcuts import DesktopShortcut
    from core.desktop_window import WindowGeometry

STOP_ONSET_MS = 120

_STOP_ZH = r"(?:停|停下|停止|停手|暂停|别动|停一下|停一停|停下来|停止操作|停止输入|停止桌面操作)"
_POLITE = r"(?:请先|请|先)?"
_STOP = re.compile(rf"{_POLITE}{_STOP_ZH}|stop")
_CORRECTION = re.compile(
    rf"{_POLITE}(?:{_STOP_ZH}|等一下|等等)"
    r"(?:[，,。!！\s]*(?:改成|改为|换成)|[，,。!！\s]+(?:不要|先别|请改))"
)


def stop_command(text: str) -> bool:
    """只接受独立祈使句，保留否定、引用、问号和听写上下文。"""
    phrase = unicodedata.normalize("NFKC", text).strip().casefold().rstrip("。.!！")
    return _STOP.fullmatch("".join(phrase.split())) is not None


def stop_before_correction(text: str) -> bool:
    """用户先叫停再改口时，仍将整句话交给思维。"""
    return bool(_CORRECTION.match(text.strip()))


@dataclass(slots=True)
class VoiceDesktopTurn:
    """登记真实动作后才具备停手资格。旧转写只持有录音开始时的目标。"""

    session: RealtimeSession = field(repr=False)
    scope: str
    message_id: str
    turn_id: int
    run_id: str = ""
    operation_id: str = ""
    stopped: bool = False
    settled: bool = False
    _cancel: Callable[[str], None] | None = None
    _pause: Callable[[bool], None] | None = None
    _holds: set[int] = field(default_factory=set)
    _last_update: float = 0
    _sender: asyncio.Task[None] | None = field(default=None, repr=False)
    _pending_update: dict[str, Any] | None = field(default=None, repr=False)
    last_receipt: dict[str, Any] = field(default_factory=dict)
    shortcut: DesktopShortcut | None = field(default=None, repr=False)

    @property
    def live(self) -> bool:
        return bool(self.run_id and not self.settled and not self.stopped
                    and (self.operation_id or self.session.turn_id == self.turn_id))

    def attach(self, run_id: str, operation_id: str, cancel: Callable[[str], None],
               pause: Callable[[bool], None], *, window: WindowGeometry | None = None) -> bool:
        if (not run_id or not operation_id or self.operation_id or self.stopped or self.settled
                or (self.run_id and self.run_id != run_id) or (self.shortcut and self.shortcut.window != window)):
            return False
        self.run_id, self.operation_id = run_id, operation_id
        self._cancel, self._pause = cancel, pause
        self._last_update = 0
        self.last_receipt.clear()
        if self._holds:
            pause(True)
        self._notify("paused" if self._holds else "running")
        return True

    def progress(self, completed: int, total: int, verifying: bool = False) -> None:
        if not self.live or not self.operation_id or self._holds:
            return
        now = asyncio.get_running_loop().time()
        if not verifying and now - self._last_update < 0.2:
            return
        self._last_update = now
        self._notify("verifying" if verifying else "running", completed=completed, total=total)

    def finish(self, operation_id: str, receipt: dict[str, Any]) -> None:
        if self.operation_id != operation_id:
            return
        self._cancel = self._pause = None
        self.last_receipt = {k: receipt[k] for k in (
            "input_outcome", "completed", "total", "input_released", "status", "verification", "effect",
        ) if k in receipt}
        if (self.shortcut and self.shortcut.command.kind == "scroll" and self.session.desktop is self
                and not self.stopped and self.session.allows_shortcut(self.turn_id)
                and receipt.get("status") == "completed" and receipt.get("input_released")
                and receipt.get("effect") == "changed" and receipt.get("settled") is True):
            from agent.realtime.shortcuts import LastScroll
            self.session.last_scroll = LastScroll(self.shortcut.window, self.shortcut.command.amount)
        self._notify("settled", **self.last_receipt)
        self.operation_id = ""

    def hold(self, turn_id: int) -> None:
        """自由通话确认有声后先暂停输入，在有效定稿到达前不依据部分转写执行。"""
        if self.stopped or self.settled:
            return
        self._holds.add(turn_id)
        if self._pause and len(self._holds) == 1:
            self._pause(True)
            self._notify("paused")

    def release(self, turn_id: int) -> None:
        if turn_id in self._holds:
            self._holds.remove(turn_id)
            if self._pause and not self._holds and not self.stopped:
                self._pause(False)
                self._notify("running")

    def stop(self, reason: str) -> None:
        """立即阻止后续桌面步骤，后台通知原执行轮，不等待工作进程清理或网络下行。"""
        if self.stopped or self.settled:
            return
        self.stopped = True
        if not self.run_id:
            return
        if self._cancel:
            self._cancel(reason)
            self._notify("stopping")
        if execution_control_port.bound:
            self._spawn(self._stop_run(reason))

    async def _stop_run(self, reason: str) -> None:
        try:
            await request_execution_stop(scope=self.scope, run_id=self.run_id, reason=reason)
        except Exception as exc:
            log(f"语音停止执行未确认: {type(exc).__name__}", "WARNING", tag="实时语音")

    def _spawn(self, work: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        task = asyncio.create_task(work, name=f"rt.desktop.{self.turn_id}")
        tasks = self.session.desktop_tasks
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        return task

    def _notify(self, state: str, **fields: Any) -> None:
        session = self.session
        if session.closed or session.desktop is not self:
            return
        session.desktop_revision += 1
        self._pending_update = dict(state=state, turn_id=self.turn_id, operation_id=self.operation_id,
                                    revision=session.desktop_revision, **fields)
        if self._sender is None or self._sender.done():
            self._sender = self._spawn(self._send_updates())

    async def _send_updates(self) -> None:
        """进度是最新状态。网络背压期间只保留下一份快照，停手请求独立交付。"""
        session = self.session
        while self._pending_update and not session.closed and session.desktop is self:
            payload, self._pending_update = self._pending_update, None
            try:
                await session.sink.send_event("rt_desktop", payload)
            except Exception as exc:
                log(f"语音桌面回执下行失败: {type(exc).__name__}", "DEBUG", tag="实时语音")
