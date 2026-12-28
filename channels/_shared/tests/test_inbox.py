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


async def test_ordered_retry_survives_legacy_db_and_allows_other_chats(tmp_path: Path) -> None:
    import sqlite3

    from channels._shared.incoming import incoming

    def message(mid: str, room: str = "one") -> AdapterMessage:
        return incoming("local", room=room, user=room, mid=mid, text="test")

    path = tmp_path / "inbox.sqlite"
    old = sqlite3.connect(path)
    try:
        old.execute("CREATE TABLE messages(event TEXT PRIMARY KEY,body TEXT,due REAL DEFAULT 0,attempts INTEGER DEFAULT 0)")
        old.execute("INSERT INTO messages(event,body) VALUES (?,?)", ("legacy", message("legacy").model_dump_json()))
        old.commit()
    finally:
        old.close()

    got: list[str] = []
    blocked, release = asyncio.Event(), asyncio.Event()
    failed = False

    async def consume(m: AdapterMessage) -> None:
        nonlocal failed
        if m.message_id == "a" and not failed:
            blocked.set()
            await release.wait()
            failed = True
            raise OSError("storage unavailable")
        got.append(m.message_id)

    box = await ChannelInbox.open(path, consume)
    try:
        async with asyncio.timeout(4):
            while not got:
                await asyncio.sleep(0.01)
            await box.put("a", message("a"))
            await blocked.wait()
            await box.put("b", message("b"))
            await box.put("c", message("c", "other"))
            while "c" not in got:
                await asyncio.sleep(0.01)
            assert got == ["legacy", "c"]
            release.set()
            while not (await box.progress()).retrying:
                await asyncio.sleep(0.01)
            status = await box.progress()
            assert (status.pending, status.retrying, status.last_error) == (2, 1, "OSError")
            assert await box.retry_failed() == 1
            while (await box.progress()).pending:
                await asyncio.sleep(0.01)
            assert got == ["legacy", "c", "a", "b"]
            assert (await box.progress()).last_processed_at
            assert await box.retry_failed() == 0
    finally:
        await box.close()
