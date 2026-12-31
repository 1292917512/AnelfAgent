"""投递标签、回执隔离与后台生命周期。"""

import asyncio
import json

import pytest

from agent.channel.delivery import (
    capture_deliveries,
    confirm_delivery,
    delivery_count,
    delivery_inputs,
    delivery_tags,
    observe_delivery_context,
    record_delivery,
)
from agent.mind.execution.result_pipeline import _truncate_json_output
from core.tags import etag_all, strip_message_meta_tags


def test_delivery_labels_roundtrip_and_never_escape_outbound():
    scope = "user_webui:用户#chat_1"
    tags = delivery_tags("internal", "pending", scope)
    assert dict(etag_all(tags)) == {
        "delivery_mode": "internal", "delivery_status": "pending", "delivery_scope": scope,
    }
    assert strip_message_meta_tags(tags + "正文[at_uid:123]") == "正文[at_uid:123]"
    assert delivery_count() == 0


def test_nested_execution_does_not_confirm_parent_delivery():
    with capture_deliveries("user_qq:1"):
        with capture_deliveries("reflect:child"):
            record_delivery("user_qq:1")
            assert delivery_count() == 0
        assert delivery_count() == 0
        record_delivery("user_qq:1")
        assert delivery_count() == 1


def test_explicit_silence_is_scoped_and_does_not_claim_sent():
    from agent.mind.tools.core import _end_reply_tool
    from core.conversation_scope import bind_scope, reset_scope

    scope = "user_webui:web_user#chat_1"
    token = bind_scope(scope)
    try:
        with capture_deliveries(scope):
            result = json.loads(_end_reply_tool())
            assert delivery_count() == 0
    finally:
        reset_scope(token)
    assert result["action"] == "end_reply"
    assert dict(etag_all(result["delivery"])) == {
        "delivery_mode": "silent", "delivery_status": "skipped", "delivery_scope": scope,
    }


async def test_concurrent_channels_keep_independent_receipts():
    async def run(scope: str) -> int:
        with capture_deliveries(scope):
            await asyncio.sleep(0)
            record_delivery("user_qq:1")
            return delivery_count()

    assert await asyncio.gather(run("user_qq:1"), run("user_telegram:1")) == [1, 0]


async def test_late_background_delivery_cannot_update_finished_capture():
    release = asyncio.Event()

    async def late_send() -> int:
        await release.wait()
        record_delivery("user_qq:1")
        return delivery_count()

    with capture_deliveries("user_qq:1"):
        task = asyncio.create_task(late_send())
    with capture_deliveries("user_qq:1"):
        release.set()
        assert await task == 0
        assert delivery_count() == 0


async def test_cross_reply_watermarks_are_request_scoped_and_ignore_late_delivery():
    from unittest.mock import AsyncMock

    acknowledge = AsyncMock()
    target = "user_webui:1#second"
    release = asyncio.Event()
    async def late_send():
        inputs = delivery_inputs(target)
        await release.wait()
        await confirm_delivery(target, inputs)

    with capture_deliveries("user_webui:1#first", acknowledge=acknowledge):
        observe_delivery_context([{"_source": {"origin": "cross_channel_narrative", "scope": target,
                                               "role": "user", "id": 100}}])
        assert not delivery_inputs("user_webui:1#first")
        task = asyncio.create_task(late_send())
        await asyncio.sleep(0)
        observe_delivery_context([])
        assert not delivery_inputs(target)
    release.set()
    await task
    acknowledge.assert_not_called()


async def test_acknowledgement_failure_does_not_turn_successful_send_into_retry():
    async def broken(scope, ids):
        raise RuntimeError("queue unavailable")
    with capture_deliveries("user_qq:1", acknowledge=broken):
        await confirm_delivery("user_webui:1", frozenset({100}))
        record_delivery("user_qq:1")
        record_delivery("user_qq:1")
        assert delivery_count() == 2


async def test_background_send_cannot_acknowledge_a_later_model_input():
    from unittest.mock import AsyncMock

    acknowledge = AsyncMock()
    target = "user_webui:1#other"
    release = asyncio.Event()
    async def send():
        await release.wait()
        assert delivery_inputs(target, reply_to_message_id="m100") == {100}
        assert not delivery_inputs(target, reply_to_message_id="m200")
        await confirm_delivery(target, delivery_inputs(target))

    def messages(ts):
        return [{"_source": {"origin": "cross_channel_narrative", "scope": target, "role": "user",
                             "id": ts, "message_id": f"m{ts}"}}]

    with capture_deliveries("user_qq:1", acknowledge=acknowledge):
        observe_delivery_context(messages(100))
        task = asyncio.create_task(send())
        observe_delivery_context(messages(200))
        release.set()
        await task
        acknowledge.assert_awaited_once_with(target, frozenset({100}))


@pytest.mark.parametrize("limit", [600, 10000])
def test_result_budget_preserves_delivery_tags(limit: int):
    payload = {f"large_{i}": "数据" * 1000 for i in range(60)}
    payload.update(success=True, delivery=delivery_tags("channel", "sent", "group_qq:1"))
    result = _truncate_json_output("send_message", json.dumps(payload), limit)
    assert result is not None
    compacted = json.loads(result)
    assert compacted["success"] is True
    assert compacted["delivery"] == payload["delivery"]


async def test_typing_cleanup_on_cancellation(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from agent.channel.channel_types import ChannelStatus
    from agent.channel.feedback import reply_feedback
    from agent.messages import build_entity_scope

    channel = SimpleNamespace(status=ChannelStatus.RUNNING, config=SimpleNamespace(typing_indicator=True),
                              typing_interval=0, set_typing=AsyncMock())
    monkeypatch.setattr("agent.channel.manager.get_channel_manager", lambda: SimpleNamespace(get=lambda _: channel))
    with pytest.raises(asyncio.CancelledError):
        async with reply_feedback(build_entity_scope("user", "weixin", "u"), has_input=True):
            await asyncio.sleep(0)
            raise asyncio.CancelledError()
    assert [c.kwargs["active"] for c in channel.set_typing.await_args_list] == [True, False]


def test_platform_splits_preserve_boundaries_and_actual_limits():
    from agent.channel.utils.formatter import chunk_text

    for value in ("👩‍💻", "🇨🇳", "e\u0301", "<@U12345>", '<at user_id="ou_a">小安</at>'):
        original = "x" * 31 + value + " 之后\n"
        assert chunk_text(original, 32) == ["x" * 31, value + " 之后\n"]
    code = "甲 < 乙\n" * 30
    parts = chunk_text("```py\n" + code + "```", 48, markdown=True, measure=lambda s: len(s.encode()))
    assert all(len(c.encode()) <= 48 and c.startswith("```py\n") and c.endswith("```") for c in parts)
    assert "".join(c[6:-3] for c in parts) == code
    with pytest.raises(ValueError):
        chunk_text("👩‍💻", 2)


@pytest.mark.parametrize("state", ["accepted", "sent", "unknown"])
def test_exhausted_turn_keeps_real_delivery_controls(state):
    from agent.channel.delivery import accepted_delivery_scope, confirmed_delivery_scope
    from agent.messages import build_entity_scope
    from agent.mind.execution.result_pipeline import _receipt_summary

    scope = build_entity_scope("user", "twilio_sms", "42")
    original = json.dumps({
        "content": "x" * 20000, "success": state == "sent", "message_id": "native",
        "tracking": state == "accepted", "outcome": "pending" if state == "accepted" else state,
        "delivery": delivery_tags("channel", state, scope),
        **({"completed_segments": [2], "failed_segments": [1]} if state == "unknown" else {}),
    })
    for compact in (_truncate_json_output("send_message", original, 200), _receipt_summary(original, "预算已耗尽")):
        parsed = json.loads(compact)
        assert parsed["message_id"] == "native" and len(compact) < 700
        if state == "unknown":
            assert (parsed["completed_segments"], parsed["failed_segments"]) == ([2], [1])
        assert accepted_delivery_scope(parsed) == (scope if state == "accepted" else "")
        assert confirmed_delivery_scope(parsed) == (scope if state == "sent" else "")
