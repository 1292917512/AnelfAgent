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


async def test_receipt_replay_partial_failure_and_expiry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from agent.channel.receipts import DeliveryWatch
    from agent.messages import build_entity_scope
    from channels._shared import receipts

    sink = AsyncMock()
    monkeypatch.setattr(receipts, "receipt_sink", SimpleNamespace(get=lambda: sink))
    path = tmp_path / "receipts.db"
    scope = build_entity_scope("user", "twilio_sms", "42")
    watch = DeliveryWatch(scope=scope, message_ids=("a", "b"), inputs=frozenset({8}),
                          content="甲乙", parts=("甲", "乙"))
    inbox = await ChannelInbox.open(path, AsyncMock())
    try:
        await inbox.receipt("a", "sent")
        await inbox.receipt("a", "queued")
        await inbox.receipt("b", "accepted")
        await inbox.receipts.track(watch)
        sink.assert_awaited_once_with(watch, "accepted")
        assert (await inbox.progress()).awaiting_receipt == 1
        assert await inbox.receipt_status("a") == "sent"
    finally:
        await inbox.close()
    inbox = await ChannelInbox.open(path, AsyncMock())
    try:
        await asyncio.gather(inbox.receipt("b", "failed"), inbox.receipt("b", "undelivered"))
        assert [c.args[1] for c in sink.await_args_list] == ["accepted", "sent", "failed"]
        prefix = sink.await_args_list[1].args[0]
        assert (prefix.content, prefix.inputs, prefix.message_ids) == ("甲", frozenset(), ("a",))
        assert (await inbox.progress()).awaiting_receipt == 0
        await inbox.receipt("c", "queued")
        expired = DeliveryWatch(scope=scope, message_ids=("c",), created_ns=1)
        await inbox.receipts.track(expired)
        sink.assert_awaited_with(expired, "unknown")
    finally:
        await inbox.close()


async def test_early_and_late_callbacks_recover_only_local_work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from agent.channel.receipts import DeliveryWatch
    from agent.messages import build_entity_scope
    from channels._shared import receipts

    sink = AsyncMock(side_effect=[OSError("busy"), None, None])
    monkeypatch.setattr(receipts, "receipt_sink", SimpleNamespace(get=lambda: sink))
    inbox = await ChannelInbox.open(tmp_path / "receipts.db", AsyncMock())
    watch = DeliveryWatch(scope=build_entity_scope("user", "whatsapp_cloud", "42"),
                          relay_from=build_entity_scope("group", "github", "owner/repo"),
                          message_ids=("first",), content="完成", inputs=frozenset({7}))
    try:
        await inbox.receipt("first", "sent")
        await inbox.receipts.track(watch)
        await inbox.receipts.recover()
        assert (await inbox.progress()).awaiting_receipt == 0
        await inbox.receipt("first", "failed")
        await inbox.receipt("first", "failed")
        await inbox.receipts.recover()
        assert [c.args[1] for c in sink.await_args_list] == ["sent", "sent", "failed"]
        assert not sink.await_args_list[-1].args[0].content
        assert sink.await_args_list[-1].args[0].relay_from == watch.relay_from
    finally:
        await inbox.close()


@pytest.mark.parametrize("expired", [False, True])
async def test_unsettled_parts_survive_earlier_failure_or_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, expired: bool,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from agent.channel.receipts import DeliveryWatch
    from agent.messages import build_entity_scope
    from channels._shared import receipts

    sink = AsyncMock()
    monkeypatch.setattr(receipts, "receipt_sink", SimpleNamespace(get=lambda: sink))
    path = tmp_path / "parts.db"
    scope = build_entity_scope("user", "whatsapp_cloud", "42")
    watch = DeliveryWatch(scope=scope, message_ids=("a", "b", "c"), inputs=frozenset({7}),
                          parts=("甲", "乙", "丙"), content="甲乙丙", reply_to="origin")
    inbox = await ChannelInbox.open(path, AsyncMock())
    try:
        for mid in watch.message_ids:
            await inbox.submitted(mid, "accepted")
        await inbox.receipt("c", "delivered")
        if expired:
            state = await inbox.receipts.track(watch.model_copy(update={"created_ns": 1}))
            assert state == "unknown"
            assert [(c.args[0].message_ids, c.args[1]) for c in sink.await_args_list] == [
                (("c",), "sent"), (("a", "b"), "unknown"),
            ]
            assert (await inbox.progress()).awaiting_receipt == 0
            return
        await inbox.receipts.track(watch)
        await inbox.receipt("a", "failed")
        assert (await inbox.progress()).awaiting_receipt == 1
    finally:
        await inbox.close()
    inbox = await ChannelInbox.open(path, AsyncMock())
    try:
        await inbox.receipt("a", "failed")
        await inbox.receipt("b", "sent")
        await inbox.receipt("b", "read")
        await inbox.receipt("b", "queued")
        await inbox.receipts.recover()
        assert [c.args[1] for c in sink.await_args_list] == ["accepted", "sent", "failed", "sent"]
        assert [(part.message_ids, part.content, part.inputs, part.reply_to)
                for part, state in (c.args for c in sink.await_args_list) if state == "sent"] == [
            (("c",), "丙", frozenset(), "origin"), (("b",), "乙", frozenset(), "origin"),
        ]
        assert (await inbox.progress()).awaiting_receipt == 0
    finally:
        await inbox.close()
