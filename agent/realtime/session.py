"""实时语音会话 — 状态机、轮次令牌、打断与播放写任务。

一个 RealtimeSession 对应一条全双工语音对话通道（一个 WS 连接一个）：
- LISTENING：接收麦克风帧 → 端点检测 → 流式 ASR（partial 展示）；
- THINKING：语音收束定稿 → 用户消息经统一入口进思维（等回复）；
- SPEAKING：回复增量文本 → TTS 管线 → 播放队列 → 下行音频帧。

轮次令牌（turn_id）：每轮用户语音 +1，贯穿 ASR 定稿 → 思维 → TTS →
播放帧——打断（barge-in）即 turn_id+1 并清空上一轮的合成/播放链路，
下行端凭 turn_id 丢弃过期音频（听感"立刻闭嘴"）。

打断语义：SPEAKING/THINKING 中检测到新的语音起始且 realtime_barge_in
开启 → 取消 TTS 任务、清空播放队列、发 interrupted 收束帧、回到
LISTENING 收听新一段；思维的文本回复不打断（继续流入聊天记录）。
"""

from __future__ import annotations

import asyncio
import enum
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Deque, Dict, Optional, Set

from agent.audio.pcm import PcmWindow
from agent.audio.streaming import AsrEvent
from agent.realtime.arbiter import SpeakLane, Utterance
from agent.realtime.echo import SpokenHistory, note_spoken
from agent.realtime.playback import PcmResampler, PlaybackFrame, PlaybackQueue, PlaybackReceipt
from agent.realtime.recognition import StreamingTurn
from agent.voice.preprocess import PcmPreprocessor, create_preprocessor
from agent.voice.session import VoiceDelivery
from agent.voice.turn_detection import TurnDetector, create_turn_detector
from core.audio_frames import ALLOWED_SAMPLE_RATES, MAX_FRAME_DURATION_MS
from core.log import log

if TYPE_CHECKING:
    from agent.realtime.desktop import VoiceDesktopTurn
    from agent.realtime.native.call import NativeCall
    from agent.realtime.shortcuts import LastScroll

_LOG_TAG = "实时语音"
_RECEIPT_GRACE = 3.0

SendAudio = Callable[[bytes, int], Awaitable[None]]
"""下行音频帧（pcm, sample_rate）——连接层负责编码为二进制帧。"""
SendEvent = Callable[[str, Dict[str, Any]], Awaitable[None]]
"""下行 JSON 事件（rt_state/rt_partial/rt_final/audio_done 等）。"""


@dataclass
class RealtimeSink:
    """会话的下行出口（由 WS 连接层注册；断连时随会话一并摘除）。"""

    send_audio: SendAudio
    send_event: SendEvent
    playback_ack: bool = False


class SessionState(enum.Enum):
    LISTENING = "listening"
    THINKING = "thinking"
    SPEAKING = "speaking"


class CallMode(str, enum.Enum):
    """通话模式：轮次边界的裁决者（管线其余环节两模式共享）。"""

    FREE = "free"
    """自由通话：端点检测裁决轮次边界（常开麦全双工）。"""
    PTT = "ptt"
    """点按通话：按键信号裁决轮次边界（按下收音、松开收束，端点检测旁路）。"""


@dataclass
class RealtimeSession:
    """一条全双工语音会话（引擎每 owner 持有一个）。"""

    owner: str
    delivery: VoiceDelivery
    sample_rate: int
    sink: RealtimeSink
    state: SessionState = SessionState.LISTENING
    turn_id: int = 0
    detector: TurnDetector = field(init=False)
    """端点检测器（auto 梯队：语义端点 → VAD → 能量法）。"""
    preprocessor: PcmPreprocessor = field(init=False)
    """输入预处理链（降噪 → 增益 → 限幅；全关直通）。"""
    playback: PlaybackQueue = field(default_factory=PlaybackQueue)
    asr_session: StreamingTurn | None = None
    asr_tasks: set[asyncio.Task[list[AsrEvent]]] = field(default_factory=set)
    pre_roll: PcmWindow = field(default_factory=PcmWindow)
    """确认语音起始或插话前的有界 PCM 窗口。"""
    barge_pending: bool = False
    voice_inputs: Deque[str] = field(default_factory=lambda: deque(maxlen=32))
    """当前通话近期语音的消息编号，用于识别打断前的迟到事件。"""
    native: NativeCall | None = None
    desktop: VoiceDesktopTurn | None = field(default=None, repr=False)
    _shortcuts_from: int | None = field(default=None, init=False, repr=False)
    """桌面口令仅对开启后开始的按键轮生效，包括延迟定稿的录音。"""
    desktop_revoked_through: int = -1
    """此轮及之前的语音不得再派发桌面输入，转写和普通回复仍可交付。"""
    desktop_revision: int = 0
    last_scroll: LastScroll | None = field(default=None, repr=False)
    input_gap: bool = False
    desktop_tasks: set[asyncio.Task[None]] = field(default_factory=set, repr=False)
    finalizers: Set[asyncio.Task[None]] = field(default_factory=set)
    finalize_task: Optional[asyncio.Task] = None
    """语音收束处理任务（ASR 定稿/声纹/用户轮入库离线化，不阻塞麦克风帧流）。"""
    lane: SpeakLane = field(default_factory=SpeakLane)
    """播报车道：全部 TTS 播报的串行化与归因（生产任务由车道持有）。"""
    call_mode: CallMode = CallMode.FREE
    """通话模式（自由/点按；引擎在 start/set_call_mode 时改写）。"""
    ptt_active: bool = False
    """PTT 按键按下中（收音门控；仅 call_mode=ptt 时有意义）。"""
    tts_pipeline: Any = None
    """当前回复轮的 TTS 管线（引擎驱动；增量文本入口）。"""
    writer_task: Optional[asyncio.Task] = None
    receipt: PlaybackReceipt | None = None
    last_playback: str = ""
    last_say_error: str = ""
    """最近一次主动语音的失败原因（无失败为空；realtime_status 暴露给 AI 确认）。"""
    spoken_recent: SpokenHistory = field(default_factory=lambda: deque(maxlen=256), repr=False)
    """已成功下行首帧的口播句及时间，完整播完仍以播放回执为准。"""
    closed: bool = False

    def __post_init__(self) -> None:
        self.detector = create_turn_detector(self.sample_rate)
        self.preprocessor = create_preprocessor(self.sample_rate)

    # ------------------------------------------------------------------
    # 状态迁移（rt_state 事件随迁随发，前端状态条据此渲染）
    # ------------------------------------------------------------------

    async def set_state(self, state: SessionState) -> None:
        if self.state is state or self.closed:
            return
        self.state = state
        await self.sink.send_event("rt_state", {
            "state": state.value, "turn_id": self.turn_id,
        })

    @property
    def pcm_buffer(self) -> bytearray:
        """当前轮次原音；流式转写、整段兜底与留存共用。"""
        return self.asr_session.pcm if self.asr_session is not None else bytearray()

    def next_turn(self) -> int:
        self.turn_id += 1
        return self.turn_id

    @property
    def desktop_enabled(self) -> bool:
        return self._shortcuts_from is not None

    @desktop_enabled.setter
    def desktop_enabled(self, enabled: bool) -> None:
        if not enabled:
            self._shortcuts_from = None
            self.last_scroll = None
        elif self._shortcuts_from is None:
            self._shortcuts_from = self.turn_id + 1

    def allows_shortcut(self, turn_id: int) -> bool:
        """原生语音和级联转写都只接受本次开启之后、未撤销的当前按键轮。"""
        return (not self.closed and self.call_mode is CallMode.PTT and self._shortcuts_from is not None
                and self._shortcuts_from <= turn_id == self.turn_id and turn_id > self.desktop_revoked_through)

    @property
    def receiving_voice(self) -> bool:
        return self.ptt_active or self.detector.in_speech

    @property
    def connected(self) -> bool:
        return self.writer_task is not None and not self.writer_task.done() and not self.closed

    # ------------------------------------------------------------------
    # 播放写任务：播放队列 → 重采样分帧 → 下行
    # ------------------------------------------------------------------

    def start_writer(self, playback_rate: int) -> None:
        rate = playback_rate if playback_rate in ALLOWED_SAMPLE_RATES else 48000
        self.writer_task = asyncio.create_task(
            self._writer_loop(rate), name=f"rt.writer.{self.owner}")

    async def pause_writer(self) -> None:
        """断线时停旧写端，未下发的队列留给重挂连接。"""
        task, self.writer_task = self.writer_task, None
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if self.state is SessionState.SPEAKING and self.playback.empty and self.lane.active is None:
            self.state = SessionState.LISTENING

    def cancel_playback(self) -> None:
        self.playback.clear()
        self.last_playback = "interrupted"
        if self.receipt is not None and not self.receipt.result.done():
            self.receipt.result.set_result(False)

    async def _finish_playback(
        self, frame: PlaybackFrame, samples: int, remaining: float, generation: int,
    ) -> None:
        """客户端支持回执时等最后一个音源结束，旧客户端沿用下行完成语义。"""
        payload: dict[str, Any] = {"turn_id": frame.turn_id, "interrupted": False}
        receipt = PlaybackReceipt(frame.turn_id, samples) if self.sink.playback_ack and samples else None
        self.receipt = receipt
        if receipt:
            payload["playback_id"] = receipt.key
        try:
            await self.sink.send_event("audio_done", payload)
            delivered = bool(samples)
            if receipt:
                try:
                    async with asyncio.timeout(max(0.0, remaining) + _RECEIPT_GRACE):
                        delivered = await receipt.result
                except TimeoutError:
                    delivered = False
                    await self.sink.send_event("audio_done", {"turn_id": frame.turn_id, "interrupted": True})
            if self.closed or self.playback.generation != generation:
                return
            if frame.unit and frame.unit.incomplete:
                delivered = False
            if delivered:
                self.last_playback = "confirmed" if receipt else "sent"
                if frame.unit:
                    await self.lane.confirm(frame.unit)
            else:
                self.last_playback = "incomplete" if samples else "empty"
            if self.turn_id == frame.turn_id and self.lane.active is None and self.playback.empty:
                await self.set_state(SessionState.LISTENING)
        finally:
            self.receipt = None

    async def _writer_loop(self, playback_rate: int) -> None:
        resampler: PcmResampler | None = None
        loop = asyncio.get_running_loop()
        samples = 0
        play_until = 0.0
        current: Utterance | None = None
        sentence = ""
        try:
            while not self.closed:
                frame = await self.playback.read()
                generation = self.playback.generation
                if frame is not None and resampler is not None and (
                        frame.final or frame.sample_rate != resampler.source_rate):
                    if tail := resampler.flush():
                        await self.sink.send_audio(tail, playback_rate)
                        samples += len(tail) // 2
                    resampler = None
                    if generation != self.playback.generation:
                        continue
                if frame is None:
                    await self.sink.send_event("audio_done", {
                        "turn_id": self.turn_id, "interrupted": True,
                    })
                elif frame.final:
                    await self._finish_playback(frame, samples, play_until - loop.time(), generation)
                else:
                    current = frame.unit
                    if frame.sentence:
                        sentence = frame.sentence
                    if resampler is None:
                        resampler = PcmResampler(frame.sample_rate, playback_rate)
                    out = resampler.feed(frame.pcm)
                    step = playback_rate * MAX_FRAME_DURATION_MS // 1000 * 2
                    for start in range(0, len(out), step):
                        # 限制浏览器提前排播的时长，打断时最多等待一小拍即可撤回。
                        while self.sink.playback_ack and play_until - loop.time() > 1.0 \
                                and generation == self.playback.generation:
                            await asyncio.sleep(0.02)
                        if generation != self.playback.generation:
                            break
                        chunk = out[start:start + step]
                        await self.sink.send_audio(chunk, playback_rate)
                        if self.closed or generation != self.playback.generation:
                            break
                        if sentence and current:
                            note_spoken(self.spoken_recent, sentence, unit=current.uid)
                            sentence = ""
                        samples += len(chunk) // 2
                        play_until = max(play_until, loop.time()) + len(chunk) / (2 * playback_rate)
                    continue
                samples = 0
                play_until = 0.0
                current = None
                sentence = ""
                resampler = None
        except asyncio.CancelledError:
            if samples:
                self.last_playback = "disconnected"
            if current is not None and not current.spoken:
                current.incomplete = True
            raise
        except Exception as exc:
            log(f"播放写任务异常: {exc}", "WARNING", tag=_LOG_TAG)
            self.last_playback = "failed"
            self.lane.reset()
            self.playback.drop_pending()
            try:
                await self.set_state(SessionState.LISTENING)
                await self.sink.send_event("rt_error", {
                    "level": "error", "message": "音频下行通道异常，请挂断后重新通话",
                })
            except Exception as error:
                log(f"无法发送下行错误提示: {error}", "DEBUG", tag=_LOG_TAG)

    async def interrupt(self, *, preserve_input: bool = False) -> None:
        """barge-in：车道重置（取消一切播报生产与排队）、清空播放、回到收听。"""
        self.lane.reset()
        self.tts_pipeline = None
        self.cancel_playback()
        if not preserve_input:
            self.detector.reset()
            self.preprocessor.reset()
            self.pre_roll.clear()
            self.barge_pending = False
        await self.set_state(SessionState.LISTENING)

    async def close(self) -> None:
        """会话收尾：车道有界结算 + 取消全部任务（幂等）。"""
        self.closed = True
        if self.native is not None:
            await self.native.close()
        if self.desktop_tasks:
            # 先给已发出的定向停止请求一次有界交付机会。
            await asyncio.wait(self.desktop_tasks.copy(), timeout=0.5)
        await self.lane.settle(timeout=2.0)
        tasks = [t for t in (self.writer_task, *self.finalizers, *self.asr_tasks, *self.desktop_tasks)
                 if t is not None and not t.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=2.0)
        self.asr_session = None
        self.pre_roll.clear()
