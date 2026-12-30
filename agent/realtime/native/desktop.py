"""原生通话的有限委派。模型不能指定动作参数、改写用户原话或索取屏幕文件。

模型可见：可选声明三个无参数函数，结果仅含状态和输入释放事实。Mind 接收原用户的完整按键定稿。
Token：开启函数后增加三份短声明和每次几十个 token 的回执。没有屏幕帧、音频或输入文本回传。
缓存：只涉及当前原生连接及一次正常用户消息，Anelf 稳定前缀不变。
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from agent.realtime.desktop import stop_command
from agent.realtime.echo import is_echo
from agent.realtime.shortcuts import parse_shortcut
from core.log import log

from .base import DesktopTransport, NativeEvent, NativeFunction, ToolReplies

if TYPE_CHECKING:
    from agent.realtime.session import RealtimeSession

Delegate = Callable[[str, int], Awaitable[bool]]
_TASK = re.compile(r"(?:桌面任务|desktop task)[，,。:：\s]+(?=\S)", re.IGNORECASE)


class NativeDesktop:
    """仅接纳明确开启的按键轮。凭通话内单调轮次和函数编号去重，取消后不可复用。"""

    def __init__(self, session: RealtimeSession, client: DesktopTransport, delegate: Delegate) -> None:
        self.session = session
        self.client = client
        self._delegate = delegate
        self._turn = 0
        self._pressed = False
        self._released = 0.0
        self._text = ""
        self._requests: set[str] = set()
        self._receipts: dict[str, tuple[int, NativeFunction, dict[str, Any]] | None] = {}
        self._task: asyncio.Task[None] | None = None
        self._state = "idle"

    def press(self) -> None:
        self.revoke()
        self._pressed = self.session.desktop_enabled
        self.session.input_gap = False

    def begin(self, turn_id: int) -> None:
        self._turn = turn_id if self._pressed and self.session.desktop_enabled else 0
        self._state = "listening"
        self._released = 0.0
        self._text = ""
        self._requests.clear()
        self.client.bind_input(self._turn)

    def release(self) -> None:
        self._pressed = False
        self._released = time.monotonic()
        if self.session.input_gap:
            self.revoke()

    def revoke(self) -> None:
        target = self.session.desktop
        if target and target.turn_id == self._turn and target.live:
            target.stop("原生语音委派已撤回")
        self._pressed = False
        self._state = "cancelled"
        self._turn = 0
        self._text = ""
        if self._task and not self._task.done():
            self._task.cancel()
        self._task = None

    def current(self, turn_id: int) -> bool:
        session = self.session
        return bool(turn_id and self._turn == turn_id == session.turn_id and self._released
                    and session.desktop_enabled and not session.closed and not session.ptt_active
                    and not session.input_gap)

    def _start(self) -> None:
        """函数请求和输入定稿允许任意先后。唯一投递源为用户的原始转写。"""
        if (not self.current(self._turn) or self._task or not self._text
                or time.monotonic() - self._released > 20):
            return
        shortcut = parse_shortcut(self._text, self.session.last_scroll)
        if not shortcut:
            if not _TASK.match(self._text) or (self.client.desktop_tools and not self._requests):
                return
        if is_echo(self.session.spoken_recent, self._text, captured_at=self._released,
                   push_to_talk=False, short_command=True):
            self._state = "echo"
            return
        self._state = "submitting"
        task = self._task = asyncio.create_task(self._submit(self._text, self._turn), name="rt.native.delegate")
        self.session.desktop_tasks.add(task)
        task.add_done_callback(self.session.desktop_tasks.discard)

    async def _submit(self, text: str, turn_id: int) -> None:
        try:
            if self.current(turn_id):
                accepted = await self._delegate(text, turn_id)
                if self.current(turn_id):
                    self._state = "accepted" if accepted else "failed"
                    await self.session.sink.send_event("rt_desktop_task", {"turn_id": turn_id, "state": self._state})
        except Exception as exc:
            log(f"原生语音委派失败: {type(exc).__name__}", "WARNING", tag="实时语音")
            if self.current(turn_id):
                self._state = "failed"

    def transcript(self, event: NativeEvent) -> None:
        if event.role != "user" or not event.final or not self.current(event.input_turn):
            return
        text = event.text.strip()
        if not text or len(text) > 2048 or (self._text and self._text != text):
            self.revoke()
            return
        self._text = text
        self._start()

    def _result(self, call: NativeFunction, turn_id: int) -> dict[str, Any]:
        if not call.empty_arguments or not self.current(turn_id):
            return {"state": "denied"}
        if call.name == "anelf_delegate":
            if len(self._requests) >= 16:
                return {"state": "denied"}
            self._requests.add(call.call_id)
            self._start()
            if self._task or self._state == "echo":
                return {"state": self._state}
            return {"state": "awaiting_transcript" if not self._text else "denied"}
        target = self.session.desktop
        if call.name == "anelf_status":
            if not target:
                return {"state": "idle"}
            return {"state": "running" if target.live and target.operation_id else "stopping" if target.operation_id
                    else "settled", **target.last_receipt}
        if call.name == "anelf_stop" and stop_command(self._text):
            # PTT 按下时已同步停原任务，不能用迟到的调用编号取消后续动作。
            return {"state": "stopping" if target and target.operation_id and target.stopped else "idle"}
        return {"state": "denied"}

    async def tools(self, event: NativeEvent) -> bool:
        if not self.client.desktop_tools:
            return False
        if event.kind == "tool_cancel":
            if self._requests.intersection(event.cancelled):
                self.revoke()
            for cid in event.cancelled:
                # 取消可能先于函数帧到达。保留已撤销编号，避免迟到请求重新触发委派。
                self._receipts[cid] = None
            self._trim_receipts()
            return False
        results: ToolReplies = []
        seen: set[str] = set()
        fresh = False
        for call in event.calls:
            if call.call_id in seen:
                continue
            seen.add(call.call_id)
            prior = self._receipts.get(call.call_id)
            if call.call_id in self._receipts:
                payload = (prior[2] if prior and prior[:2] == (event.input_turn, call) and self.current(event.input_turn)
                           else {"state": "stale"})
            else:
                fresh = True
                payload = self._result(call, event.input_turn)
                self._receipts[call.call_id] = (event.input_turn, call, payload)
            results.append((call, payload))
        self._trim_receipts()
        resume = bool(fresh and not self.session.ptt_active and (
            self.current(event.input_turn) or not event.input_turn))
        await self.client.send_tool_results(results, resume=resume)
        return resume

    def _trim_receipts(self) -> None:
        while len(self._receipts) > 128:
            self._receipts.pop(next(iter(self._receipts)))
