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

from agent.channel.schemas import MessageKind, SegmentType, SendRequest, SendSegment
from channels.telegram.adapter import TelegramAdapter
from channels.telegram.config import TelegramConfig
from channels.telegram.handlers import _tg_download, handle_callback_query, handle_message
from core.entity import EntityRegistry

_T = TypeVar("_T")


async def test_concurrent_downloads_keep_same_named_documents_separate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setattr("channels.telegram.handlers._upload_dir", lambda _: str(tmp_path))
    monkeypatch.setattr("time.time", lambda: 100.0)
    context = Mock()
    file = Mock(file_path="docs/item.txt", download_to_drive=AsyncMock())
    context.bot.get_file = AsyncMock(return_value=file)
    results = await asyncio.gather(*(
        _tg_download(context, file_id, SegmentType.FILE, hint_name="report.txt") for file_id in ("a", "b")
    ))
    paths = {Path(local) for local, _ in results}
    assert len(paths) == 2
    assert all(path.parent == tmp_path and path.name.endswith("_report.txt") for path in paths)
    assert {Path(call.args[0]) for call in file.download_to_drive.await_args_list} == paths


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
        assert json.loads(result) == {"success": True, "chat_id": "-123", "message_id": 123}
        send.assert_awaited_once()
        params = send.await_args.kwargs
        assert params[native] == "file-id" and params["caption"] == "caption"
        assert params["message_thread_id"] == 8 and params["reply_to_message_id"] == 11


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
