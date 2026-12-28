"""按需运行公开直播只读验收，使用访客会话，不读账号、不发送弹幕或调用模型。"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
from pathlib import Path

import httpx
import pytest
from acfunsdk import Acer
from PIL import Image

from agent.channel import ffmpeg_bin, vision_look
from channels.acfun.client import AcfunClient
from channels.acfun.live.connection import LiveRoomConnection, RoomState
from channels.acfun.live.entry import EnterParams, fetch_enter_params, ws_credentials
from channels.acfun.live.signals import LiveEvent
from channels.acfun.live.stream import SAMPLE_RATE, _decode
from core.path import ConfigPaths


@pytest.mark.integration
async def test_public_live_room(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """ACFUN_LIVE_TEST_UID 指向当前开播的公开房间。仅检查进房和主动看一帧。"""
    uid = os.environ.get("ACFUN_LIVE_TEST_UID", "").strip()
    if not uid:
        pytest.skip("需指定 ACFUN_LIVE_TEST_UID")
    assert uid.isascii() and uid.isdigit() and len(uid) <= 20
    monkeypatch.setattr(ConfigPaths, "UPLOAD_DIR", str(tmp_path))
    caplog.set_level(logging.WARNING, logger="httpx")
    client = AcfunClient()
    guest = await client.run(Acer)
    ready = asyncio.Event()

    async def params(room: str) -> EnterParams:
        return await client.run(fetch_enter_params, guest, room)

    async def state(room: str, status: RoomState, detail: str) -> None:
        if status in (RoomState.CONNECTED, RoomState.CLOSED):
            ready.set()

    async def discard(room: str, event: LiveEvent) -> None:
        return None

    connection = LiveRoomConnection(uid, enter_params_fn=params, credentials_fn=lambda: ws_credentials(guest),
                                    on_event=discard, on_state=state)
    try:
        assert not guest.is_logined
        connection.start()
        await asyncio.wait_for(ready.wait(), 45)
        assert connection.state == RoomState.CONNECTED, "该房间未开播"
        assert connection.media is not None, "该场次没有受支持的直播流"
        source = connection.media.stream
        assert source.enabled and not source.watching and source.revision is None
        result = json.loads(await vision_look(source.key))
        assert result.get("_multimodal"), result.get("error")
        assert result["stream_session"] == connection.broadcast
        assert result["read_started_at"] <= result["captured_at"]
        with Image.open(result["images"][0]) as frame:
            frame.verify()
            print(f"{source.key} · {frame.width}×{frame.height} · {connection.state.value}")
    finally:
        await connection.stop()
        guest.client.close()
    assert not source.enabled and connection.media is None


@pytest.mark.integration
@pytest.mark.parametrize("rate", [44100, 48000])
async def test_local_audio_resampling_keeps_exact_sample_budget(rate: int) -> None:
    """真实 FLV 毫秒时基与 AAC 帧长不同步，解码后不能多发采样或拒绝整段。"""
    flv = await asyncio.to_thread(
        subprocess.check_output,
        [ffmpeg_bin(), "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "color=size=160x90:d=3",
         "-f", "lavfi", "-i", f"anullsrc=r={rate}:cl=stereo:d=3", "-c:v", "flv1", "-c:a", "aac",
         "-f", "flv", "pipe:1"], timeout=15,
    )
    response = httpx.Response(200, stream=httpx.ByteStream(flv))
    pcm = await _decode(response, seconds=2)
    assert len(pcm) == 2 * SAMPLE_RATE * 2
