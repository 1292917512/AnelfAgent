"""实时语音引擎 — 会话注册、帧路由、级联管线（cascade）驱动。

级联管线（cascade 模式，默认）：麦克风帧 → 端点检测 → 流式 ASR 定稿
→ 用户消息经 AgentApp 统一入口进入思维（人格/记忆/工具全量生效，
与文字消息同一条大脑路径）→ event_bus 的回复增量 → TTS 管线 →
播报车道 → 播放队列 → 下行音频帧。回复文本同时走既有频道事件流
（聊天记录/WS delta）——语音只是回复的第二种呈现，不产生第二条对话路径。

仲裁纪律：同一 scope 的思维轮天然串行（Mind 的 scope 队列）；语音侧
只跟踪"当前期待回复的一轮"（_pending + 起始 mind turn + 结算标记），
全部 TTS 播报经会话的播报车道串行化（回复优先于主动播报，见
agent/realtime/arbiter.py），barge-in 后旧轮增量不再送 TTS（文本照常
在聊天记录呈现）。

同文去重：回复正文经增量流送 TTS 的同时，其 send_message 出口又会
命中"通话中消息自动播报"——同一文本两条独立 TTS 路径各播一遍。
speak_to_scope 因此对命中当前回复流已播文本的播报按同文跳过
（_pending 累积回复流文本，判定见 _dedup_key）。

模型看到按原序提交的语音定稿，匹配本轮操作的停令就地处理，按键口令沿用标准工具回执。
Token 开销与有效转写和工具结果长度有关，停令与部分转写不进思维。
缓存只追加本轮消息与通话动态状态，稳定前缀不携带插话或播放事件。
"""

from __future__ import annotations

import asyncio
import re
import time
from collections import deque
from contextlib import aclosing
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Dict, List, Optional
from uuid import uuid4
from weakref import WeakValueDictionary

from agent.messages import build_entity_scope, build_scope_id, parse_entity_scope
from agent.realtime.arbiter import (
    PRIORITY_REPLY,
    PRIORITY_SPEAK,
    Utterance,
)
from agent.realtime.desktop import STOP_ONSET_MS, VoiceDesktopTurn, stop_before_correction, stop_command
from agent.realtime.echo import is_echo
from agent.realtime.recognition import StreamingTurn
from agent.realtime.session import CallMode, RealtimeSession, RealtimeSink, SessionState
from agent.realtime.shortcuts import Command, DesktopShortcut, foreground, parse_shortcut
from agent.voice.session import VoiceDelivery, VoiceLeaseBusy
from agent.voice.turn_detection import TurnEvent
from core.audio_frames import ALLOWED_SAMPLE_RATES, AudioFrameError
from core.config import get_config_bool, get_config_float, get_config_int
from core.desktop_window import WindowGeometry
from core.log import log

if TYPE_CHECKING:
    from agent.tts import TtsPipeline

_LOG_TAG = "实时语音"

# 转写服务长时间无响应时限制每个会话在途的整段录音数
_MAX_FINALIZERS = 4

# 回复完成事件归因失败时的宽限观察窗：期间有新增量则并入同一语音流，
# 无则强制结算（有界失败恢复——绝不因归因不上而让回复"说不停"）
_SETTLE_GRACE_SECONDS = 1.5


def _grace_seconds() -> float:
    """断连重挂宽限（秒；0 = 断开立即收线）。"""
    return max(0.0, get_config_float("realtime_reconnect_grace_seconds", 5.0))


def _dedup_key(text: str) -> str:
    """同文判定的归一化键：去空白与标点并小写——回复流逐句增量与
    send_message 全文之间的标点/分段差异不影响包含判定。"""
    return re.sub(r"[^\w]+", "", text).lower()


# 前滚缓存时长（毫秒）：onset 确认需要的前导语音随确认回补，首音节不被吞
_PRE_ROLL_MS = 300


def _is_noise_transcript(text: str) -> bool:
    """纯标点/空白转写判定（复用入库管线的噪音段语义：环境碎响误转）。"""
    from agent.audio.ingest import is_noise_text
    return is_noise_text(text)


class RealtimeEngine:
    """实时语音引擎（进程内单例，经 get_realtime_engine 获取）。"""

    def __init__(self) -> None:
        self._sessions: Dict[str, RealtimeSession] = {}
        self._pending: Dict[str, Dict[str, Any]] = {}
        """scope → 等待回复的会话与思维轮标记（TTS 增量的准入与结算归因；
        streamed_text 累积当前回复流已播文本，供主动播报同文去重）。"""
        self._settle_tasks: Dict[str, asyncio.Task] = {}
        """scope → 回复结算宽限任务（归因失败的延迟结算；新增量/新轮取消）。"""
        self._by_user: Dict[str, str] = {}
        """用户身份（adapter:user_id）→ 当前 owner——重挂的会话寻址索引。"""
        self._grace_tasks: Dict[str, asyncio.Task] = {}
        """用户身份 → 断连宽限收线任务（重挂即取消）。"""
        self._bus_hooked = False
        self._starts: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._retired_voice: deque[tuple[str, str]] = deque(maxlen=256)

    # ------------------------------------------------------------------
    # 会话生命周期
    # ------------------------------------------------------------------

    @staticmethod
    def _identity(delivery: VoiceDelivery) -> str:
        return build_scope_id(delivery.adapter_key, delivery.user_id)

    async def start(
        self,
        owner: str,
        delivery: VoiceDelivery,
        sink: RealtimeSink,
        sample_rate: int = 16000,
        call_mode: CallMode = CallMode.FREE,
    ) -> RealtimeSession:
        """开启实时语音会话（同 owner 已有会话则显式拒绝）。

        同一用户已有会话时走重挂：断线重连/换端接续同一通话（轮次、播放
        队列、挂起回复原样保留，播放写任务换到新连接），不再整段重建；
        通话模式以本次呼叫的选择为准（前端是用户意图载体）。
        """
        identity = self._identity(delivery)
        async with self._starts.setdefault(identity, asyncio.Lock()):
            return await self._start(owner, delivery, sink, sample_rate, call_mode, identity)

    async def _start(
        self, owner: str, delivery: VoiceDelivery, sink: RealtimeSink,
        sample_rate: int, call_mode: CallMode, identity: str,
    ) -> RealtimeSession:
        if sample_rate not in ALLOWED_SAMPLE_RATES:
            raise AudioFrameError("不支持的通话采样率")
        if owner in self._sessions:
            raise VoiceLeaseBusy(f"已有进行中的实时语音会话（owner={owner}）")
        if not get_config_bool("realtime_enabled", True):
            raise RuntimeError("实时语音已停用（realtime_enabled）")
        from core.config import get_config

        old_owner = self._by_user.get(identity)
        if old_owner is not None and old_owner != owner:
            session = self._sessions.get(old_owner)
            if session is not None and not session.closed \
                    and session.sample_rate == sample_rate:
                try:
                    await self._reattach(session, owner=owner, delivery=delivery, sink=sink)
                    await self.set_call_mode(owner, call_mode)
                except (Exception, asyncio.CancelledError):
                    if self._sessions.get(session.owner) is session:
                        await self.stop(session.owner)
                    raise
                return session
            # 会话已亡/采样率变了（检测器与预处理链按率构建）：旧账清掉走全新会话
            if session is not None:
                await self.stop(old_owner)
            self._by_user.pop(identity, None)

        mode = str(get_config("realtime_mode", "cascade") or "cascade").lower()
        if mode != "native":
            await self._check_cascade_ready(sink)
        session = RealtimeSession(
            owner=owner, delivery=delivery, sample_rate=sample_rate, sink=sink,
            call_mode=call_mode)
        session.start_writer(get_config_int("realtime_playback_rate", 48000))
        self._sessions[owner] = session
        self._by_user[identity] = owner
        try:
            if mode == "native":
                await self._start_native(session)
            else:
                self._hook_event_bus()
            await session.sink.send_event("rt_state", {
                "state": SessionState.LISTENING.value, "turn_id": session.turn_id,
            })
        except (Exception, asyncio.CancelledError):
            await self.stop(owner)
            raise
        log(f"实时语音会话开始: owner={owner} rate={sample_rate} mode={mode}",
            "DEBUG", tag=_LOG_TAG)
        return session

    async def _reattach(
        self,
        session: RealtimeSession,
        *,
        owner: str,
        delivery: VoiceDelivery,
        sink: RealtimeSink,
    ) -> None:
        """把存活会话重挂到新连接（断线重连/换端/切换会话）。

        保留：轮次令牌、端点检测与预处理状态、播放队列（掉线期间生产
        的音频接续播放）、车道与挂起回复（scope 随 delivery 迁移）。
        换新：sink 与播放写任务（跟着新连接走）。旧连接此后的一切
        voice 帧/voice_end 因 owner 不符均为 no-op。
        """

        old_owner = session.owner
        old_scope = self._scope_of(session)
        self._retire_desktop(session, "通话已切换连接")
        old_sink = session.sink if session.connected else None
        grace = self._grace_tasks.pop(self._identity(delivery), None)
        if grace is not None and not grace.done():
            grace.cancel()
        await session.pause_writer()
        if self._sessions.get(old_owner) is not session or session.closed:
            raise RuntimeError("原通话已经结束，请重新呼叫")
        self._sessions.pop(old_owner, None)
        self._sessions[owner] = session
        session.owner = owner
        session.delivery = delivery
        session.sink = sink
        self._by_user[self._identity(delivery)] = owner
        if old_sink is not None and old_sink is not sink:
            try:
                await old_sink.send_event("rt_error", {
                    "level": "info", "message": "通话已由另一端接续", "closed": True,
                })
            except Exception as exc:
                log(f"原通话端已离线: {type(exc).__name__}", "DEBUG", tag=_LOG_TAG)

        if session.ptt_active:
            session.ptt_active = False
            if session.native is not None:
                await session.native.discard_input()
            if session.asr_session is not None:
                session.asr_session.task.cancel()
                session.asr_session = None
            session.preprocessor.reset()

        # scope 变化（切换会话重绑）：挂起回复与结算宽限随迁
        new_scope = self._scope_of(session)
        if new_scope != old_scope:
            if old_scope in self._pending:
                self._pending[new_scope] = self._pending.pop(old_scope)
            task = self._settle_tasks.pop(old_scope, None)
            if task is not None:
                self._settle_tasks[new_scope] = task

        # 强制状态帧同步新端（set_state 同态早退不发）
        await session.sink.send_event("rt_state", {
            "state": session.state.value, "turn_id": session.turn_id, "resumed": True,
        })
        session.start_writer(get_config_int("realtime_playback_rate", 48000))
        log(f"实时语音会话重挂: {old_owner} → {owner} (turn={session.turn_id})",
            "INFO", tag=_LOG_TAG)

    async def handle_disconnect(self, owner: str) -> None:
        """连接断开：宽限窗口内保留会话等重挂，超窗按 voice_end 收线。

        显式挂断不走这里（voice_end → stop 立即收线）。
        """
        session = self._sessions.get(owner)
        if session is None:
            return
        self._retire_desktop(session, "语音连接已断开")
        grace_seconds = _grace_seconds()
        if grace_seconds <= 0:
            await self.stop(owner)
            return
        identity = self._identity(session.delivery)
        existing = self._grace_tasks.get(identity)
        if existing is not None and not existing.done():
            return

        async def _expire() -> None:
            await asyncio.sleep(grace_seconds)
            self._grace_tasks.pop(identity, None)
            current = self._by_user.get(identity)
            if current is not None and current in self._sessions:
                await self.stop(current)
                log(f"断连宽限超时，实时语音会话收线: identity={identity}",
                    "DEBUG", tag=_LOG_TAG)

        self._grace_tasks[identity] = asyncio.create_task(
            _expire(), name=f"rt.grace.{identity}")
        await session.pause_writer()

    async def stop(self, owner: str) -> None:
        """结束实时语音会话（幂等；显式挂断与宽限超时共用）。"""
        session = self._sessions.pop(owner, None)
        if session is None:
            return
        identity = self._identity(session.delivery)
        if self._by_user.get(identity) == owner:
            self._by_user.pop(identity, None)
        grace = self._grace_tasks.pop(identity, None)
        if grace is not None and not grace.done():
            grace.cancel()
        scope = self._scope_of(session)
        self._retire_desktop(session, "语音通话已结束")
        self._pending.pop(scope, None)
        self._cancel_settle_fallback(scope)
        await session.close()
        log(f"实时语音会话结束: owner={owner}", "DEBUG", tag=_LOG_TAG)

    async def shutdown_all_sessions(self) -> None:
        """Lifecycle 关停钩子：有界结束全部通话会话（进程退出不留半开语音通道）。"""
        for owner in list(self._sessions):
            try:
                await asyncio.wait_for(self.stop(owner), timeout=5.0)
            except Exception as exc:
                log(f"语音会话关停异常 [{owner}]: {exc}", "WARNING", tag=_LOG_TAG)

    def owns(self, owner: str) -> bool:
        return owner in self._sessions

    def playback_finished(self, owner: str, turn_id: int, key: str, samples: int) -> bool:
        """只接受当前连接正在等待的播放回执。"""
        session = self._sessions.get(owner)
        if session is None or session.closed or session.receipt is None:
            return False
        return session.receipt.receive(turn_id, key, samples)

    def active_session(self) -> Optional[RealtimeSession]:
        """当前活动的语音会话（至多一条优先返回；无则 None）。"""
        return next(iter(self._sessions.values()), None)

    def status(self) -> Dict[str, Any]:
        from agent.voice.turn_detection import detector_status

        return {
            "sessions": len(self._sessions),
            "owners": sorted(self._sessions),
            "states": {o: s.state.value for o, s in self._sessions.items()},
            "endpoint": detector_status(),
        }

    async def _check_cascade_ready(self, sink: RealtimeSink) -> None:
        """级联模式启动门禁：无 ASR 拒绝（语音输入无法理解）；无 TTS 降级警告。"""
        from agent.audio import get_audio_registry
        from agent.audio.providers import KIND_ASR
        from agent.audio.streaming import KIND_ASR_STREAM
        has_asr = (await get_audio_registry().resolve(KIND_ASR_STREAM) is not None
                   or await get_audio_registry().resolve(KIND_ASR) is not None)
        if not has_asr:
            raise RuntimeError(
                "无可用 ASR 提供者：实时语音需要转写服务"
                "（在音源同步组件配置 FunASR，或切 realtime_mode=native）")
        from agent.tts import get_tts_registry
        if await get_tts_registry().resolve() is None:
            await sink.send_event("rt_error", {
                "level": "warn",
                "message": "未配置 TTS 提供者：回复将只有文字没有声音"
                           "（在 MiniMax 实体或模型配置中补齐 TTS 凭据，或安装 edge-tts）",
            })

    # ------------------------------------------------------------------
    # 原生模式（提供方直连音频通道）
    # ------------------------------------------------------------------

    async def _start_native(self, session: RealtimeSession) -> None:
        """建立提供方原生实时通道并启动事件泵。"""
        from agent.realtime.native import create_native_client
        from agent.realtime.native.call import NativeCall
        from agent.tts import realtime_voice
        from core.config import get_config
        provider = str(get_config("realtime_native_provider", "openai") or "openai")
        client = create_native_client(
            provider,
            voice=realtime_voice(),
            instructions=self._native_instructions(),
        )

        async def delegate(text: str, turn_id: int) -> bool:
            return bool(await self.user_turn(session, text, turn_id=turn_id, shortcuts=True, native=True))

        session.native = NativeCall(session, client, self.stop, delegate=delegate)
        self._hook_event_bus()
        await session.native.start()

    def _native_instructions(self) -> str:
        """原生模式的系统指令：配置优先，缺省从人格档案组装（语音对话风格约束）。"""
        from core.config import get_config
        configured = str(get_config("realtime_native_instructions", "") or "").strip()
        if configured:
            return configured
        try:
            from agent.runtime.factory import load_persona
            char = load_persona()
            name = str(getattr(char, "name", "") or "").strip()
            persona = str(getattr(char, "system_prompt", "") or "").strip()[:600]
        except Exception:
            name, persona = "", ""
        parts = [p for p in (
            f"你是{name}。" if name else "",
            persona,
            "此刻在语音通话中，回复会被朗读。请按对话需要掌握节奏和长短，用自然口语表达。",
        ) if p]
        return "\n".join(parts)

    # ------------------------------------------------------------------
    # 帧路由（麦克风 → 端点检测 → ASR）
    # ------------------------------------------------------------------

    async def accept_pcm(self, owner: str, pcm: bytes, *, sample_rate: int | None = None) -> None:
        """接收一帧协商采样率的 PCM16；连接切换后旧帧无效。"""
        session = self._sessions.get(owner)
        if session is None or session.closed or not pcm:
            return
        if sample_rate is not None and sample_rate != session.sample_rate:
            raise AudioFrameError("音频帧与会话采样率不一致")
        ptt = session.call_mode is CallMode.PTT
        if ptt and not session.ptt_active:
            return
        if session.native is not None:
            await session.native.feed(pcm)
            return
        pcm = session.preprocessor.feed(pcm)
        if not pcm:
            return
        if not ptt:
            await self._route_cascade_frame(session, pcm)
        else:
            await self._feed_asr(session, pcm)

    async def _route_cascade_frame(self, session: RealtimeSession, pcm: bytes) -> None:
        """有声样本确认插话；等待收尾静音或网络停顿都不能补足确认时长。"""
        detector = session.detector
        event = detector.accept_pcm(pcm)
        if event == TurnEvent.SPEECH_START:
            if session.state is SessionState.LISTENING:
                await self._begin_user_turn(session)
            else:
                session.barge_pending = get_config_bool("realtime_barge_in", True)
                if not session.barge_pending:
                    session.pre_roll.clear()
        if session.barge_pending:
            onset_ms = get_config_int("realtime_barge_in_onset_ms", 250)
            if session.desktop and session.desktop.live:
                onset_ms = min(onset_ms, STOP_ONSET_MS)
            if detector.voiced_ms >= onset_ms:
                session.barge_pending = False
                if session.state is not SessionState.LISTENING:
                    await self._barge_in(session, preserve_input=True)
                await self._begin_user_turn(session)

        if session.asr_session is not None:
            await self._feed_asr(session, pcm)
        elif event != TurnEvent.SPEECH_END and (not detector.in_speech or session.barge_pending):
            # 留住确认窗及此前一小段音频，按实际采样数截断，帧大小可以变化。
            before = max(_PRE_ROLL_MS, get_config_int("voice_onset_ms", 120) + 120)
            if session.barge_pending:
                before += get_config_int("realtime_barge_in_onset_ms", 250)
            cap = session.sample_rate * min(before, 3000) // 1000 * 2
            session.pre_roll.append(pcm, cap)
        if event == TurnEvent.SPEECH_END:
            session.barge_pending = False
            session.pre_roll.clear()
            self._spawn_finalize(session)

    async def set_call_mode(self, owner: str, mode: CallMode) -> None:
        """模式切换时只收束已经接纳的语音，丢弃未确认的回声与前滚。"""
        session = self._sessions.get(owner)
        if session is None or session.closed or session.call_mode is mode:
            return
        session.call_mode = mode
        session.ptt_active = session.barge_pending = False
        self.desktop_mode(owner, False)
        if session.asr_session:
            session.asr_session.shortcuts = False
        if session.native is not None:
            await session.native.switch()
            return
        session.pre_roll.clear()
        self._spawn_finalize(session)
        session.detector.reset()
        session.preprocessor.reset()

    def desktop_mode(self, owner: str, enabled: bool) -> bool:
        """按键口令限当前连接。录音途中开关不得追溯授权。"""
        session = self._sessions.get(owner)
        if not session or session.closed or (enabled and session.call_mode is not CallMode.PTT):
            return False
        if enabled and session.native and not session.native.desktop:
            return False
        session.desktop_enabled = enabled
        if not enabled:
            if session.native and session.native.desktop:
                session.native.desktop.revoke()
            session.last_scroll = None
            if session.asr_session:
                session.asr_session.shortcuts = False
            pending = self._pending.get(self._scope_of(session))
            if pending and (candidate := pending.get("shortcut")):
                candidate.closed = True
        return True

    def stop_desktop(self, owner: str, operation_id: str) -> bool:
        session = self._sessions.get(owner)
        if not session or session.closed or not operation_id:
            return False
        target = session.desktop
        if not target or not target.live or target.operation_id != operation_id or target.scope != self._scope_of(session):
            return False
        target.stop("用户从通话栏停止桌面操作")
        return True

    def input_gap(self, owner: str) -> None:
        """坏帧或上行丢帧后，残缺的句子不足以授权输入。"""
        session = self._sessions.get(owner)
        if not session or session.closed:
            return
        if session.asr_session:
            session.asr_session.incomplete = True
        else:
            session.input_gap = True
        if session.native and session.native.desktop:
            session.native.desktop.revoke()
        if session.desktop and session.desktop.live:
            session.desktop.stop("语音上行缺帧，停止桌面操作")

    async def ptt_press(self, owner: str) -> None:
        """点按开始收音，按键本身就是插话确认。"""
        session = self._sessions.get(owner)
        if session is None or session.closed \
                or session.call_mode is not CallMode.PTT or session.ptt_active:
            return
        target = session.desktop if session.desktop and session.desktop.live else None
        if target:
            target.stop("按键插话，停止原语音轮的桌面操作")
        if session.native is not None:
            await session.native.press()
        elif session.state is not SessionState.LISTENING:
            await self._barge_in(session)
        session.ptt_active = True
        if session.native is None:
            await self._begin_user_turn(session, pressed_target=target)

    async def ptt_release(self, owner: str) -> None:
        """点按松开，结算本次按下期间收到的音频。"""
        session = self._sessions.get(owner)
        if session is None or session.closed \
                or session.call_mode is not CallMode.PTT or not session.ptt_active:
            return
        session.ptt_active = False
        if session.native is not None:
            await session.native.release()
            return
        self._spawn_finalize(session)

    async def _begin_user_turn(self, session: RealtimeSession, *, continuation: bool = False,
                               pressed_target: VoiceDesktopTurn | None = None) -> None:
        """为一段音频分配轮次，绑定其转写事件的归属。"""
        if session.asr_session is not None:
            return
        if len(session.finalizers) >= _MAX_FINALIZERS:
            session.pre_roll.clear()
            if session.desktop and session.desktop.live:
                session.desktop.stop("转写积压，无法确认插话内容")
            await session.sink.send_event("rt_error", {
                "level": "warn", "message": "转写积压，这段未接收，请稍后再说一次",
            })
            return
        turn_id = session.next_turn()

        async def _partial(text: str) -> None:
            if session.closed or session.turn_id != turn_id or session.asr_session is None:
                return
            try:
                await session.sink.send_event("rt_partial", {"text": text, "turn_id": turn_id})
            except Exception as exc:
                log(f"部分转写下行失败: {type(exc).__name__}", "DEBUG", tag=_LOG_TAG)
            if asr.shortcuts and not asr.incomplete and session.desktop_enabled:
                candidate = parse_shortcut(text, session.last_scroll)
                if asr.candidate != candidate:
                    asr.candidate = candidate
                    asr.window = await foreground() if candidate else None

        target = pressed_target or (session.desktop if session.desktop and session.desktop.live else None)
        if target and session.call_mode is CallMode.FREE:
            target.hold(turn_id)
        asr = StreamingTurn(session.owner, turn_id, session.sample_rate, _partial, desktop=target,
                            continuation=continuation, push_to_talk=session.call_mode is CallMode.PTT)
        asr.incomplete |= session.input_gap
        asr.shortcuts = session.desktop_enabled and asr.push_to_talk
        session.input_gap = False
        session.asr_session = asr
        session.asr_tasks.add(asr.task)
        asr.task.add_done_callback(session.asr_tasks.discard)
        if session.pre_roll:
            asr.feed(bytes(session.pre_roll)[-asr.max_bytes:])
            session.pre_roll.clear()

    async def _feed_asr(self, session: RealtimeSession, pcm: bytes) -> None:
        """超过单段上限就切段，按住继续说或连续长句均保留后续样本。"""
        asr = session.asr_session
        if asr is None:
            return
        room = max(0, asr.max_bytes - len(asr.pcm))
        if len(pcm) <= room:
            asr.feed(pcm)
            return
        asr.feed(pcm[:room])
        self._spawn_finalize(session, continuing=True)
        await self._begin_user_turn(session, continuation=True)
        if session.asr_session is not None:
            session.asr_session.feed(pcm[room:])

    def _spawn_finalize(self, session: RealtimeSession, *, continuing: bool = False) -> None:
        """同步封口。提供者立即开始定稿，转写交付按原音顺序串行。"""
        asr, session.asr_session = session.asr_session, None
        if asr is None:
            return
        if not continuing:
            asr.feed(session.preprocessor.flush())
        else:
            asr.incomplete = True
        asr.seal()
        prev = session.finalize_task

        async def _run() -> None:
            try:
                if prev is not None and not prev.done():
                    await asyncio.wait({prev})
                if not session.closed:
                    await self._on_speech_end(session, asr)
            except Exception as exc:
                if asr.desktop:
                    asr.desktop.stop("插话处理未完成，停止桌面操作")
                log(f"语音收束处理异常: {exc}", "WARNING", tag=_LOG_TAG)
            finally:
                if asr.desktop:
                    asr.desktop.release(asr.turn_id)
                if not asr.task.done() and not asr.task.cancelling():
                    asr.task.cancel()

        task = asyncio.create_task(_run(), name=f"rt.finalize.{session.owner}.{asr.turn_id}")
        session.finalize_task = task
        session.finalizers.add(task)
        task.add_done_callback(session.finalizers.discard)

    async def _barge_in(self, session: RealtimeSession, *, preserve_input: bool = False) -> None:
        """打断当前轮：车道重置、播放清空、旧思维轮增量不再送 TTS。"""
        scope = self._scope_of(session)
        self._cancel_settle_fallback(scope)
        pending = self._pending.pop(scope, None)
        if pending and pending.get("session") is session:
            pending["superseded"] = True
            self._pending[scope] = pending
        await session.interrupt(preserve_input=preserve_input)
        log(f"barge-in: owner={session.owner} → turn {session.turn_id}",
            "DEBUG", tag=_LOG_TAG)

    async def _on_speech_end(self, session: RealtimeSession, asr: StreamingTurn) -> None:
        """仅有效音频进入转写和说话人识别；无效或空结果显式清理对应界面。"""
        turn_id = asr.turn_id
        if not asr.valid:
            await session.sink.send_event("rt_final", {
                "text": "", "turn_id": turn_id, "discarded": True,
            })
            return
        buffered = bytes(asr.pcm)
        audio_ms = len(buffered) * 1000 // (asr.rate * 2)
        await session.sink.send_event("rt_finalizing", {"turn_id": turn_id})
        speaker_task = asyncio.create_task(self._speaker_facts(buffered, asr.rate))
        try:
            try:
                events = await asyncio.wait_for(asyncio.shield(asr.task), timeout=20.0)
            except TimeoutError:
                asr.task.cancel()
                events = []
            transcript = " ".join(e.text.strip() for e in events)
            segments = [segment for e in events for segment in e.segments]
            if not transcript:
                try:
                    async with asyncio.timeout(20.0):
                        transcript, segments = await self._whole_transcribe(buffered, asr.rate)
                except TimeoutError:
                    log("整段转写超时", "WARNING", tag=_LOG_TAG)
            transcript = transcript.strip()
            noise_only = bool(transcript) and _is_noise_transcript(transcript)
            if not transcript or noise_only:
                # 未识别到有效语音：显式收帧（客户端清部分转写），状态保持收听；
                # 真实语音时长却定稿为空是异常——落日志并告知用户重说；
                # 纯标点段属环境碎响误转：静默收帧不提示
                if noise_only:
                    log(f"语音轮为纯标点段（丢弃）: turn={turn_id}",
                        "DEBUG", tag=_LOG_TAG)
                else:
                    log(f"语音轮定稿为空（丢弃）: turn={turn_id} audio_ms={audio_ms}",
                        "WARNING", tag=_LOG_TAG)
                await session.sink.send_event("rt_final", {
                    "text": "", "turn_id": turn_id, "discarded": True,
                })
                if not noise_only and session.turn_id == turn_id:
                    if asr.desktop:
                        asr.desktop.stop("插话未识别，停止桌面操作")
                    await session.sink.send_event("rt_error", {
                        "level": "info",
                        "message": "这段没听清，请再说一遍",
                    })
                return
            target = asr.desktop
            stop = bool(target and target.run_id and stop_command(transcript))
            if is_echo(session.spoken_recent, transcript, captured_at=asr.sealed_at,
                       push_to_talk=asr.push_to_talk, short_command=stop):
                # 扬声器回声：转写被近期已播文本高度覆盖（自己的声音被录回，
                # 投递会激发出"AI 回应自己"的回声轮）
                log(f"语音轮疑似回声（丢弃）: turn={turn_id} "
                    f"text={transcript[:30]!r}", "DEBUG", tag=_LOG_TAG)
                await session.sink.send_event("rt_final", {
                    "text": "", "turn_id": turn_id, "discarded": True,
                })
                return
            if stop and target is not None:
                # 停令归属在收音时固定。迟到定稿不能变成发给下一轮的全局取消消息。
                if session.desktop is target and target.scope == self._scope_of(session):
                    target.stop("用户语音要求停止桌面操作")
                await session.sink.send_event("rt_final", {
                    "text": transcript, "turn_id": turn_id, "handled": "desktop_stop",
                })
                return
            if target:
                if session.desktop is target and target.scope == self._scope_of(session) and stop_before_correction(transcript):
                    target.stop("用户已叫停并改口，重新核对目标")
                target.release(turn_id)
            # 声纹识别可降级，不能无限推迟已完成的转写。
            try:
                facts = await asyncio.wait_for(speaker_task, timeout=2.0)
            except TimeoutError:
                facts = None
            speaker = (facts or {}).get("briefing")
            # 流式 ASR 不带分段时合成单段（定稿文本即本段全部内容）——
            # 实时轮次不因提供方差异而中断音源库入库
            if not segments:
                segments = [{"start_ms": 0, "end_ms": audio_ms, "text": transcript}]
            await session.sink.send_event("rt_final", {
                "text": transcript, "turn_id": turn_id,
            })
            recording_path = await self._keep_recording(session, turn_id, buffered)
            await self.user_turn(
                session, transcript, segments, speaker,
                speaker_vector=(facts or {}).get("vector"),
                recording_path=recording_path,
                turn_id=turn_id,
                incomplete=asr.incomplete or asr.owner != session.owner or not session.connected, shortcuts=asr.shortcuts,
                prefetched=(asr.window if asr.shortcuts and asr.candidate == parse_shortcut(
                    transcript, session.last_scroll) else None),
            )
        finally:
            if not speaker_task.done():
                speaker_task.cancel()
            await asyncio.gather(speaker_task, return_exceptions=True)

    @staticmethod
    async def _broadcast_transcript(session: RealtimeSession, text: str, message_id: str) -> None:
        """用户语音转写定稿 → 频道聊天流（语音轮在消息流双向呈现）。"""
        if session.delivery.adapter_key != "webui" or not text.strip():
            return
        try:
            from core.event_bus import EVENT_CHAT_BROADCAST, event_bus

            await event_bus.emit(EVENT_CHAT_BROADCAST, {
                "event": "voice_transcript",
                "role": "user",
                "cid": message_id,
                "content": text,
                "chat_id": session.delivery.session_id,
            })
        except Exception as exc:
            log(f"语音转写广播失败: {exc}", "DEBUG", tag=_LOG_TAG)

    async def _speaker_facts(
        self, pcm: bytes, sample_rate: int,
    ) -> Optional[Dict[str, Any]]:
        """提取本段整段声纹向量；标注开启时附带命中简报。

        向量供轮末 ingest 回填分段（流式 ASR 不产出向量时声纹建档不断档）；
        简报（realtime_speaker_annotate 开启时）供思维消息标注谁在说话。
        仅做向量提取与匹配查询，建档/样本累积由 ingest 统一负责；
        无声纹提供者/库中无人/识别失败均降级为 None 字段（不阻塞语音轮）。
        """
        if not pcm:
            return None
        annotate = get_config_bool("realtime_speaker_annotate", True)
        try:
            from agent.audio import get_audio_store
            from agent.audio.channels import normalize_channel
            from agent.audio.matcher import match_vector
            from agent.audio.service import get_audio_service

            vector = await get_audio_service().speaker_embed_pcm(pcm, sample_rate)
            if not vector:
                return None
            if not annotate:
                return {"vector": vector, "briefing": None}
            candidates = await match_vector(
                get_audio_store(), vector, channel=normalize_channel("realtime"))
        except Exception as exc:
            log(f"说话人识别失败（跳过标注）: {exc}", "DEBUG", tag=_LOG_TAG)
            return None
        best = candidates[0] if candidates else None
        if not best or not best.get("matched"):
            return {"vector": vector, "briefing": {"name": "", "similarity": 0.0, "entity_scope": ""}}
        return {"vector": vector, "briefing": {
            "name": str(best.get("name") or best.get("speaker_key") or ""),
            "similarity": round(float(best.get("similarity", 0.0)), 2),
            "entity_scope": str(best.get("entity_scope") or ""),
        }}

    async def _keep_recording(
        self, session: RealtimeSession, turn_id: int, pcm: bytes,
    ) -> str:
        """轮次录音留存（配置关闭/失败返回空串，收束与入库不受阻）。"""
        from agent.realtime.recordings import save_turn_recording
        return await save_turn_recording(
            session.owner, turn_id, pcm, session.sample_rate)

    async def _whole_transcribe(
        self, pcm: bytes, sample_rate: int,
    ) -> tuple[str, List[Dict[str, Any]]]:
        """整段 ASR 兜底（无流式提供者时）：PCM → 临时 WAV → 整段转写。"""
        from agent.audio import get_audio_registry, get_audio_service
        from agent.audio.pcm import temporary_wav
        from agent.audio.providers import KIND_ASR

        if not get_audio_registry().list(KIND_ASR):
            return "", []
        try:
            async with temporary_wav(pcm, sample_rate) as wav_path:
                segments = await get_audio_service().transcribe(wav_path)
            text = " ".join(s["text"].strip() for s in segments if s["text"].strip())
            return text, segments
        except Exception as exc:
            log(f"整段 ASR 失败: {type(exc).__name__}", "DEBUG", tag=_LOG_TAG)
            return "", []

    # ------------------------------------------------------------------
    # 用户轮次（统一入口进思维 + TTS 回复）
    # ------------------------------------------------------------------

    async def user_turn(
        self,
        session: RealtimeSession,
        transcript: str,
        segments: Optional[List[Dict[str, Any]]] = None,
        speaker: Optional[Dict[str, Any]] = None,
        *,
        speaker_vector: Optional[List[float]] = None,
        recording_path: str = "",
        turn_id: int = 0,
        incomplete: bool = False,
        shortcuts: bool = False,
        prefetched: WindowGeometry | None = None,
        native: bool = False,
    ) -> str:
        """一段定稿语音 → 用户消息经统一入口进思维，等待增量回复喂 TTS。

        speaker 非空时消息附说话人标注（谁在说话的事实陈述，识别建档
        与应对方式均由 AI 与音频库自行决定，不做门控）。speaker_vector
        为本轮整段声纹（分段自带向量缺失时回填入库，供声纹建档）；
        recording_path 非空时本轮入库片段归属该录制单元（可回听订正）；
        turn_id 为定稿摘轮时的轮次号（0 = 读会话当前轮次）。
        """
        turn_id = turn_id or session.turn_id
        scope = self._scope_of(session)
        message_id = "rt-" + uuid4().hex[:16]
        session.voice_inputs.append(message_id)
        pending: Dict[str, Any] = {
            "session": session, "turn_id": turn_id, "message_id": message_id,
            "mind_turn": None, "settled_turn": None, "superseded": False,
            "streamed_text": "", "incomplete": incomplete, "native": native,
        }
        # 早一段的定稿仍按原序进思维，不能把正在说下一句的会话改回思考态。
        if turn_id >= session.turn_id:
            session.turn_id = turn_id
            self._cancel_settle_fallback(scope)
            self._pending[scope] = pending
            if not native:
                await session.set_state(SessionState.THINKING)
        delivery = session.delivery
        await self._broadcast_transcript(session, transcript, message_id)
        content = transcript
        if speaker:
            tag = (f"[语音 说话人:{speaker['name']} 置信:{speaker['similarity']}]"
                   if speaker.get("name")
                   else "[语音 说话人:未注册]")
            speaker_scope = str(speaker.get("entity_scope") or "")
            if speaker_scope:
                from core.tags import tag_label
                tag += tag_label("speaker_scope", speaker_scope)
            content = f"{tag} {transcript}"
        previous, session.last_scroll = session.last_scroll, None
        if (shortcuts and session.desktop_enabled and not incomplete and session.call_mode is CallMode.PTT
                and session.turn_id == turn_id and (command := parse_shortcut(transcript, previous))):
            window = prefetched or await foreground()
            if command.kind == "repeat" and previous and previous.window == window and time.monotonic() < previous.expires:
                command = Command("scroll", amount=previous.amount)
            if window and command.kind != "repeat" and session.desktop_enabled:
                pending["shortcut"] = DesktopShortcut(command, window, content[:300])
            else:
                pending["incomplete"] = True
                await session.sink.send_event("rt_error", {
                    "level": "info", "message": "无法确认当前窗口或上次滚动结果，请重新指明目标",
                })
        try:
            from agent.runtime.agent_app import get_agent_app
            if native and (not session.native or not session.native.desktop
                           or not session.native.desktop.current(turn_id)):
                return ""
            await get_agent_app().send_message(
                message_id=message_id,
                user_id=delivery.user_id,
                content=content,
                user_name=delivery.user_name,
                to_me=True,
                adapter_key=delivery.adapter_key,
                session_id=delivery.session_id,
            )
        except Exception as exc:
            log(f"语音用户消息投递失败: {exc}", "WARNING", tag=_LOG_TAG)
            scope = self._scope_of(session)
            if self._pending.get(scope) is not pending:
                return ""
            self._pending.pop(scope)
            self._cancel_settle_fallback(scope)
            await session.sink.send_event("rt_error", {
                "level": "error",
                "message": "这轮语音没能送进思维（运行时未就绪），请再说一次",
            })
            await session.set_state(SessionState.LISTENING)
            return ""
        log(f"语音用户轮: turn={turn_id} text={transcript[:40]!r}", "DEBUG", tag=_LOG_TAG)
        # 音频解析产物入核心库（fail-open，不影响对话）
        if segments:
            try:
                from agent.audio import get_audio_service, get_audio_store
                from agent.audio.schemas import IngestPayload, SegmentIn
                await get_audio_service().ingest_payload(IngestPayload(
                    source_file=recording_path or f"realtime:{session.owner}",
                    recording_path=recording_path,
                    device_source="realtime",
                    segments=[SegmentIn(
                        start_ms=int(s.get("start_ms", 0)),
                        end_ms=int(s.get("end_ms", 0)),
                        text=str(s.get("text", "")),
                        vector=s.get("vector") or speaker_vector,
                    ) for s in segments],
                ))
                if recording_path:
                    # 登记录制单元与文件清单（回听/订正的定位依据）
                    duration_s = round(
                        max(int(s.get("end_ms", 0)) for s in segments) / 1000, 2)
                    store = get_audio_store()
                    await store.mark_recording(
                        recording_path, kind="realtime", file_count=1,
                        status="done", segments=len(segments),
                        files=[{"path": recording_path, "duration_s": duration_s}])
            except Exception as exc:
                log(f"通话片段或回听清单入库失败: {type(exc).__name__}", "WARNING", tag=_LOG_TAG)
        return message_id

    # ------------------------------------------------------------------
    # 回复增量 → TTS（event_bus 监听，全局一次挂接）
    # ------------------------------------------------------------------

    def _hook_event_bus(self) -> None:
        if self._bus_hooked:
            return
        from core.event_bus import EVENT_AFTER_REPLY, event_bus
        from core.stream_events import EVENT_ASSISTANT_DELTA
        event_bus.on(EVENT_ASSISTANT_DELTA, self._on_delta, owner="realtime")
        event_bus.on(EVENT_AFTER_REPLY, self._on_after_reply, owner="realtime")
        self._bus_hooked = True

    @staticmethod
    def _scope_for_delivery(delivery: VoiceDelivery) -> str:
        return build_entity_scope("user", delivery.adapter_key, delivery.user_id, delivery.session_id)

    def _scope_of(self, session: RealtimeSession) -> str:
        """通话对应的用户会话，含 WebUI 子会话。"""
        return self._scope_for_delivery(session.delivery)

    def _retire_desktop(self, session: RealtimeSession, reason: str) -> None:
        scope = self._scope_of(session)
        session.desktop_enabled = False
        session.last_scroll = None
        if session.native and session.native.desktop:
            session.native.desktop.revoke()
        if session.asr_session:
            session.asr_session.incomplete = True
            session.asr_session.shortcuts = False
        if pending := self._pending.get(scope):
            pending["incomplete"] = True
            if candidate := pending.get("shortcut"):
                candidate.closed = True
        self._retired_voice.extend((scope, message_id) for message_id in session.voice_inputs)
        target = session.desktop
        if target:
            self._retired_voice.append((target.scope, target.message_id))
            target.stop(reason)
            session.desktop = None

    def desktop_for_action(self, scope: str, message_id: str, run_id: str) -> VoiceDesktopTurn | None:
        """只关联实际发起动作的语音消息。文字、反思及别的子会话不继承语音控制权。"""
        if not scope or not run_id or not re.fullmatch(r"rt-[0-9a-f]{16}", message_id):
            return None
        if (scope, message_id) in self._retired_voice:
            raise ValueError("原语音连接已结束，不能继续旧桌面操作")
        session = self.session_for_scope(scope)
        if session is None or session.closed or not session.connected:
            raise ValueError("原语音连接已结束，不能继续旧桌面操作")
        if self._scope_of(session) != scope:
            return None
        target = session.desktop
        pending = self._pending.get(scope)
        if (not pending or pending["session"] is not session or pending["message_id"] != message_id
                or pending.get("superseded") or pending["turn_id"] != session.turn_id):
            raise ValueError("原语音指令已被取代，不能继续旧桌面操作")
        if pending.get("incomplete"):
            raise ValueError("这段语音缺帧或被切分，未允许桌面输入。请完整重说")
        if pending.get("native") and (not session.native or not session.native.desktop
                                     or not session.native.desktop.current(pending["turn_id"])):
            raise ValueError("本轮原生语音委派已结束")
        shortcut = pending.get("shortcut")
        if shortcut and (not shortcut.dispatching or shortcut.closed or time.monotonic() >= shortcut.expires
                         or not shortcut.last_call or shortcut.last_call.name != "desktop_act"):
            raise ValueError("本条快捷口令不允许追加或重放桌面动作，请用户确认新指令")
        if target is None or target.message_id != message_id:
            target = session.desktop = VoiceDesktopTurn(session, scope, message_id, session.turn_id, shortcut=shortcut)
        return target

    def shortcut_for(self, scope: str, message_id: str) -> DesktopShortcut | None:
        """只返回原连接、原消息、当前完整定稿拥有的候选。"""
        pending = self._pending.get(scope)
        if (not pending or message_id != pending["message_id"] or pending.get("superseded")
                or pending.get("incomplete") or not pending.get("shortcut")):
            return None
        session: RealtimeSession = pending["session"]
        if (session.closed or not session.desktop_enabled or session.turn_id != pending["turn_id"]
                or self._scope_of(session) != scope or self._sessions.get(session.owner) is not session):
            return None
        return pending["shortcut"]

    def session_for_scope(self, scope: str) -> Optional[RealtimeSession]:
        """按思维 scope 找通话会话（频道消息自动语音路由的挂接点）。

        基座匹配：#session 会话后缀不参与比较——发送侧解析的目标 scope
        不带后缀时同样命中（多会话通话中主动消息不静默丢失）。
        """
        kind, adapter, user_id, _ = parse_entity_scope(scope)
        if kind != "user" or not user_id:
            return None
        owner = self._by_user.get(build_scope_id(adapter, user_id))
        return self._sessions.get(owner) if owner is not None else None

    async def speak_to_scope(self, scope: str, text: str, voice: str = "", *, cid: str = "") -> Dict[str, Any]:
        """把一段文本播给 scope 对应的通话会话（send_message 自动语音路由）。

        状态感知：用户说话中不插播（消息以文字送达，返回 spoken=False）；
        车道忙则依序排队（回复在播时不被打断，主动消息之间按序全播）。
        与当前回复流同文的播报跳过——回复正文已随增量流送 TTS，其
        send_message 出口再播全文即成重复播放。文字消息本身已由频道层
        送达，这里只负责"同时说出来"——实际播出完成时经车道回调广播
        voice_spoken（取消/失败/同文跳过不标记）。
        """
        session = self.session_for_scope(scope)
        if session is None or session.closed or not text.strip():
            return {"spoken": False, "reason": "no-session"}
        if session.receiving_voice:
            return {"spoken": False, "reason": "user-speaking"}

        from agent.tts import realtime_voice

        resolved = voice.strip() or realtime_voice()
        body = text.strip()
        pending = self._pending.get(self._scope_of(session))
        if pending and not pending.get("superseded"):
            active_turn = pending.get("mind_turn")
            if active_turn is not None and pending.get("settled_turn") != active_turn:
                body_key = _dedup_key(body)
                if len(body_key) >= 2 \
                        and body_key in _dedup_key(pending.get("streamed_text", "")):
                    log(f"主动播报与回复流同文，跳过重复播报 [{self._scope_of(session)}]",
                        "DEBUG", tag=_LOG_TAG)
                    return {"spoken": False, "reason": "reply-stream"}
        turn_id = session.turn_id
        appending = session.lane.active is not None or not session.playback.empty or session.receipt is not None
        if session.state is not SessionState.SPEAKING:
            await session.set_state(SessionState.SPEAKING)
        session.last_say_error = ""

        def _starter(u: Utterance) -> asyncio.Task:
            from agent.tts import TtsPipeline
            pipeline = TtsPipeline(voice=resolved, sample_rate=24000)
            pipeline.feed(body)
            pipeline.finish()
            return asyncio.create_task(
                self._produce(session, u, pipeline), name=f"rt.speak.{session.owner}")

        u = session.lane.submit(
            turn_id=turn_id, priority=PRIORITY_SPEAK, source="speak",
            starter=_starter, on_spoken=self._make_spoken_notifier(scope, body, cid),
        )
        log(f"主动播报开管 [{self._scope_of(session)}] #{u.uid} turn={turn_id}: "
            f"{body[:30]!r}", "DEBUG", tag=_LOG_TAG)
        return {"spoken": True, "appending": appending, "turn_id": turn_id}

    def _make_spoken_notifier(
        self, scope: str, text: str, cid: str,
    ) -> Callable[[Utterance], Awaitable[None]]:
        """播报排队时固定文字消息的会话，播放期间即使重挂也不改投其他窗口。"""
        async def _on_spoken(_u: Utterance) -> None:
            await self._broadcast_voice_spoken(scope, text, cid)
        return _on_spoken

    @staticmethod
    async def _broadcast_voice_spoken(scope: str, text: str, cid: str) -> None:
        """语音播出完成 → 频道聊天流（前端标记对应回复为已语音播出）。"""
        _, adapter, _, chat_id = parse_entity_scope(scope)
        if adapter != "webui" or not text.strip():
            return
        try:
            from core.event_bus import EVENT_CHAT_BROADCAST, event_bus

            await event_bus.emit(EVENT_CHAT_BROADCAST, {
                "event": "voice_spoken",
                "role": "assistant",
                "cid": cid,
                "chat_id": chat_id,
                "content": text[:80],
                "scope_id": scope,
            })
        except Exception as exc:
            log(f"语音播出回执广播失败: {exc}", "DEBUG", tag=_LOG_TAG)

    def _reply_for(self, scope: str, payload: Dict[str, Any]) -> Dict[str, Any] | None:
        """识别同一通话中已被取代的语音输入，文字与工具续写仍按当前会话处理。"""
        pending = self._pending.get(scope)
        if not pending or pending.get("superseded"):
            return None
        session: RealtimeSession = pending["session"]
        if session.closed or session.turn_id != pending["turn_id"]:
            return None
        origin = payload.get("message_id")
        if origin and origin != pending["message_id"] and origin in session.voice_inputs:
            return None
        return pending

    async def _on_delta(self, payload: Dict[str, Any]) -> None:
        scope = str(payload.get("scope", ""))
        pending = self._reply_for(scope, payload)
        if pending is None or pending.get("native"):
            return
        session: RealtimeSession = pending["session"]
        mind_turn = payload.get("turn_id")
        settled_turn = pending.get("settled_turn")
        if settled_turn and mind_turn == settled_turn:
            return
        if payload.get("reset"):
            if pending["mind_turn"] == mind_turn and session.tts_pipeline is not None:
                self._cancel_settle_fallback(scope)
                session.tts_pipeline.cancel()
                session.tts_pipeline = None
                session.cancel_playback()
                session.lane.discard_reply()
                pending.update(mind_turn=None, settled_turn=None, streamed_text="")
                if session.lane.active is None:
                    await session.set_state(SessionState.THINKING)
            return
        delta = str(payload.get("delta", ""))
        if not delta or payload.get("reasoning"):
            return
        self._cancel_settle_fallback(scope)
        if pending["mind_turn"] is None or (settled_turn and mind_turn != settled_turn):
            # 首增量，或上一回复结算后的新一轮增量（连续语音轮的回复依次到达）：
            # 开新管线新单元——车道会先终结任何在播的主动播报（回复优先）
            pending["settled_turn"] = None
            pending["mind_turn"] = mind_turn
            pending["streamed_text"] = ""
            from agent.tts import TtsPipeline, realtime_voice
            pipeline = TtsPipeline(
                voice=realtime_voice(),
                sample_rate=24000)
            session.tts_pipeline = pipeline

            def _starter(u: Utterance) -> asyncio.Task:
                return asyncio.create_task(
                    self._produce(session, u, pipeline), name=f"rt.tts.{session.owner}")

            active = session.lane.active
            u = session.lane.submit(
                turn_id=session.turn_id, priority=PRIORITY_REPLY, source="reply",
                starter=_starter,
            )
            log(f"回复语音流开管 [{scope}] #{u.uid} turn={session.turn_id} "
                f"mind_turn={mind_turn}（在播主动播报={'有' if active else '无'}）",
                "DEBUG", tag=_LOG_TAG)
            if active is not None and active.priority > PRIORITY_REPLY:
                # 抢占了在播主动播报：未播音频不再排空，回复即时开声
                session.cancel_playback()
            await session.set_state(SessionState.SPEAKING)
        elif pending["mind_turn"] != mind_turn:
            # 新一轮思维轮（如工具调用后的续写）：并入同一语音回复流
            pending["mind_turn"] = mind_turn
        pending["streamed_text"] += delta
        if session.tts_pipeline is not None:
            session.tts_pipeline.feed(delta)

    async def _on_after_reply(self, payload: Dict[str, Any]) -> None:
        """回复完成：按 mind turn 归因结算语音流（不弹幕式信任 scope 匹配）。

        归因得上（完成事件带 turn_id 且与采纳的增量一致，或本轮无增量）
        → 立即结算；归因不上（旧轮迟到完成/子会话代发）→ 宽限观察后
        兜底结算。pending 不弹出——连续语音轮的新增量可重开语音流。
        """
        scope = str(payload.get("scope", ""))
        owner = self.session_for_scope(scope)
        if owner and (target := owner.desktop) and target.scope == scope and not target.operation_id and (
                target.run_id == payload.get("turn_id") or target.message_id == payload.get("message_id")):
            target.settled = True
        pending = self._reply_for(scope, payload)
        if pending is None:
            return
        session: RealtimeSession = pending["session"]
        if pending.get("native"):
            if pending["message_id"] == payload.get("message_id"):
                await session.sink.send_event("rt_desktop_task", {
                    "turn_id": pending["turn_id"], "state": "failed" if payload.get("error") else "replied",
                })
            return
        if payload.get("error"):
            await session.sink.send_event("rt_error", {
                "level": "warn", "message": "这轮回复出错了，可以再说一次",
            })
        turn = str(payload.get("turn_id", "") or "")
        adopted = pending.get("mind_turn")
        if adopted and turn and turn != adopted:
            self._arm_settle_fallback(scope, session, pending)
            return
        await self._settle_reply(scope, session, pending)

    async def _settle_reply(
        self, scope: str, session: RealtimeSession, pending: Dict[str, Any],
    ) -> None:
        """结算回复语音流：管线收尾（生产循环自然收束）或空轮直接回收听。"""
        self._cancel_settle_fallback(scope)
        pending["settled_turn"] = pending.get("mind_turn")
        log(f"回复语音流结算 [{scope}] mind_turn={pending['settled_turn']} "
            f"pipeline={'有' if session.tts_pipeline is not None else '无'}",
            "DEBUG", tag=_LOG_TAG)
        if session.tts_pipeline is not None:
            session.tts_pipeline.finish()
        elif session.state is SessionState.THINKING:
            # 纯工具轮/空回复（无任何增量文本）：未开声即收尾
            await session.set_state(SessionState.LISTENING)

    def _arm_settle_fallback(
        self, scope: str, session: RealtimeSession, pending: Dict[str, Any],
    ) -> None:
        """宽限任务跟随通话重挂，且只能结算启动时对应的轮次。"""
        existing = self._settle_tasks.get(scope)
        if existing is not None and not existing.done():
            return

        async def _later() -> None:
            await asyncio.sleep(_SETTLE_GRACE_SECONDS)
            current = self._scope_of(session)
            if self._settle_tasks.get(current) is not asyncio.current_task():
                return
            self._settle_tasks.pop(current)
            if session.closed or self._pending.get(current) is not pending or pending.get("superseded"):
                return
            log(f"回复完成事件归因失败，宽限后结算 [{current}]", "DEBUG", tag=_LOG_TAG)
            await self._settle_reply(current, session, pending)

        self._settle_tasks[scope] = asyncio.create_task(
            _later(), name=f"rt.settle.{scope}")

    def _cancel_settle_fallback(self, scope: str) -> None:
        task = self._settle_tasks.pop(scope, None)
        if task is not None and not task.done():
            task.cancel()

    async def _produce(self, session: RealtimeSession, u: Utterance, pipeline: TtsPipeline) -> None:
        """播报单元生产循环：TTS 管线 → 播放队列（车道活动单元唯一写帧人）。

        逐块三重自检（会话关闭 / 轮次令牌 / 车道归属），任一失效即自灭；
        自然收束与零产出收尾都经车道（收尾权独占——不重复 audio_done）。
        """

        def _finish() -> None:
            """作为活动单元入队收束帧（被取代时车道拒绝，no-op）。"""
            session.lane.finish(
                u, push_final=lambda ut: session.playback.finish(ut.turn_id, ut))

        try:
            async with aclosing(pipeline.stream_with_text()) as stream:
                async for rate, chunk, sentence in stream:
                    if session.closed or session.turn_id != u.turn_id or not session.lane.is_active(u):
                        pipeline.cancel()
                        return
                    await session.playback.write(chunk, rate, u, sentence=sentence)
                    u.produced += 1
            if pipeline.incomplete:
                u.incomplete = True
                session.last_say_error = "语音合成未完整输出"
            if u.produced == 0:
                if not session.closed:
                    session.last_say_error = "全部 TTS 提供者不可用"
                    message = ("这段话没能说出口" if u.source == "speak"
                               else "本轮回复只有文字")
                    await session.sink.send_event("rt_error", {
                        "level": "warn",
                        "message": f"语音合成失败（全部 TTS 提供者不可用）：{message}",
                    })
                # 零产出收尾：仅当无其他收束帧待排空时补空收束（收回
                # LISTENING）；否则由既有收束帧兜底
                if not session.closed and session.lane.is_active(u) \
                        and session.playback.pending_finals == 0:
                    _finish()
                return
            _finish()
        except asyncio.CancelledError:
            pipeline.cancel()
            raise
        except Exception as exc:
            log(f"TTS 管线异常: {exc}", "WARNING", tag=_LOG_TAG)
            u.incomplete = True
            # 已产出部分照常收束（音频完整结束），零产出按空收束规则
            if not session.closed and session.lane.is_active(u) \
                    and (u.produced > 0 or session.playback.pending_finals == 0):
                _finish()
        finally:
            session.lane.settled(u)


# ------------------------------------------------------------------
# 单例
# ------------------------------------------------------------------

_engine: Optional[RealtimeEngine] = None


def get_realtime_engine() -> RealtimeEngine:
    """进程内单例。"""
    global _engine
    if _engine is None:
        _engine = RealtimeEngine()
    return _engine
