"""单场直播的按需观察与听取。连接持有房间，房间持有采样任务。

模型看到：直播状态给出统一视觉源名称，听取工具返回所选短片段的文本与时长。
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
        self._last_frame = 0.0
        self._last_listen = 0.0
        self._errors: dict[str, str] = {}
        self.stream = open_vision_stream(f"room-{uid}", display_name=f"AcFun 直播 {uid}", read=self._frame)

    def snapshot(self) -> dict[str, Any]:
        """只提供来源、启停和最近采样诊断，不暴露地址、音频和转写。"""
        now = time.monotonic()
        revision = self.stream.revision
        return {
            "source": self.stream.key,
            "enabled": self.stream.enabled,
            "watching": self.stream.watching,
            "revision": revision,
            "frame_age": now - self._last_frame if self._last_frame and revision is not None else None,
            "listen_age": now - self._last_listen if self._last_listen else None,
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
        result = await self._run("frame", self._capture)
        self._last_frame = time.monotonic()
        return result

    async def listen(self, seconds: int) -> dict[str, Any]:
        """仅按请求采样，音频走统一 ASR，既不入库也不驱动通话会话。"""
        if not 1 <= seconds <= MAX_SECONDS:
            raise ValueError(f"听取时长须为 1 到 {MAX_SECONDS} 秒")

        async def transcribe() -> dict[str, Any]:
            pcm = await self._capture(seconds)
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
                "uid": self.uid, "seconds": round(len(pcm) / (2 * SAMPLE_RATE), 2),
                "speech": bool(text), "transcript": text[:500], "truncated": len(text) > 500,
            }

        result = await self._run("listen", transcribe)
        self._last_listen = time.monotonic()
        return result
