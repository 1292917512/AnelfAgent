"""通过真实 PTB Update 和本地 Bot 替身检查入站话题、出站参数与回执。"""

import asyncio
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from telegram import Update
from telegram.error import BadRequest, TimedOut

from agent.channel.schemas import SendRequest, SendSegment
from channels.telegram.adapter import TelegramAdapter
from channels.telegram.config import TelegramConfig
from channels.telegram.handlers import handle_message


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
    await handle_message(update, SimpleNamespace(bot=SimpleNamespace(id=99)), bot_username="test_bot",
                         require_mention=True, on_message=sink)
    msg = sink.await_args.args[0]
    assert (msg.is_to_me, msg.trigger_mind, msg.content) == (expected, expected, content)


@pytest.mark.parametrize(("chat_type", "chat_id"), [("supergroup", -123), ("private", 456)])
async def test_topic_round_trip(chat_type: str, chat_id: int) -> None:
    channel = TelegramAdapter()
    channel._config = TelegramConfig(require_mention=True, unmentioned_trigger_percent=100)
    bot = AsyncMock()
    bot.id = 99
    bot.send_message.return_value.message_id = 71
    bot.send_photo.return_value.message_id = 72
    channel._app = SimpleNamespace(bot=bot)
    channel._tg_loop = asyncio.get_running_loop()
    sink = AsyncMock()
    for tid in (7, 8):
        update = Update.de_json({"update_id": tid, "message": {
            "chat": {"id": chat_id, "type": chat_type, "is_forum": chat_type == "supergroup"},
            "from": {"id": 456, "is_bot": False, "first_name": "Alice"}, "message_thread_id": tid,
            "message_id": 100 + tid, "date": 1, "text": "hello",
        }}, None)
        await handle_message(update, SimpleNamespace(bot=bot), bot_username="test_bot", require_mention=True,
                             unmentioned_trigger_percent=100, on_message=sink)
        incoming = sink.await_args.args[0]
        assert incoming.session_id == f"topic:{tid}" and incoming.trigger_mind
        assert incoming.is_to_me == (chat_type == "private")
        receipt = await channel.forward_message(SendRequest(
            adapter_key="telegram", channel=incoming.channel, extra={"session_id": incoming.session_id},
            reply_to=incoming.message_id, segments=[SendSegment(content="reply"),
                                                    SendSegment(type="image", file_path="file-id")],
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


async def test_late_chunk_and_unconfirmed_platform_operations() -> None:
    channel = TelegramAdapter()
    channel._config = TelegramConfig(text_limit=20)
    bot = AsyncMock()
    channel._app = SimpleNamespace(bot=bot)
    channel._tg_loop = asyncio.get_running_loop()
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
