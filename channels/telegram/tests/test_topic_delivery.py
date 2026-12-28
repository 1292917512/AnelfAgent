"""通过真实 PTB Update 和本地 Bot 替身检查入站话题、出站参数与回执。"""

import asyncio
import json
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, TypeVar
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from telegram import Bot, Update
from telegram.error import BadRequest, TimedOut

from agent.channel.schemas import MessageKind, MessageSegment, SegmentType, SendRequest, SendSegment
from channels.telegram.adapter import TelegramAdapter
from channels.telegram.config import TelegramConfig
from channels.telegram.handlers import handle_callback_query, handle_message
from channels.telegram.media import download_file
from core.entity import EntityRegistry

_T = TypeVar("_T")


async def test_concurrent_downloads_keep_same_named_documents_separate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr("channels.telegram.media.get_upload_dir", lambda: str(tmp_path))

    async def save(path: Path) -> Path:
        path.write_bytes(b"txt")
        return path

    file = SimpleNamespace(file_path="docs/item.txt", download_to_drive=AsyncMock(side_effect=save))
    bot = SimpleNamespace(get_file=AsyncMock(return_value=file))
    segments = [MessageSegment(type=SegmentType.FILE, file_id=fid, file_name="report.txt") for fid in ("a", "b")]
    await asyncio.gather(*(download_file(bot, segment) for segment in segments))
    paths = {Path(segment.file_path) for segment in segments}
    assert len(paths) == 2
    assert all(path.parent == tmp_path / "file" and path.name.endswith("_report.txt") for path in paths)
    assert all(path.read_bytes() == b"txt" for path in paths)
    assert not list(tmp_path.rglob("*.part"))
    await download_file(bot, segments[0].model_copy(update={"file_path": ""}))
    assert bot.get_file.await_count == 2


@pytest.fixture
def bot_channel(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[TelegramAdapter, AsyncMock]]:
    channel = TelegramAdapter()
    bot = AsyncMock()

    async def call(operation: Callable[[Bot], Awaitable[_T]]) -> _T:
        return await operation(bot)

    monkeypatch.setattr(channel._runtime, "call", call)
    try:
        yield channel, bot
    finally:
        EntityRegistry.unregister(channel.get_entity_name())


@pytest.mark.parametrize(("text", "entity", "expected", "content"), [
    ("@TeSt_BoT", {"type": "mention", "offset": 0, "length": 9}, True, "@TeSt_BoT"),
    ("@test_bot2", {"type": "mention", "offset": 0, "length": 10}, False, "@test_bot2"),
    ("@test_bot", {"type": "code", "offset": 0, "length": 9}, False, "@test_bot"),
    ("😀 小安!", {"type": "text_mention", "offset": 3, "length": 2,
               "user": {"id": 99, "first_name": "小安", "is_bot": True}}, True, "😀 [at_uid:99]!"),
])
async def test_mentions_follow_native_entities(text: str, entity: dict[str, Any], expected: bool, content: str) -> None:
    update = Update.de_json({"update_id": 1, "message": {
        "message_id": 11, "date": 1, "chat": {"id": -123, "type": "supergroup"},
        "from": {"id": 1, "is_bot": False, "first_name": "Alice"}, "text": text, "entities": [entity],
    }}, None)
    sink = AsyncMock()
    await handle_message(update, Mock(bot=SimpleNamespace(id=99)), bot_username="test_bot",
                         require_mention=True, on_message=sink)
    assert sink.await_args is not None
    msg = sink.await_args.args[0]
    assert (msg.is_to_me, msg.trigger_mind, msg.content) == (expected, expected, content)
    assert msg.timestamp == 1 and msg.addressed_by == ("mention" if expected else "")


@pytest.mark.parametrize(("chat_type", "chat_id"), [("supergroup", -123), ("private", 456)])
async def test_topic_round_trip(
    chat_type: str, chat_id: int, bot_channel: tuple[TelegramAdapter, AsyncMock],
) -> None:
    channel, bot = bot_channel
    channel._config = TelegramConfig(require_mention=True, unmentioned_trigger_percent=100)
    bot.id = 99
    bot.send_message.return_value.message_id = 71
    bot.send_photo.return_value.message_id = 72
    sink = AsyncMock()
    for tid in (7, 8):
        update = Update.de_json({"update_id": tid, "message": {
            "chat": {"id": chat_id, "type": chat_type, "is_forum": chat_type == "supergroup"},
            "from": {"id": 456, "is_bot": False, "first_name": "Alice"}, "message_thread_id": tid,
            "message_id": 100 + tid, "date": 1, "text": "hello",
        }}, None)
        await handle_message(update, Mock(bot=bot), bot_username="test_bot", require_mention=True,
                             unmentioned_trigger_percent=100, on_message=sink)
        assert sink.await_args is not None
        incoming = sink.await_args.args[0]
        assert incoming.session_id == f"topic:{tid}" and incoming.trigger_mind
        assert incoming.is_to_me == (chat_type == "private")
        receipt = await channel.forward_message(SendRequest(
            adapter_key="telegram", channel=incoming.channel, extra={"session_id": incoming.session_id},
            reply_to=incoming.message_id, segments=[SendSegment(content="reply"),
                                                    SendSegment(type=SegmentType.IMAGE, file_path="file-id")],
        ))
        assert receipt.success and receipt.message_ids == ["71", "72"]
        assert receipt.submitted_reply_to == incoming.message_id and receipt.submitted_thread == str(tid)
        for send in (bot.send_message, bot.send_photo):
            assert send.await_args.kwargs["message_thread_id"] == tid
            assert send.await_args.kwargs["reply_to_message_id"] == 100 + tid

    bot.send_message.reset_mock()
    bot.send_message.side_effect = BadRequest("Message thread not found")
    failed = json.loads(await channel.send_text(str(chat_id), "reply", session_id="topic:7"))
    assert not failed["success"]
    bot.send_message.assert_awaited_once()
    assert bot.send_message.await_args.kwargs["message_thread_id"] == 7


async def test_late_chunk_and_unconfirmed_platform_operations(bot_channel: tuple[TelegramAdapter, AsyncMock]) -> None:
    channel, bot = bot_channel
    channel._config = TelegramConfig(text_limit=20)
    try:
        raise httpx.ReadTimeout("reply lost")
    except httpx.ReadTimeout as exc:
        timeout = TimedOut()
        timeout.__cause__ = exc
    bot.send_message.side_effect = [SimpleNamespace(message_id=5), timeout]
    result = json.loads(await channel.send_text("42", "short words " * 20))
    assert not result["success"] and result["message_ids"] == [5] and bot.send_message.await_count == 2
    bot.edit_message_text.side_effect = bot.delete_message.side_effect = BadRequest("message unavailable")
    assert not json.loads(await channel.edit_message("42", "5", "edit"))["success"]
    assert not json.loads(await channel.delete_message("42", "5"))["success"]


async def test_media_methods_preserve_native_field_topic_and_reply(bot_channel: tuple[TelegramAdapter, AsyncMock]) -> None:
    channel, bot = bot_channel
    channel._config = TelegramConfig(reply_to_mode="all")
    for kind in ("photo", "video", "audio", "voice", "file", "animation"):
        native = "document" if kind == "file" else kind
        send = getattr(bot, f"send_{native}")
        send.return_value.message_id = 123
        result = await getattr(channel, f"send_{kind}")(
            "-123", "file-id", caption="caption", session_id="topic:8", reply_to="11",
        )
        assert json.loads(result) == {
            "success": True, "chat_id": "-123", "message_id": 123,
            "submitted_reply_to": "11", "submitted_thread": "8",
        }
        send.assert_awaited_once()
        params = send.await_args.kwargs
        assert params[native] == "file-id" and params["caption"] == "caption"
        assert params["message_thread_id"] == 8 and params["reply_to_message_id"] == 11


async def test_timeout_does_not_erase_media_receipts_or_prompt_a_retry(bot_channel) -> None:
    from channels._shared.tests.transport import request

    channel, bot = bot_channel
    channel._config = TelegramConfig(reply_to_mode="all")
    bot.send_message.return_value.message_id = 21
    bot.send_video.side_effect = TimedOut()
    req = request("telegram", "-123", "视频如下", reply="11", session_id="topic:8")
    req.segments.append(SendSegment(type=SegmentType.VIDEO, file_path="file-id"))
    result = await channel.forward_message(req)
    assert (result.outcome, result.part_outcome, result.completed_segments) == ("partial", "unknown", [1])
    assert result.confirmed_content == "视频如下" and result.message_ids == ["21"]
    assert (result.submitted_reply_to, result.submitted_thread) == ("11", "8")
    bot.send_video.assert_awaited_once()
    bot.send_poll.side_effect = TimedOut()
    poll = json.loads(await channel.send_poll("-123", "几点？", "10点|11点"))
    assert not poll["success"] and poll["outcome"] == "unknown"
    bot.send_poll.assert_awaited_once()


async def test_typing_tracks_reply_and_topic_not_submission(bot_channel, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent.channel.channel_types import ChannelStatus
    from agent.channel.feedback import reply_feedback
    from agent.messages import build_entity_scope

    channel, bot = bot_channel
    channel._status = ChannelStatus.RUNNING
    scope = build_entity_scope("group", "telegram", "-123", "topic:8")
    monkeypatch.setattr("agent.channel.manager.get_channel_manager", lambda: SimpleNamespace(get=lambda _: channel))
    bot.send_message.return_value.message_id = 42
    for enabled in (False, True):
        channel._config = TelegramConfig(typing_indicator=enabled)
        async with reply_feedback(scope, has_input=True):
            await asyncio.sleep(0)
            assert bot.send_chat_action.await_count == int(enabled)
            await channel.send_text("-123", "hi", session_id="topic:8")
        assert bot.send_chat_action.await_count == int(enabled)
    bot.send_chat_action.assert_awaited_once_with(chat_id="-123", action="typing", message_thread_id=8)
    assert not any(t.get_name() == "telegram-typing" for t in asyncio.all_tasks())


async def test_reply_mode_and_raw_text_fallback(bot_channel) -> None:
    channel, bot = bot_channel
    for mode, raw, submitted in (("off", "4", None), ("first", "abc", None), ("all", "4", "4")):
        channel._config = TelegramConfig(reply_to_mode=mode)
        bot.send_message.side_effect = [BadRequest("Can't parse entities"), SimpleNamespace(message_id=7)]
        result = json.loads(await channel.send_text("42", "**3 < 4**", reply_to=raw))
        assert result.get("submitted_reply_to") == submitted
        assert bool(result.get("warning")) == (submitted is None)
        assert bot.send_message.await_args.kwargs["text"] == "**3 < 4**"
        assert "parse_mode" not in bot.send_message.await_args.kwargs


def test_html_protects_mentions_and_code() -> None:
    from channels.telegram.format import markdown_to_telegram_html
    from core.tags import tag_label

    mention = tag_label("at_uid", "123")
    text = markdown_to_telegram_html(f"{mention} 与 `{mention}`\n```py\nif a < b: a = '**原文**'\n```")
    assert text.count('href="tg://user?id=123"') == 1 and f"<code>{mention}</code>" in text
    assert "&lt; b" in text and "**原文**" in text and "<b>原文</b>" not in text


async def test_interaction_identity_is_distinct_from_the_panel() -> None:
    panel = SimpleNamespace(message_id=33, text="确认预约", date=None)
    sink = AsyncMock()
    for click in ("a", "b", "b"):
        query = SimpleNamespace(id=click, data="confirm", answer=AsyncMock())
        update = SimpleNamespace(callback_query=query, effective_message=panel,
                                 effective_chat=SimpleNamespace(id=-17, type="supergroup"),
                                 effective_user=SimpleNamespace(id=9, full_name="用户"))
        await handle_callback_query(update, Mock(), on_message=sink)
        query.answer.assert_awaited_once()
    messages = [call.args[0] for call in sink.await_args_list]
    assert [m.message_id for m in messages] == ["a", "b", "b"]
    assert all(m.kind is MessageKind.EVENT and m.reply_to_id == "33" and m.reply_content == "确认预约"
               and m.is_to_me and m.addressed_by == "interaction" for m in messages)


async def test_failed_media_keeps_file_id_caption_and_allows_explicit_refetch(
    bot_channel, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent.messages.media import segment_reference
    from core.tags import etag_all, strip_functional_tags

    channel, bot = bot_channel
    bot.id = 99
    monkeypatch.setenv("PTB_TIMEDELTA", "1")
    bot.get_file.side_effect = TimedOut()
    sink = AsyncMock()
    monkeypatch.setattr("channels.telegram.media.get_upload_dir", lambda: str(tmp_path))
    monkeypatch.setattr(channel, "on_messages", sink)
    channel._install_handlers(Mock(bot=bot))
    for mid, data in enumerate([
        {"photo": [{"file_id": "p", "file_unique_id": "p0", "width": 3, "height": 4}]},
        {"voice": {"file_id": "v", "file_unique_id": "v0", "duration": 6}},
        {"video_note": {"file_id": "n", "file_unique_id": "n0", "duration": 8, "length": 240}, "caption": "看这儿"},
    ], 1):
        update = Update.de_json({"update_id": mid, "message": {
            "message_id": mid, "date": 1, "chat": {"id": 71, "type": "private"},
            "from": {"id": 71, "is_bot": False, "first_name": "Alice"}, **data,
        }}, None)
        await channel._on_message(update, SimpleNamespace(bot=bot))
    await channel._drain_inbound()
    messages = [call.args[0][0] for call in sink.await_args_list]
    assert [m.content for m in messages] == ["", "", "看这儿"]
    segments = [m.segments[0] for m in messages]
    assert [s.file_id for s in segments] == ["p", "v", "n"]
    assert [s.duration for s in segments] == [0, 6, 8]
    for seg in segments:
        ref = segment_reference(seg, "telegram")
        assert not strip_functional_tags(ref)
        assert dict(etag_all(ref))["media_status"] == "failed" and "telegram_download_file" in ref

    async def save(path: Path) -> None:
        path.write_bytes(b"note")

    bot.get_file.side_effect = None
    bot.get_file.return_value = SimpleNamespace(file_path="private-url/hidden/n.mp4", download_to_drive=save)
    result = json.loads(await channel.download_file("n"))
    assert result["success"] and "hidden" not in str(result)
    assert Path(result["file_path"]).read_bytes() == b"note"


async def test_album_ready_before_first_wake_and_never_merges_people_or_topics(
    bot_channel, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent.channel.manager import ChannelManager
    from agent.messages.media import segment_reference

    channel, bot = bot_channel
    channel._config = TelegramConfig(require_mention=True, unmentioned_trigger_percent=0)
    channel._runtime.username = "test_bot"
    bot.id = 99
    sink = AsyncMock()
    monkeypatch.setattr(channel, "on_messages", sink)
    monkeypatch.setattr("channels.telegram.media.get_upload_dir", lambda: str(tmp_path))
    monkeypatch.setattr("channels.telegram.media._ALBUM_QUIET", 10)
    channel._install_handlers(Mock(bot=bot))

    async def save(path: Path) -> None:
        path.write_bytes(b"jpg")

    bot.get_file.return_value = SimpleNamespace(file_path="sensitive/path.jpg", download_to_drive=save)
    for mid, uid, topic in ((1, 2, 4), (2, 2, 4), (3, 9, 4), (4, 9, 6)):
        update = Update.de_json({"update_id": mid, "message": {
            "message_id": mid, "date": 1, "chat": {"id": -12, "type": "supergroup", "is_forum": True},
            "from": {"id": uid, "is_bot": False, "first_name": "Alice"}, "message_thread_id": topic,
            "media_group_id": "group1", "caption": "@test_bot 比一下" if mid == 1 else "",
            "photo": [{"file_id": f"photo{mid}", "file_unique_id": str(mid), "width": 4, "height": 4}],
        }}, None)
        await channel._on_message(update, SimpleNamespace(bot=bot))
        if mid == 2:
            sink.assert_not_awaited()
            bot.get_file.assert_not_awaited()
    await channel._drain_inbound()
    batches = [call.args[0] for call in sink.await_args_list]
    assert sorted([m.message_id for m in batch] for batch in batches) == [["1", "2"], ["3"], ["4"]]
    first, second = batches[0]
    assert first.is_to_me and not second.is_to_me and first.trigger_mind and second.trigger_mind
    assert all(not batch[0].trigger_mind for batch in batches[1:])
    for msg in (first, second):
        images, refs = ChannelManager._extract_attachments(msg)
        assert len(images) == len(refs) == 1 and refs[0].media_group_id == "group1"
        assert images[0].data == refs[0].file_path and Path(images[0].data).read_bytes() == b"jpg"
        assert "sensitive" not in segment_reference(refs[0], "telegram")


async def test_known_oversize_and_interrupted_download_never_publish_partial_files(tmp_path, monkeypatch):
    from agent.channel.media import MAX_DOWNLOAD_SIZE

    monkeypatch.setattr("channels.telegram.media.get_upload_dir", lambda: str(tmp_path))
    bot = AsyncMock()
    segment = MessageSegment(type=SegmentType.VIDEO, file_id="v", file_size=MAX_DOWNLOAD_SIZE + 1)
    await download_file(bot, segment)
    assert segment.download_status == "too_large"
    bot.get_file.assert_not_awaited()

    async def interrupt(path: Path) -> None:
        path.write_bytes(b"partial")
        raise asyncio.CancelledError

    segment.file_size = 42
    bot.get_file.return_value = SimpleNamespace(file_path="hidden/clip.mp4", download_to_drive=interrupt)
    with pytest.raises(asyncio.CancelledError):
        await download_file(bot, segment)
    assert not segment.file_path and not any(path.is_file() for path in tmp_path.rglob("*"))


async def test_edit_keeps_the_original_reply_and_has_an_independent_event_id() -> None:
    from channels.telegram.handlers import handle_edited_message

    parent = {"message_id": 31, "date": 100, "chat": {"id": -123, "type": "supergroup"},
              "from": {"id": 99, "is_bot": True, "first_name": "Anelf"}, "text": "哪天？"}
    update = Update.de_json({"update_id": 51, "edited_message": {
        "message_id": 32, "date": 101, "edit_date": 120, "chat": parent["chat"],
        "from": {"id": 7, "is_bot": False, "first_name": "Alice"}, "text": "周五", "reply_to_message": parent,
    }}, None)
    sink = AsyncMock()
    await handle_edited_message(update, Mock(bot=SimpleNamespace(id=99)), bot_username="test_bot",
                                require_mention=True, on_message=sink)
    msg = sink.await_args.args[0]
    assert msg.reply_to_id == "31" and "哪天" in msg.reply_content and msg.trigger_mind
    assert msg.message_id == "32" and msg.revision.event_id == "edit:32:51"
    assert msg.timestamp == 120 and msg.content == "周五" and msg.kind is MessageKind.EVENT
