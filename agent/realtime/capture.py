"""处理用户主动提交的浏览器声音片段。只走音频库，不投递通话消息或学习声纹。

模型通过 audio_status 看到来源、时长和编号，通过 segment_context 读取转写。
Token 开销为最新未读提示中约 10 个来源 token，原音和转写按需读取。
缓存仅涉及音频库摘要和工具结果，不改变稳定前缀。
"""

from __future__ import annotations

import asyncio
import os
import tempfile
import time
from pathlib import Path
from typing import Any

from agent.audio import get_audio_service, get_audio_store
from agent.audio.channels import CAPTURE_SOURCES
from agent.audio.ingest import is_noise_text
from agent.audio.pcm import write_wav
from agent.audio.schemas import IngestPayload, SegmentIn
from core.async_helper import finish_owned
from core.audio_frames import AUDIO_FRAME_HEADER_SIZE, AudioFrameError, decode_audio_frame
from core.log import log

from .recordings import save_turn_recording

_RATE = 16000
_FRAME_MS = 60
_FRAME_BYTES = AUDIO_FRAME_HEADER_SIZE + _RATE * 2 * _FRAME_MS // 1000
MAX_CAPTURE_MS = 60_000
MAX_CAPTURE_BYTES = _FRAME_BYTES * (MAX_CAPTURE_MS // _FRAME_MS)


class CaptureError(ValueError):
    """输入不符合浏览器录音协议。"""


def _decode(payload: bytes) -> bytes:
    """复用通话帧头，除尾帧外均为 60ms 的单声道 PCM16。"""
    if not 3 * _FRAME_BYTES <= len(payload) <= MAX_CAPTURE_BYTES:
        raise CaptureError("采集长度须在 180 毫秒至 60 秒内")
    pcm = bytearray()
    for offset in range(0, len(payload), _FRAME_BYTES):
        try:
            frame = decode_audio_frame(payload[offset:offset + _FRAME_BYTES])
        except AudioFrameError as exc:
            raise CaptureError("录音帧格式无效") from exc
        if frame.sample_rate != _RATE:
            raise CaptureError("采集音频须为 16 kHz")
        pcm.extend(frame.pcm)
    return bytes(pcm)


async def analyze_capture(payload: bytes, source: str, started_ms: int, keep: bool) -> dict[str, Any]:
    """转写一段授权采集，丢弃提供者携带的身份向量。静音不调用 ASR。"""
    device = f"browser_{source}"
    if device not in CAPTURE_SOURCES:
        raise CaptureError("未知的录音来源")
    pcm = _decode(payload)
    duration_ms = len(pcm) * 1000 // (2 * _RATE)
    latest_start = time.time_ns() // 1_000_000 - duration_ms
    start = min(started_ms, latest_start) if started_ms > 0 else latest_start
    empty: dict[str, Any] = {"segments": 0, "ids": [], "retained": False, "duration_ms": duration_ms}
    if pcm.count(0) == len(pcm):
        return empty

    service = get_audio_service()
    with tempfile.TemporaryDirectory(prefix="anelf_capture_") as tmp:
        wav = os.path.join(tmp, "capture.wav")
        await finish_owned(asyncio.create_task(asyncio.to_thread(write_wav, wav, pcm, _RATE)))
        async with asyncio.timeout(90):
            raw = await service.transcribe(wav, source_time=str(start))

    segments = []
    for item in raw:
        text = str(item.get("text") or "").strip()
        if is_noise_text(text):
            continue
        first = max(0, int(item.get("start_ms") or 0))
        end = min(int(item.get("end_ms") or duration_ms), duration_ms)
        if first < end:
            segments.append(SegmentIn(start_ms=first, end_ms=end, abs_start_ms=start + first, text=text))
    if not segments:
        return empty

    async def persist() -> dict[str, Any]:
        path = await save_turn_recording(device, None, pcm, _RATE) if keep else ""
        try:
            result = await service.ingest_payload(IngestPayload(
                recording_path=path, source_file=path, device_source=device, segments=segments,
            ))
            if path:
                await get_audio_store().mark_recording(
                    path, kind="capture", started_ns=start * 1_000_000, file_count=1,
                    segments=result.ingested, files=[{"path": path, "duration_s": duration_ms / 1000}],
                )
        except BaseException:
            if path:
                try:
                    Path(path).unlink(missing_ok=True)
                except OSError as exc:
                    log(f"录音文件回收失败: {type(exc).__name__}", "WARNING")
                try:
                    await get_audio_store().delete_recording(path)
                except Exception as exc:
                    log(f"录音登记回收失败: {type(exc).__name__}", "WARNING")
            raise
        return {"segments": result.ingested, "ids": [r.segment_id for r in result.results],
                "retained": bool(path), "duration_ms": duration_ms}

    # 一旦开始写入，即使页面离开，也要完成本批或清理其文件和登记。
    return await finish_owned(asyncio.create_task(persist()))
