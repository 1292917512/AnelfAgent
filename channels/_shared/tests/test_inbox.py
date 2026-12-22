"""共享收件箱关闭与入站唤醒的竞态。"""

import asyncio
from pathlib import Path

import pytest

from agent.channel.schemas import AdapterMessage
from channels._shared.inbox import ChannelInbox


async def test_close_when_inbox_wakes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    queue: asyncio.Queue[AdapterMessage] = asyncio.Queue()
    inbox = await ChannelInbox.open(tmp_path / "inbox.sqlite", queue.put)
    sleeping, woken = asyncio.Event(), asyncio.Event()
    wait = inbox._wake.wait

    async def observed_wait() -> bool:
        sleeping.set()
        await wait()
        woken.set()
        return True

    monkeypatch.setattr(inbox._wake, "wait", observed_wait)
    try:
        async with asyncio.timeout(2):
            await sleeping.wait()
            inbox._wake.set()
            await woken.wait()
            await inbox.close()
        assert inbox._worker.done()
    finally:
        await inbox.close()
