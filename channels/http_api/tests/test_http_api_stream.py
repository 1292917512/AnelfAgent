"""http_api 频道流式面测试（不触网）。

覆盖：SSE 订阅者的 scope 前缀过滤、async 模式下 send_text 的 reply 帧投递。
"""

from __future__ import annotations

import asyncio
import json

import pytest

from channels.http_api.adapter import HttpApiChannel, _StreamSub


def _frame_json(raw: str) -> dict:
    return json.loads(raw)


class TestPushFrameScopeFilter:
    def test_matching_scope_delivered(self) -> None:
        channel = HttpApiChannel()
        sub = _StreamSub("user_http_api:u1")
        channel._stream_subs.append(sub)
        channel._push_frame({"type": "delta", "delta": "hi"}, "user_http_api:u1")
        channel._push_frame({"type": "delta", "delta": "sub"}, "user_http_api:u1#chat2")
        assert sub.queue.qsize() == 2

    def test_other_scope_filtered_out(self) -> None:
        channel = HttpApiChannel()
        sub = _StreamSub("user_http_api:u1")
        channel._stream_subs.append(sub)
        channel._push_frame({"type": "delta", "delta": "x"}, "user_http_api:u2")
        channel._push_frame({"type": "delta", "delta": "y"}, "user_webui:u1")
        channel._push_frame({"type": "delta", "delta": "z"}, "")
        assert sub.queue.qsize() == 0

    def test_prefix_must_not_swallow_similar_ids(self) -> None:
        """前缀过滤不得让 u10 的帧漏进 u1 的订阅（# 边界）。"""
        channel = HttpApiChannel()
        sub = _StreamSub("user_http_api:u1")
        channel._stream_subs.append(sub)
        channel._push_frame({"type": "delta"}, "user_http_api:u10")
        channel._push_frame({"type": "delta"}, "user_http_api:u1x")
        assert sub.queue.qsize() == 0

    def test_no_subscribers_zero_cost(self) -> None:
        channel = HttpApiChannel()
        channel._push_frame({"type": "delta"}, "user_http_api:u1")  # 不应抛异常


async def test_message_subscription_ignores_late_terminal_and_nested_activity() -> None:
    from core.activity import activity_scope
    from core.tool_context import tool_request

    channel = HttpApiChannel()
    scope = channel._delivery_key("acp-session")
    generic = _StreamSub(scope)
    current = _StreamSub(scope, message_id="next-message")
    channel._stream_subs.extend((generic, current))
    with tool_request(scope, "actor", message_id="next-message"):
        async with activity_scope("new", scope):
            await channel._on_activity_started({"message_id": "next-message", "scope": scope, "turn_id": "new"})
            await channel._on_after_reply({"scope": scope, "turn_id": "old", "reason": "interrupted"})
            await channel._on_assistant_delta({"scope": scope, "turn_id": "new", "delta": "hello"})
            async with activity_scope("child", scope):
                assert channel._deliver_to_subscribers("acp-session", {"type": "reply", "content": "child"})
            await channel.send_text("acp-session", "answer")
    await channel._on_after_reply({"scope": scope, "turn_id": "new", "reason": "completed"})
    frames = [json.loads(current.queue.get_nowait()) for _ in range(current.queue.qsize())]
    assert [f["type"] for f in frames] == ["turn_started", "delta", "reply", "turn_end"]
    assert frames[2]["content"] == "answer"
    assert generic.queue.qsize() == 5

    early = _StreamSub(scope, message_id="early")
    channel._stream_subs.append(early)
    await channel._on_after_reply({"scope": scope, "message_id": "early", "error": True, "reason": "failed"})
    assert json.loads(early.queue.get_nowait())["error"]


class TestSendTextStreamDelivery:
    def test_private_group_and_subsession_replies_do_not_cross(self) -> None:
        channel = HttpApiChannel()

        async def scenario() -> None:
            private = channel._expect_reply("42")
            group = channel._expect_reply("42", channel_type="group")
            private_sub = _StreamSub("user_http_api:42")
            first = _StreamSub("group_http_api:42#one", include_children=False)
            second = _StreamSub("group_http_api:42#two", include_children=False)
            channel._stream_subs.extend([private_sub, first, second])
            await channel.send_text("42", "group", channel_type="group")
            assert await group == "group"
            assert not private.done()
            await channel.send_text("42", "one", session_id="one", channel_type="group")
            assert json.loads(first.queue.get_nowait())["content"] == "one"
            assert second.queue.empty() and private_sub.queue.empty()
            private.cancel()

        asyncio.run(scenario())

    async def test_tiny_queue_coalesces_text_and_drains_prior_receipt_before_closing(self) -> None:
        channel = HttpApiChannel()
        scope = channel._delivery_key("u1")
        sub = _StreamSub(scope, maxsize=1)
        channel._stream_subs.append(sub)
        for word in ("one", "two"):
            assert channel._push_frame({"type": "delta", "delta": word}, scope)
        assert json.loads(sub.queue.get_nowait())["delta"] == "onetwo"
        assert channel._push_frame({"type": "reply", "content": "accepted"}, scope)
        assert not channel._push_frame({"type": "reply", "content": "rejected"}, scope)
        assert sub.closed and sub.queue.qsize() == 1
        reply, notice = (json.loads(raw) for raw in await sub.receive())
        assert reply["content"] == "accepted" and notice["type"] == "resync"
        assert notice["reconnect"] and notice["cursor"] == "after_id" and notice["missing"] == ["reply"]
        assert not await sub.receive()

    async def test_saturated_receipts_keep_gaps_and_allow_new_progress_after_read(self) -> None:
        sub = _StreamSub("scope", maxsize=2)
        for number in (1, 2):
            assert sub.push(json.dumps({"type": "reply", "content": str(number)}))
        for i in range(240):
            assert not sub.push(json.dumps({"type": "delta", "reasoning": bool(i), "delta": "x"}))
        notice, first = map(json.loads, await sub.receive())
        assert not notice["reconnect"] and notice["missing"] == ["delta", "reasoning"]
        assert first["content"] == "1"
        assert sub.push(json.dumps({"type": "delta", "delta": "abc"}))
        assert sub.push(json.dumps({"type": "delta", "delta": "def"}))
        assert json.loads((await sub.receive())[0])["content"] == "2"
        assert json.loads((await sub.receive())[0])["delta"] == "abcdef"

    @pytest.mark.parametrize("count", [254, 255, 256, 257, 4097])
    async def test_pressure_keeps_reply_and_end_with_all_consecutive_text(self, count: int) -> None:
        channel = HttpApiChannel()
        scope = channel._delivery_key("u1")
        sub = _StreamSub(scope)
        channel._stream_subs.append(sub)
        for _ in range(count):
            await channel._on_assistant_delta({"scope": scope, "turn_id": "a", "delta": "字"})
        assert json.loads(await channel.send_text("u1", "最终答复"))["success"]
        await channel._on_after_reply({"scope": scope, "turn_id": "a"})
        assert not sub.closed and 2 <= sub.queue.qsize() <= 256
        frames = []
        while not sub.queue.empty():
            frames.extend(json.loads(data) for data in await sub.receive())
        assert [f["type"] for f in frames[-2:]] == ["reply", "turn_end"]
        assert "".join(f["delta"] for f in frames[:-2]) == "字" * count

    async def test_coalescing_never_crosses_scopes_turns_or_reasoning(self) -> None:
        channel = HttpApiChannel()
        root = channel._delivery_key("u1")
        topic = channel._delivery_key("u1", "test")
        slow, fast = _StreamSub(root, maxsize=4), _StreamSub(root)
        channel._stream_subs.extend((slow, fast))
        inputs = [(root, "one", False), (root, "one", True), (topic, "one", True),
                  (topic, "two", True), (topic, "two", True)]
        for i, (scope, turn, thinking) in enumerate(inputs):
            await channel._on_assistant_delta({"scope": scope, "turn_id": turn, "delta": str(i),
                                               "reasoning": thinking})
        assert [json.loads(slow.queue.get_nowait())["delta"] for _ in range(4)] == ["0", "1", "2", "34"]
        assert [json.loads(fast.queue.get_nowait())["delta"] for _ in range(5)] == list("01234")

    def test_interrupted_turn_releases_only_its_own_waiter(self) -> None:
        channel = HttpApiChannel()

        async def scenario() -> None:
            current = channel._expect_reply("u1", "one")
            other = channel._expect_reply("u1", "two")
            await channel._on_after_reply({"scope": "user_http_api:u1#one", "reason": "interrupted", "turn_id": "run"})
            with pytest.raises(RuntimeError, match="中止"):
                await current
            assert not other.done()
            other.cancel()

        asyncio.run(scenario())

    def test_async_mode_reply_frame(self) -> None:
        """无 pending future 时经 SSE reply 帧投递最终文本。"""
        channel = HttpApiChannel()
        sub = _StreamSub("user_http_api:u1")
        channel._stream_subs.append(sub)
        result = json.loads(asyncio.run(channel.send_text("u1", "最终答复")))
        assert result["success"] is True
        assert result["delivery"] == "stream"
        frame = _frame_json(sub.queue.get_nowait())
        assert frame["type"] == "reply"
        assert frame["content"] == "最终答复"

    def test_subsession_reply_frame_names_session(self) -> None:
        channel = HttpApiChannel()
        sub = _StreamSub("user_http_api:u1")
        channel._stream_subs.append(sub)
        result = json.loads(asyncio.run(channel.send_text("u1", "答复", session_id="topic-1")))
        assert result["success"] is True
        assert _frame_json(sub.queue.get_nowait()) == {
            "type": "reply", "content": "答复", "session_id": "topic-1",
        }

    def test_pending_future_takes_precedence(self) -> None:
        """同步模式优先：future 被 resolve，流订阅者不重复收 reply 帧。"""
        channel = HttpApiChannel()

        async def scenario() -> None:
            fut = channel._expect_reply("u1")
            sub = _StreamSub("user_http_api:u1")
            channel._stream_subs.append(sub)
            result = json.loads(await channel.send_text("u1", "答复"))
            assert result["success"] is True
            assert await asyncio.wait_for(fut, timeout=1) == "答复"
            assert sub.queue.empty()

        asyncio.run(scenario())

    def test_concurrent_requests_only_receive_their_own_reply(self) -> None:
        from core.tool_context import tool_request

        channel = HttpApiChannel()

        async def scenario() -> None:
            scope = channel._delivery_key("room", channel_type="group")
            first = channel._expect_reply("room", channel_type="group", message_id="first")
            second = channel._expect_reply("room", channel_type="group", message_id="second")
            with tool_request(scope, message_id="second"):
                await channel.send_text("room", "two", channel_type="group")
            assert second.result() == "two" and not first.done()
            await channel._on_after_reply({"scope": scope, "message_id": "second", "reason": "failed"})
            with tool_request(scope, message_id="first"):
                await channel.send_text("room", "one", channel_type="group")
            assert first.result() == "one"

        asyncio.run(scenario())

    def test_pending_replies_are_isolated_by_session(self) -> None:
        channel = HttpApiChannel()

        async def scenario() -> None:
            first = channel._expect_reply("u1", "topic-1")
            second = channel._expect_reply("u1", "topic-2")
            result = json.loads(await channel.send_text("u1", "second", session_id="topic-2"))
            assert result["success"] is True
            assert await asyncio.wait_for(second, timeout=1) == "second"
            assert not first.done()
            result = json.loads(await channel.send_text("u1", "first", session_id="topic-1"))
            assert result["success"] is True
            assert await asyncio.wait_for(first, timeout=1) == "first"

        asyncio.run(scenario())

    def test_new_request_replaces_only_same_session(self) -> None:
        channel = HttpApiChannel()

        async def scenario() -> None:
            old = channel._expect_reply("u1", "topic-1")
            other = channel._expect_reply("u1", "topic-2")
            new = channel._expect_reply("u1", "topic-1")
            with pytest.raises(RuntimeError, match="被取代"):
                await old
            assert not other.done()
            assert channel._pending_replies[(channel._delivery_key("u1", "topic-1"), "")] is new

        asyncio.run(scenario())

    def test_no_future_no_subscriber_errors(self) -> None:
        channel = HttpApiChannel()
        result = json.loads(asyncio.run(channel.send_text("nobody", "text")))
        assert result["success"] is False
