"""音频流解码 — 压缩音频流（MP3 等）→ PCM16 流（ffmpeg 子进程管道）。

TTS 提供者多数产出 MP3 流；播放链只消费 PCM16。本模块用一条
ffmpeg 子进程管道做流式转码：压缩块从 stdin 推入，PCM16 块从 stdout
按块读出（不落地临时文件、不做整段缓冲，首块延迟即 ffmpeg 启动耗时）。
"""

from __future__ import annotations

import asyncio
from typing import AsyncGenerator, AsyncIterator

from agent.audio.ffmpeg import PreprocessError, ffmpeg_bin
from core.process import managed_process

_READ_CHUNK = 8192


async def decode_stream_to_pcm16(
    encoded: AsyncIterator[bytes],
    *,
    sample_rate: int = 24000,
) -> AsyncGenerator[bytes, None]:
    """压缩音频块流 → PCM16 块流（16k/24k/48k 单声道）。

    首块前的失败交由提供者降级，已播放的块保持有效。关闭流时回收解码进程。
    """
    async with managed_process(
        ffmpeg_bin(), "-v", "error",
        "-i", "pipe:0",
        "-f", "s16le", "-acodec", "pcm_s16le",
        "-ar", str(sample_rate), "-ac", "1",
        "pipe:1",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    ) as proc:
        assert proc.stdin is not None and proc.stdout is not None
        feeder = asyncio.create_task(_feed(encoded, proc.stdin), name="tts.decode.feed")
        try:
            while chunk := await proc.stdout.read(_READ_CHUNK):
                yield chunk
            returncode = await proc.wait()
            if feeder.done():
                feeder.result()
            if returncode:
                raise PreprocessError(f"ffmpeg 音频流解码失败 (rc={returncode})")
        finally:
            feeder.cancel()
            await asyncio.gather(feeder, return_exceptions=True)


async def _feed(encoded: AsyncIterator[bytes], stdin: asyncio.StreamWriter) -> None:
    """推送压缩音频，保留提供者的流异常。"""
    try:
        async for chunk in encoded:
            try:
                stdin.write(chunk)
                await stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                break
    finally:
        stdin.close()
