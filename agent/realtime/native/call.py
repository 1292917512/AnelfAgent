"""原生通话的输入边界与事件转发。麦克风、重采样和回复各自只保留当前通话状态。

模型接收自由语音流或达到最短时长的一次点按，松键发明确的结束事件。
Token 节省来自不发送误触的短按，断线不重放语音。
缓存沿用原生服务端的会话，不写入聊天前缀。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from agent.audio.pcm import PcmResampler
from agent.realtime.arbiter import PRIORITY_REPLY, Utterance
from agent.realtime.echo import note_spoken
from agent.realtime.playback import PlaybackFrame
from agent.realtime.session import CallMode, RealtimeSession, SessionState
from core.audio_frames import MAX_FRAME_DURATION_MS
from core.config import get_config_bool, get_config_int
from core.log import log

from .base import DesktopTransport, NativeEvent, NativeRealtimeClient
from .desktop import Delegate, NativeDesktop


class NativeCall:
    """每个原生会话只有一个事件读端，和连接一起关闭或重新建立。"""

    def __init__(
        self, session: RealtimeSession, client: NativeRealtimeClient,
        stop: Callable[[str], Awaitable[None]], *, delegate: Delegate | None = None,
    ) -> None:
        self.session = session
        self._client = client
        self._stop = stop
        self._pump: asyncio.Task[None] | None = None
        self._resampler = PcmResampler(session.sample_rate, client.input_rate)
        self._minimum = max(100, min(5000, get_config_int("voice_min_utterance_ms", 300)))
        self._pending = bytearray()
        self._started = False
        self._has_turn = False
        self._unit: Utterance | None = None
        self._continuing = False
        self.desktop: NativeDesktop | None = None
        if delegate and isinstance(client, DesktopTransport):
            client.desktop_tools = get_config_bool("realtime_native_tools", False)
            self.desktop = NativeDesktop(session, client, delegate)

    async def start(self) -> None:
        await self._client.connect(manual=self.session.call_mode is CallMode.PTT)
        if self.session.closed:
            await self._client.close()
            return
        self._pump = asyncio.create_task(self._run(), name=f"rt.native.{self.session.owner}")

    async def close(self) -> None:
        if self.desktop:
            self.desktop.revoke()
        task, self._pump = self._pump, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._pending.clear()
        self._started = self._has_turn = False
        self._unit = None
        self._resampler.flush()
        await self._client.close()

    async def discard_input(self) -> None:
        """新设备不继承上一台设备尚未松键的语音。"""
        self._pending.clear()
        if self._started:
            await self.switch()

    async def switch(self) -> None:
        """固定断句的服务重建连接，沿用已选账号、端点和模型，不重放麦克风。"""
        self._pending.clear()
        self._resampler.flush()
        if not self._started and await self._client.update_mode(
            manual=self.session.call_mode is CallMode.PTT,
        ):
            return
        await self.close()
        await self.session.interrupt()
        try:
            await self.start()
        except Exception:
            await self.fail("切换语音模式时连接失败，请重新呼叫")
            raise
        await self.session.sink.send_event("rt_error", {
            "level": "info", "message": "原生语音通道已重新连接，提供方的对话上下文已重置",
        })

    async def press(self) -> None:
        if self.desktop:
            self.desktop.press()
        self._continuing = False
        if self.session.state is not SessionState.LISTENING:
            await self.session.interrupt()
            await self._client.interrupt()
        self._has_turn = False
        self._unit = None

    async def feed(self, pcm: bytes) -> None:
        if self.session.call_mode is CallMode.PTT and not self._started:
            self._pending.extend(pcm)
            if len(self._pending) < self.session.sample_rate * self._minimum // 1000 * 2:
                return
            pcm = bytes(self._pending)
            self._pending.clear()
            self._started = self._has_turn = True
            self.session.next_turn()
            if self.desktop:
                self.desktop.begin(self.session.turn_id)
            await self._client.begin_input()
        if data := self._resampler.feed(pcm):
            await self._client.send_audio(data)

    async def release(self) -> None:
        self._pending.clear()
        if self.desktop:
            self.desktop.release()
        if self._started:
            self._started = False
            if tail := self._resampler.flush():
                await self._client.send_audio(tail)
            await self.session.set_state(SessionState.THINKING)
            await self._client.end_input()

    async def _run(self) -> None:
        reason = "提供方已结束语音通话"
        try:
            async for event in self._client.events():
                if self.session.closed:
                    return
                if event.kind == "error":
                    reason = event.message
                    break
                await self._route(event)
        except Exception as exc:
            reason = f"原生语音处理失败（{type(exc).__name__}）"
        await self.fail(reason)

    async def fail(self, reason: str) -> None:
        if self.session.closed:
            return
        log(f"原生语音通道中断: {reason}", "WARNING", tag="实时语音")
        try:
            await self.session.sink.send_event("rt_error", {
                "level": "error", "message": reason, "closed": True,
            })
        finally:
            await self._stop(self.session.owner)

    async def _route(self, event: NativeEvent) -> None:
        session = self.session
        if event.kind in {"tool_calls", "tool_cancel"}:
            if self.desktop:
                self._continuing = await self.desktop.tools(event)
        elif event.kind == "speech_started":
            if session.call_mode is CallMode.FREE:
                if session.state is not SessionState.LISTENING:
                    await session.interrupt()
                self._unit = None
                self._has_turn = True
                session.next_turn()
        elif event.kind == "audio" and not session.ptt_active:
            if not self._has_turn:
                session.next_turn()
                self._has_turn = True
            if self._unit is None:
                if session.lane.active is not None:
                    session.cancel_playback()
                self._unit = session.lane.submit(
                    turn_id=session.turn_id, priority=PRIORITY_REPLY, source="native", starter=None,
                )
                await session.set_state(SessionState.SPEAKING)
            if self._unit is None or not session.lane.is_active(self._unit):
                return
            step = event.sample_rate * MAX_FRAME_DURATION_MS // 1000 * 2
            if len(event.pcm) % 2 or step <= 0:
                raise ValueError("无效的语音帧")
            self._unit.produced += 1
            for start in range(0, len(event.pcm), step):
                session.playback.push(PlaybackFrame(
                    event.pcm[start:start + step], event.sample_rate, self._unit.turn_id, unit=self._unit,
                ))
        elif event.kind == "transcript" and not (session.ptt_active and event.role == "assistant"):
            if event.final and event.role == "assistant" and self._unit is not None:
                note_spoken(session.spoken_recent, event.text, unit=self._unit.uid)
            if self.desktop:
                self.desktop.transcript(event)
            await session.sink.send_event(
                "rt_final" if event.final else "rt_partial",
                {"text": event.text, "role": event.role, "turn_id": event.input_turn or session.turn_id},
            )
        elif event.kind == "turn_complete" and not session.ptt_active:
            if self._unit is not None:
                unit, self._unit = self._unit, None
                session.lane.finish(unit, push_final=lambda u: session.playback.finish(u.turn_id, u))
                session.lane.settled(unit)
            elif session.state is SessionState.THINKING:
                await session.set_state(SessionState.LISTENING)
            self._has_turn = self._continuing
            self._continuing = False
