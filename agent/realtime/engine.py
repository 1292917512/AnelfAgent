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
"""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional
from uuid import uuid4

from agent.messages import build_entity_scope, build_scope_id, parse_entity_scope
from agent.realtime.arbiter import (
    PRIORITY_REPLY,
    PRIORITY_SPEAK,
    Utterance,
)
from agent.realtime.playback import PlaybackFrame
from agent.realtime.session import CallMode, RealtimeSession, RealtimeSink, SessionState
from agent.voice.session import VoiceDelivery, VoiceLeaseBusy
from agent.voice.turn_detection import TurnEvent
from core.config import get_config_bool, get_config_float, get_config_int
from core.log import log

_LOG_TAG = "实时语音"

# ASR 喂帧队列的定稿哨兵（保序：commit 必在全部已入队帧之后处理）
_ASR_COMMIT = object()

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


# 回声比对的最小归一字符数：更短的感叹/应答（嗯/对/好）天然高重合，不过滤
_ECHO_MIN_CHARS = 3
# 已播文本的保留上限（秒；匹配窗口由配置 realtime_echo_filter_seconds 决定）
_SPOKEN_CAP_SECONDS = 180.0

# 前滚缓存时长（毫秒）：onset 确认需要的前导语音随确认回补，首音节不被吞
_PRE_ROLL_MS = 300


def _normalize_echo_text(text: str) -> str:
    """回声比对归一：去空白/标点/下划线并小写（转写标点差异不影响判定）。"""
    return re.sub(r"[\W_]+", "", text.lower())


def _echo_containment(probe: str, spoken: str) -> float:
    """转写被已播文本覆盖的比例（0..1，有序子序列匹配，容错少量转写错字）。"""
    import difflib
    blocks = difflib.SequenceMatcher(None, probe, spoken).get_matching_blocks()
    return sum(b.size for b in blocks) / max(1, len(probe))


def _is_noise_transcript(text: str) -> bool:
    """纯标点/空白转写判定（复用入库管线的噪音段语义：环境碎响误转）。"""
    from agent.audio.ingest import is_noise_text
    return is_noise_text(text)


async def _pcm_to_temp_wav(pcm: bytes, sample_rate: int, prefix: str) -> str:
    """PCM16 写临时 WAV（声纹提取/整段 ASR 的文件输入形态；调用方负责删除）。"""
    import os
    import tempfile
    import wave

    def _write() -> str:
        fd, path = tempfile.mkstemp(prefix=prefix, suffix=".wav")
        with os.fdopen(fd, "wb") as f:
            with wave.open(f, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(sample_rate)
                wf.writeframes(pcm)
        return path

    return await asyncio.to_thread(_write)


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
        if owner in self._sessions:
            raise VoiceLeaseBusy(f"已有进行中的实时语音会话（owner={owner}）")
        if not get_config_bool("realtime_enabled", True):
            raise RuntimeError("实时语音已停用（realtime_enabled）")
        from core.config import get_config

        identity = self._identity(delivery)
        old_owner = self._by_user.get(identity)
        if old_owner is not None and old_owner != owner:
            session = self._sessions.get(old_owner)
            if session is not None and not session.closed \
                    and session.sample_rate == sample_rate:
                await self._reattach(session, owner=owner, delivery=delivery, sink=sink)
                await self.set_call_mode(owner, call_mode)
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
        if mode == "native":
            try:
                await self._start_native(session)
            except Exception:
                # 连接失败不留半截会话（否则重试撞租约）
                self._sessions.pop(owner, None)
                self._by_user.pop(identity, None)
                await session.close()
                raise
        else:
            self._hook_event_bus()
        # 初始状态帧：连接建立即知会话状态（set_state 同态早退不覆盖此帧）
        await session.sink.send_event("rt_state", {
            "state": SessionState.LISTENING.value, "turn_id": session.turn_id,
        })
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
        self._sessions.pop(old_owner, None)
        self._sessions[owner] = session
        session.owner = owner
        session.delivery = delivery
        session.sink = sink
        self._by_user[self._identity(delivery)] = owner

        # scope 变化（切换会话重绑）：挂起回复与结算宽限随迁
        new_scope = self._scope_of(session)
        if new_scope != old_scope:
            if old_scope in self._pending:
                self._pending[new_scope] = self._pending.pop(old_scope)
            task = self._settle_tasks.pop(old_scope, None)
            if task is not None:
                self._settle_tasks[new_scope] = task

        # 播放写任务换到新连接：停旧起新，队列内容不动（掉线期间音频接续播）
        if session.writer_task is not None and not session.writer_task.done():
            session.writer_task.cancel()
        session.start_writer(get_config_int("realtime_playback_rate", 48000))

        grace = self._grace_tasks.pop(self._identity(delivery), None)
        if grace is not None and not grace.done():
            grace.cancel()
        # 强制状态帧同步新端（set_state 同态早退不发）
        await session.sink.send_event("rt_state", {
            "state": session.state.value, "turn_id": session.turn_id, "resumed": True,
        })
        log(f"实时语音会话重挂: {old_owner} → {owner} (turn={session.turn_id})",
            "INFO", tag=_LOG_TAG)

    async def handle_disconnect(self, owner: str) -> None:
        """连接断开：宽限窗口内保留会话等重挂，超窗按 voice_end 收线。

        显式挂断不走这里（voice_end → stop 立即收线）。
        """
        session = self._sessions.get(owner)
        if session is None:
            return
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
        self._pending.pop(scope, None)
        self._cancel_settle_fallback(scope)
        pump = getattr(session, "_native_pump_task", None)
        if pump is not None and not pump.done():
            pump.cancel()
        native = getattr(session, "_native_client", None)
        if native is not None:
            try:
                await native.close()
            except Exception:
                pass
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
        from agent.realtime.playback import PcmResampler
        from agent.tts import realtime_voice
        from core.config import get_config
        provider = str(get_config("realtime_native_provider", "openai") or "openai")
        client = create_native_client(
            provider,
            voice=realtime_voice(),
            instructions=self._native_instructions(),
        )
        await client.connect()
        session._native_client = client
        if client.input_rate != session.sample_rate:
            session._native_resampler = PcmResampler(
                session.sample_rate, client.input_rate)
        session._native_pump_task = asyncio.create_task(
            self._native_pump(session, client), name=f"rt.native.pump.{session.owner}")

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
            "正在进行实时语音对话：回复简短口语化，一次不超过三句话；"
            "不要用 markdown、列表、代码块或表情符号——你说的每句话都会被朗读出来。",
        ) if p]
        return "\n".join(parts)

    async def _native_pump(self, session: RealtimeSession, client: Any) -> None:
        """原生通道事件 → 播放队列 / 状态机 / 转写展示。"""
        from agent.realtime.playback import PlaybackFrame
        try:
            async for event in client.events():
                if session.closed:
                    return
                if event.kind == "audio":
                    if session.state is SessionState.LISTENING:
                        session.next_turn()
                    await session.set_state(SessionState.SPEAKING)
                    session.playback.push(PlaybackFrame(
                        pcm=event.pcm, sample_rate=event.sample_rate,
                        turn_id=session.turn_id))
                elif event.kind == "speech_started":
                    await client.interrupt()
                    await session.interrupt()
                elif event.kind == "transcript":
                    await session.sink.send_event(
                        "rt_final" if event.final else "rt_partial",
                        {"text": event.text, "role": event.role,
                         "turn_id": session.turn_id})
                elif event.kind == "turn_complete":
                    session.playback.finish(session.turn_id)
                elif event.kind == "error":
                    log(f"原生通道错误 [{session.owner}]: {event.message}",
                        "WARNING", tag=_LOG_TAG)
                    await session.sink.send_event("rt_error", {
                        "level": "error",
                        "message": f"语音通道中断: {event.message[:120]}",
                    })
                    await self.stop(session.owner)
                    return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log(f"原生事件泵异常: {exc}", "WARNING", tag=_LOG_TAG)

    # ------------------------------------------------------------------
    # 帧路由（麦克风 → 端点检测 → ASR）
    # ------------------------------------------------------------------

    async def accept_pcm(self, owner: str, pcm: bytes) -> None:
        """接收一帧麦克风 PCM16（无会话的帧静默丢弃）。"""
        session = self._sessions.get(owner)
        if session is None or session.closed:
            return
        native = getattr(session, "_native_client", None)
        if native is not None:
            resampler = getattr(session, "_native_resampler", None)
            if resampler is not None:
                pcm = resampler.feed(pcm)
                if not pcm:
                    return
            await native.send_audio(pcm)
            return
        if session.call_mode is CallMode.PTT:
            await self._route_ptt_frame(session, pcm)
            return
        await self._route_cascade_frame(session, pcm)

    async def _route_cascade_frame(self, session: RealtimeSession, pcm: bytes) -> None:
        """自由通话帧路由：预处理 → 端点检测 → 按事件开收轮次 → 喂 ASR。"""
        pcm = session.preprocessor.feed(pcm)
        if not pcm:
            return  # 预处理链内部缓冲未凑满一帧
        event = session.detector.accept_pcm(pcm)
        if event is TurnEvent.SPEECH_START:
            await self._on_speech_start(session)
        if session.detector.in_speech or session.asr_session is not None:
            await self._feed_asr(session, pcm)
        elif session.state is SessionState.LISTENING:
            # 未入段的收听态帧留前滚痕：onset 确认后随 _begin_user_turn 回补
            session.pre_roll.append(pcm)
            cap = session.sample_rate * 2 * _PRE_ROLL_MS // 1000
            total = sum(len(f) for f in session.pre_roll)
            while total > cap and session.pre_roll:
                total -= len(session.pre_roll.popleft())
        elif session.pre_roll:
            session.pre_roll.clear()  # 非收听态的留痕无消费方（防陈旧前滚串轮）
        if event is TurnEvent.SPEECH_END:
            self._spawn_finalize(session)

    async def _route_ptt_frame(self, session: RealtimeSession, pcm: bytes) -> None:
        """点按通话帧路由：仅按下期收音（预处理 → 喂 ASR；端点检测旁路，
        按住期间的停顿不截断）。"""
        if not session.ptt_active:
            return  # 未按下：帧直接丢弃（服务端门控，与客户端发送门控双保险）
        pcm = session.preprocessor.feed(pcm)
        if not pcm:
            return
        await self._feed_asr(session, pcm)

    async def set_call_mode(self, owner: str, mode: CallMode) -> None:
        """通话中切换模式：自由→点按收束在说的轮次；点按→自由按松开处理。"""
        session = self._sessions.get(owner)
        if session is None or session.closed or session.call_mode is mode:
            return
        session.pre_roll.clear()  # 前滚帧只服务当前模式的轮次起始（防陈旧留痕串轮）
        if mode is CallMode.PTT:
            session.call_mode = mode
            session.ptt_active = False
            if session.detector.in_speech:
                # 自由轮进行中：按当前帧收束，检测器复位防状态滞留
                session.detector.reset()
                self._spawn_finalize(session)
        else:
            was_active = session.ptt_active
            session.call_mode = mode
            session.ptt_active = False
            if was_active:
                self._spawn_finalize(session)

    async def ptt_press(self, owner: str) -> None:
        """点按按下：开始收音（播放/思考中按下=立即打断拿发言权，按钮即确认）。"""
        session = self._sessions.get(owner)
        if session is None or session.closed \
                or session.call_mode is not CallMode.PTT or session.ptt_active:
            return
        if session.state is not SessionState.LISTENING:
            await self._barge_in(session)
        session.ptt_active = True
        await self._begin_user_turn(session)

    async def ptt_release(self, owner: str) -> None:
        """点按松开：收束定稿。"""
        session = self._sessions.get(owner)
        if session is None or session.closed \
                or session.call_mode is not CallMode.PTT or not session.ptt_active:
            return
        session.ptt_active = False
        self._spawn_finalize(session)

    def _spawn_finalize(self, session: RealtimeSession) -> None:
        """语音收束离线化：同步摘下本轮 ASR 代际与音频，定稿/声纹/入轮后台执行。

        摘下是帧泵内的同步动作（零等待）：此后到达的新语音起始必开新一代
        ASR（见 _begin_user_turn），上一代的帧、COMMIT 哨兵与定稿结果永不
        跨代串流。后台任务串行链：等上一段收束处理落地（上限 10s）再处理
        本段，防止两段连续语音的定稿与用户轮乱序。
        """
        if session.barge_in_task is not None and not session.barge_in_task.done():
            # 打断确认窗口内就收束了——短促碎响（扬声器回声），丢弃不成轮
            session.barge_in_task.cancel()
            session.barge_in_task = None
            session.pcm_buffer.clear()
            return
        asr = session.asr_session
        session.asr_session = None
        asr_queue = session.asr_queue
        # 冲刷预处理链的滞留样本（整段兜底与声纹识别吃到完整音频）
        tail = session.preprocessor.flush()
        if tail:
            session.pcm_buffer.extend(tail)
        buffered = bytes(session.pcm_buffer)
        session.pcm_buffer.clear()
        if asr is None and not buffered:
            return  # 无语音内容的空收束（检测器抖动/点按误触），不排队不占轮
        turn_id = session.turn_id
        prev = session.finalize_task

        async def _run() -> None:
            if prev is not None and not prev.done():
                try:
                    await asyncio.wait({prev}, timeout=10.0)
                except Exception:
                    pass
            if session.closed:
                await self._close_asr(asr)
                return
            try:
                await self._on_speech_end(
                    session, asr=asr, asr_queue=asr_queue,
                    buffered=buffered, turn_id=turn_id)
            except Exception as exc:
                log(f"语音收束处理异常: {exc}", "WARNING", tag=_LOG_TAG)

        session.finalize_task = asyncio.create_task(
            _run(), name=f"rt.finalize.{session.owner}")

    @staticmethod
    async def _close_asr(asr: Any) -> None:
        """收口一代 ASR 会话：开/闭全程归引擎所有，不依赖提供方自闭合。"""
        if asr is None:
            return
        try:
            await asr.close()
        except Exception:
            pass

    async def _on_speech_start(self, session: RealtimeSession) -> None:
        """自由模式语音起始：非收听态走打断确认窗，收听态直接开轮。

        回声防护：她说话/思考中听到的语音不立即打断——先持续观察
        realtime_barge_in_onset_ms，仍是语音才打断（扬声器回声多为
        短促碎响，持续开口才是真打断）；确认前收束的按回声丢弃。
        """
        if session.state is not SessionState.LISTENING:
            if not get_config_bool("realtime_barge_in", True):
                return
            self._arm_barge_in_check(session)
            return
        await self._begin_user_turn(session)

    async def _begin_user_turn(self, session: RealtimeSession) -> None:
        """开启用户轮次（轮次令牌 +1 并开流式 ASR）：自由模式检测器起始、
        打断确认、点按按下三个轮次入口的统一出口。

        起始确认前的前滚帧随开轮回补（pcm_buffer 与新一代 ASR 同序：
        先回补帧后本帧），onset 确认吃掉的前导语音回到转写输入。
        """
        session.next_turn()
        pre_roll = b"".join(session.pre_roll)
        session.pre_roll.clear()
        if pre_roll:
            session.pcm_buffer.extend(pre_roll)
        if session.asr_session is None:
            session.asr_session = await self._open_asr(session)
        if pre_roll and session.asr_session is not None:
            session.asr_queue.put_nowait(pre_roll)

    def _arm_barge_in_check(self, session: RealtimeSession) -> None:
        """排定打断确认（在途确认不重复排；确认窗口内收束由 _on_speech_end 取消）。"""
        if session.barge_in_task is not None and not session.barge_in_task.done():
            return
        onset_ms = get_config_int("realtime_barge_in_onset_ms", 250)

        async def _confirm() -> None:
            try:
                await asyncio.sleep(onset_ms / 1000)
                if session.closed or not session.detector.in_speech:
                    return
                await self._barge_in(session)
                await self._begin_user_turn(session)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log(f"打断确认异常: {exc}", "DEBUG", tag=_LOG_TAG)

        session.barge_in_task = asyncio.create_task(
            _confirm(), name=f"rt.bargein.{session.owner}")

    async def _barge_in(self, session: RealtimeSession) -> None:
        """打断当前轮：车道重置、播放清空、旧思维轮增量不再送 TTS。"""
        scope = self._scope_of(session)
        self._cancel_settle_fallback(scope)
        pending = self._pending.pop(scope, None)
        if pending and pending.get("session") is session:
            pending["superseded"] = True
            self._pending[scope] = pending
            # 被打断的回复已播部分同样进回声事实源（残段也可能被录回）
            self._note_spoken(session, str(pending.get("streamed_text", "")))
        await session.interrupt()
        log(f"barge-in: owner={session.owner} → turn {session.turn_id}",
            "DEBUG", tag=_LOG_TAG)

    async def _open_asr(self, session: RealtimeSession) -> Any:
        """开启流式 ASR 会话；无流式提供者退化为整段缓冲（定稿时整段转写）。

        每代会话配一条新队列与一个新消费任务（队列/任务随代际轮换）：
        上一轮积压帧与 COMMIT 哨兵永远属于上一轮，新旧消费者互不竞争——
        跨轮抢哨兵会把新会话提前定稿、把上轮结果路由进下轮（幻影串轮）。
        """
        from agent.audio import get_audio_registry
        from agent.audio.streaming import KIND_ASR_STREAM
        provider = await get_audio_registry().resolve(KIND_ASR_STREAM)
        if provider is None:
            return None  # pcm_buffer 兜底路径
        try:
            asr = provider.open_session(session.sample_rate)
        except Exception as exc:
            # 会话开启失败（凭据/连接竞态）：降级整段缓冲转写，不炸帧泵
            log(f"流式 ASR 会话开启失败（降级整段兜底）: {exc}", "DEBUG", tag=_LOG_TAG)
            return None
        session.asr_queue = asyncio.Queue()
        consumer = asyncio.create_task(
            self._asr_consume(session, asr, session.asr_queue),
            name=f"rt.asr.{session.owner}")
        session.asr_consumers.add(consumer)
        consumer.add_done_callback(session.asr_consumers.discard)
        session.asr_consumer = consumer
        return asr

    async def _feed_asr(self, session: RealtimeSession, pcm: bytes) -> None:
        """语音帧送 ASR：入队零阻塞（网络转写在消费任务执行），原始音频留存兜底。"""
        session.pcm_buffer.extend(pcm)
        if session.asr_session is not None:
            session.asr_queue.put_nowait(pcm)

    async def _asr_consume(
        self,
        session: RealtimeSession,
        asr: Any,
        queue: "asyncio.Queue",
    ) -> None:
        """ASR 消费任务：按序喂帧（partial 转发展示），commit 哨兵触发定稿并回传。

        帧泵只入队（_feed_asr），本任务独占本代 ASR 会话的网络调用——滚动窗
        转写 1.4s/帧的耗时不再阻塞麦克风帧路由。会话与队列在启动时绑定
        （代际引用），绝不读 session 的当前代字段（跨轮抢哨兵的根因）。
        """
        while True:
            item = await queue.get()
            if isinstance(item, tuple) and item[0] is _ASR_COMMIT:
                fut = item[1]
                try:
                    events = await asr.commit()
                except Exception as exc:
                    if not fut.done():
                        fut.set_exception(exc)
                    return
                if not fut.done():
                    fut.set_result(events)
                return
            try:
                events = await asr.accept_pcm(item, session.sample_rate)
            except Exception as exc:
                log(f"流式 ASR 帧处理失败: {exc}", "DEBUG", tag=_LOG_TAG)
                continue
            for event in events:
                if event.kind == "partial" and event.text:
                    try:
                        await session.sink.send_event("rt_partial", {
                            "text": event.text, "turn_id": session.turn_id,
                        })
                    except Exception:
                        pass  # 下行断连不杀消费任务（哨兵仍须被处理）

    async def _on_speech_end(
        self,
        session: RealtimeSession,
        *,
        asr: Any,
        asr_queue: "asyncio.Queue",
        buffered: bytes,
        turn_id: int,
    ) -> None:
        """一段收束语音的定稿与入轮（后台收束任务中执行）。

        只消费 _spawn_finalize 同步摘下的代际产物（ASR 会话/喂帧队列/音频/
        轮次号）——执行期间到达的新语音帧属于新一代，与本轮零串扰。
        """
        speaker_task = asyncio.create_task(
            self._speaker_facts(buffered, session.sample_rate))
        try:
            audio_ms = len(buffered) * 1000 // max(1, session.sample_rate * 2)
            real_speech = audio_ms >= get_config_int("voice_min_utterance_ms", 300)
            if real_speech:
                # 转写中间态：定稿期间前端可区分「收听中」与「转写中」
                await session.sink.send_event("rt_finalizing", {"turn_id": turn_id})
            transcript = ""
            segments: List[Dict[str, Any]] = []
            if asr is not None:
                try:
                    # commit 经本代喂帧队列保序（定稿必在全部已喂帧之后）；
                    # 有界等待防 ASR 侧挂死
                    loop = asyncio.get_running_loop()
                    fut = loop.create_future()
                    asr_queue.put_nowait((_ASR_COMMIT, fut))
                    events = await asyncio.wait_for(fut, timeout=20.0)
                except Exception as exc:
                    log(f"流式 ASR 定稿失败（降级整段）: {exc}", "DEBUG", tag=_LOG_TAG)
                    events = []
                for event in events:
                    if event.kind == "final":
                        transcript = event.text
                        segments = event.segments
            if not transcript and buffered:
                transcript, segments = await self._whole_transcribe(
                    buffered, session.sample_rate)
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
                        "WARNING" if real_speech else "DEBUG", tag=_LOG_TAG)
                await session.sink.send_event("rt_final", {
                    "text": "", "turn_id": turn_id, "discarded": True,
                })
                if real_speech and not noise_only:
                    await session.sink.send_event("rt_error", {
                        "level": "info",
                        "message": "这段没听清，请再说一遍",
                    })
                return
            if self._looks_like_echo(session, transcript):
                # 扬声器回声：转写被近期已播文本高度覆盖（自己的声音被录回，
                # 投递会激发出"AI 回应自己"的回声轮）
                log(f"语音轮疑似回声（丢弃）: turn={turn_id} "
                    f"text={transcript[:30]!r}", "DEBUG", tag=_LOG_TAG)
                await session.sink.send_event("rt_final", {
                    "text": "", "turn_id": turn_id, "discarded": True,
                })
                return
            if not real_speech:
                # 低于最短有效语音时长：误触发丢弃（voice_min_utterance_ms 的
                # 语义贯通到实时链路，点按误触与碎响短段不骚扰思维）
                log(f"语音轮低于最短时长（丢弃）: turn={turn_id} "
                    f"audio_ms={audio_ms} text={transcript[:20]!r}", "DEBUG", tag=_LOG_TAG)
                await session.sink.send_event("rt_final", {
                    "text": "", "turn_id": turn_id, "discarded": True,
                })
                return
            # 说话人只读识别（仅有效语音轮；标注谁在说话，应对由 AI 决定）
            facts = await speaker_task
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
            )
        finally:
            if not speaker_task.done():
                speaker_task.cancel()
            await self._close_asr(asr)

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
        from core.config import get_config_bool
        if not pcm:
            return None
        annotate = get_config_bool("realtime_speaker_annotate", True)
        wav_path = ""
        try:
            from agent.audio import get_audio_store
            from agent.audio.channels import normalize_channel
            from agent.audio.matcher import match_vector
            from agent.audio.service import get_audio_service

            wav_path = await _pcm_to_temp_wav(pcm, sample_rate, "rt_spk_")
            vector = await get_audio_service().speaker_embed(wav_path)
            if not vector:
                return None
            if not annotate:
                return {"vector": vector, "briefing": None}
            candidates = await match_vector(
                get_audio_store(), vector, channel=normalize_channel("realtime"))
        except Exception as exc:
            log(f"说话人识别失败（跳过标注）: {exc}", "DEBUG", tag=_LOG_TAG)
            return None
        finally:
            if wav_path:
                from asyncio import to_thread
                from os import unlink
                try:
                    await to_thread(unlink, wav_path)
                except OSError:
                    pass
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

    @staticmethod
    def _note_spoken(session: RealtimeSession, text: str) -> None:
        """登记已送 TTS 的文本（回声比对的事实源；按时间窗滚动保留）。"""
        spoken = _normalize_echo_text(text)
        if not spoken:
            return
        now = time.monotonic()
        recent = session.spoken_recent
        while recent and now - recent[0][0] > _SPOKEN_CAP_SECONDS:
            recent.popleft()
        recent.append((now, spoken))

    def _looks_like_echo(self, session: RealtimeSession, transcript: str) -> bool:
        """回声判定：转写被近期已播文本高度覆盖（自己的声音被麦克风录回）。"""
        if not get_config_bool("realtime_echo_filter_enabled", True):
            return False
        probe = _normalize_echo_text(transcript)
        if len(probe) < _ECHO_MIN_CHARS:
            return False
        window = get_config_float("realtime_echo_filter_seconds", 45.0)
        threshold = get_config_float("realtime_echo_filter_threshold", 0.8)
        now = time.monotonic()
        for ts, spoken in session.spoken_recent:
            if now - ts > window:
                continue
            if probe in spoken:
                return True
            if _echo_containment(probe, spoken) >= threshold:
                return True
        # 在播回复流（未结算）：增量文本同步参与比对——回声定稿往往
        # 早于本流结算点，只看已登记文本会漏掉正在播放的内容
        pending = self._pending.get(self._scope_of(session))
        if pending and pending.get("mind_turn") and not pending.get("superseded"):
            live = _normalize_echo_text(str(pending.get("streamed_text", "")))
            if live and (probe in live or _echo_containment(probe, live) >= threshold):
                return True
        return False

    async def _whole_transcribe(
        self, pcm: bytes, sample_rate: int,
    ) -> tuple[str, List[Dict[str, Any]]]:
        """整段 ASR 兜底（无流式提供者时）：PCM → 临时 WAV → 整段转写。"""
        import os

        try:
            wav_path = await _pcm_to_temp_wav(pcm, sample_rate, "rt_asr_")
        except Exception as exc:
            log(f"整段 ASR 临时文件失败: {exc}", "DEBUG", tag=_LOG_TAG)
            return "", []
        try:
            from agent.audio import get_audio_service
            segments = await get_audio_service().transcribe(wav_path)
            text = " ".join(s["text"].strip() for s in segments if s["text"].strip())
            return text, segments
        except Exception as exc:
            log(f"整段 ASR 失败: {exc}", "DEBUG", tag=_LOG_TAG)
            return "", []
        finally:
            try:
                os.unlink(wav_path)
            except OSError:
                pass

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
    ) -> None:
        """一段定稿语音 → 用户消息经统一入口进思维，等待增量回复喂 TTS。

        speaker 非空时消息附说话人标注（谁在说话的事实陈述，识别建档
        与应对方式均由 AI 与音频库自行决定，不做门控）。speaker_vector
        为本轮整段声纹（分段自带向量缺失时回填入库，供声纹建档）；
        recording_path 非空时本轮入库片段归属该录制单元（可回听订正）；
        turn_id 为定稿摘轮时的轮次号（0 = 读会话当前轮次）。
        """
        turn_id = turn_id or session.turn_id
        await session.set_state(SessionState.THINKING)
        scope = self._scope_of(session)
        self._cancel_settle_fallback(scope)
        pending: Dict[str, Any] = {
            "session": session, "turn_id": turn_id,
            "mind_turn": None, "settled_turn": None, "superseded": False,
            "streamed_text": "",
        }
        self._pending[scope] = pending
        delivery = session.delivery
        message_id = uuid4().hex[:16]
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
        try:
            from agent.runtime.agent_app import get_agent_app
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
                return
            self._pending.pop(scope)
            self._cancel_settle_fallback(scope)
            await session.sink.send_event("rt_error", {
                "level": "error",
                "message": "这轮语音没能送进思维（运行时未就绪），请再说一次",
            })
            await session.set_state(SessionState.LISTENING)
            return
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
                        status="done", segments=len(segments))
                    await store.set_recording_files(
                        recording_path,
                        [{"path": recording_path, "duration_s": duration_s}])
            except Exception:
                pass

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

    def _scope_of(self, session: RealtimeSession) -> str:
        """通话对应的用户会话，含 WebUI 子会话。"""
        delivery = session.delivery
        return build_entity_scope("user", delivery.adapter_key, delivery.user_id, delivery.session_id)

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
        if session.detector.in_speech:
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
        appending = session.lane.active is not None or session.playback.pending_finals > 0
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
        self._note_spoken(session, body)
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

    async def _on_delta(self, payload: Dict[str, Any]) -> None:
        scope = str(payload.get("scope", ""))
        pending = self._pending.get(scope)
        if not pending or pending.get("superseded"):
            return
        if payload.get("reset"):
            # 流式失败回退重试：已下发增量作废、全量文本随后重发，
            # 已播文本累积同步清空（与同文去重的比较基准保持一致）
            pending["streamed_text"] = ""
            return
        delta = str(payload.get("delta", ""))
        if not delta or payload.get("reasoning"):
            return
        session: RealtimeSession = pending["session"]
        if session.closed:
            return
        mind_turn = payload.get("turn_id")
        settled_turn = pending.get("settled_turn")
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
                session.playback.drop_pending()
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
        pending = self._pending.get(scope)
        if not pending or pending.get("superseded"):
            return
        session: RealtimeSession = pending["session"]
        if session.closed:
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
        self._note_spoken(session, str(pending.get("streamed_text", "")))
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

    async def _produce(self, session: RealtimeSession, u: Utterance, pipeline: Any) -> None:
        """播报单元生产循环：TTS 管线 → 播放队列（车道活动单元唯一写帧人）。

        逐块三重自检（会话关闭 / 轮次令牌 / 车道归属），任一失效即自灭；
        自然收束与零产出收尾都经车道（收尾权独占——不重复 audio_done）。
        """

        def _finish() -> None:
            """作为活动单元入队收束帧（被取代时车道拒绝，no-op）。"""
            session.lane.finish(
                u, push_final=lambda ut: session.playback.finish(ut.turn_id))

        try:
            async for rate, chunk in pipeline.stream():
                if session.closed or session.turn_id != u.turn_id \
                        or not session.lane.is_active(u):
                    pipeline.cancel()
                    return
                u.produced += 1
                session.playback.push(PlaybackFrame(
                    pcm=chunk, sample_rate=rate, turn_id=u.turn_id))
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
