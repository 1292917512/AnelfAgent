"""单场直播的按需观察与听取。连接持有房间，房间持有采样任务。

模型看到：直播状态给出统一视觉源名称，听取工具返回短片段文本、场次和实际采集区间。
Token：每房间增加一个源名，实际观察沿用视觉预算，听取最多返回 500 字。
缓存：仅进入动态状态和工具结果，不修改稳定前缀，不触发独立对话。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any, TypeVar

from agent.channel import ProviderUnavailable, open_vision_stream, transcribe_pcm
from core.log import log

from .entry import broadcast_key
from .stream import MAX_SECONDS, SAMPLE_RATE, Playback, PlaybackExpired, SampleError, sample

_T = TypeVar("_T")


class LiveMedia:
    """同一场次保持稳定的源标识，离场时收回所有未完成的媒体请求。"""

    def __init__(self, uid: str, live_id: str, playback: Playback,
                 renew: Callable[[], Awaitable[Playback | None]]) -> None:
        self.uid = uid
        self.live_id = live_id
        self.playback = playback
        self._renew = renew
        self._refresh_lock = asyncio.Lock()
        self._jobs: dict[str, asyncio.Task[Any]] = {}
        self._closed = False
        self._listen_window: tuple[float, float] | None = None
        self._errors: dict[str, str] = {}
        self.session = broadcast_key(live_id)
        self.stream = open_vision_stream(f"room-{uid}", display_name=f"AcFun 直播 {uid}", read=self._frame,
                                         stream_session=self.session)

    def snapshot(self) -> dict[str, Any]:
        """只提供来源、启停和最近采样诊断，不暴露地址、音频和转写。"""
        now = time.time()
        revision = self.stream.revision
        frame = self.stream.capture_window
        listen = self._listen_window
        return {
            "source": self.stream.key,
            "enabled": self.stream.enabled,
            "watching": self.stream.watching,
            "revision": revision,
            "stream_session": self.session,
            "frame_window": frame,
            "listen_window": listen,
            "frame_age": max(0, now - frame[1]) if frame else None,
            "listen_age": max(0, now - listen[1]) if listen else None,
            "errors": self._errors.copy(),
        }

    async def close(self) -> None:
        """先撤销发布资格，再等待网络请求、解码和转写退出。"""
        self._closed = True
        self.stream.close()
        jobs = list(self._jobs.values())
        for task in jobs:
            task.cancel()
        if jobs:
            await asyncio.gather(*jobs, return_exceptions=True)

    async def _capture(self, seconds: int = 0) -> bytes:
        playback = self.playback
        try:
            return await sample(playback, seconds=seconds)
        except PlaybackExpired:
            async with self._refresh_lock:
                if playback is self.playback:
                    renewed = await self._renew()
                    self._require_open()
                    if renewed is None:
                        raise SampleError("直播已结束或播放地址无法续期") from None
                    self.playback = renewed
            return await sample(self.playback, seconds=seconds)

    async def _run(self, kind: str, work: Callable[[], Coroutine[Any, Any, _T]]) -> _T:
        self._require_open()
        if kind in self._jobs:
            raise SampleError("该房间正在采样，请稍后再试")
        task = asyncio.create_task(work(), name=f"acfun-{kind}-{self.uid}")
        self._jobs[kind] = task
        try:
            result = await task
            self._require_open()
            self._errors.pop(kind, None)
            return result
        except asyncio.CancelledError:
            caller = asyncio.current_task()
            if self._closed and caller is not None and not caller.cancelling():
                raise SampleError("已停止观察该直播间") from None
            raise
        except SampleError as exc:
            self._errors[kind] = str(exc)
            raise
        except Exception as exc:
            log(f"AcFun 直播 {self.uid} {kind} 失败: {type(exc).__name__}", "DEBUG", tag="通道")
            self._errors[kind] = "直播采样暂时不可用"
            raise SampleError(self._errors[kind]) from None
        finally:
            self._jobs.pop(kind, None)

    def _require_open(self) -> None:
        if self._closed:
            raise SampleError("已停止观察该直播间")

    async def _frame(self) -> bytes:
        return await self._run("frame", self._capture)

    async def listen(self, seconds: int) -> dict[str, Any]:
        """仅按请求采样，音频走统一 ASR，既不入库也不驱动通话会话。"""
        if not 1 <= seconds <= MAX_SECONDS:
            raise ValueError(f"听取时长须为 1 到 {MAX_SECONDS} 秒")

        async def transcribe() -> dict[str, Any]:
            start = time.time()
            pcm = await self._capture(seconds)
            end = max(start, time.time())
            self._require_open()
            try:
                async with asyncio.timeout(30):
                    text = await transcribe_pcm(pcm, SAMPLE_RATE)
            except ProviderUnavailable:
                raise SampleError("暂无可用的语音识别服务，请配置 ASR") from None
            except TimeoutError:
                raise SampleError("直播语音识别超时") from None
            except Exception:
                raise SampleError("直播语音识别失败，请检查 ASR 服务") from None
            return {
                "stream_session": self.session, "listen_window": (start, end),
                "uid": self.uid, "seconds": round(len(pcm) / (2 * SAMPLE_RATE), 2),
                "speech": bool(text), "transcript": text[:500], "truncated": len(text) > 500,
            }

        result = await self._run("listen", transcribe)
        self._listen_window = result["listen_window"]
        if frame := self.stream.capture_window:
            result["frame_window"] = frame
            start, end = self._listen_window
            frame_end = frame[1]
            if not start <= frame_end <= end:
                result["alignment"] = "最近画面采集时间在本次听取区间外，不能认定音画同步"
        return result
