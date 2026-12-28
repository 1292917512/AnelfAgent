import asyncio
import hmac
import json
import time

import httpx
import pytest
from fastapi import HTTPException

from channels._shared.callbacks import signed_json
from channels._shared.tests.transport import local, request
from channels.whatsapp_cloud.adapter import WhatsAppCloudChannel
from channels.whatsapp_cloud.config import WhatsAppConfig


async def test_bsuid_only_replay_and_customer_window(tmp_path):
    ch = WhatsAppCloudChannel()
    ch._config = WhatsAppConfig(phone_number_id="123", access_token="token", app_secret="secret")
    user = "US.13491208655302741918"
    msg = {
        "from_user_id": user,
        "id": "wamid.1",
        "type": "text",
        "text": {"body": "hello"},
        "timestamp": str(int(time.time())),
    }
    data = {
        "metadata": {"phone_number_id": "123"},
        "contacts": [{"user_id": user, "profile": {"username": "sam"}}],
        "messages": [msg],
    }
    body = json.dumps(
        {"object": "whatsapp_business_account", "entry": [{"changes": [{"field": "messages", "value": data}]}]}
    ).encode()
    sig = "sha256=" + hmac.digest(b"secret", body, "sha256").hex()
    with pytest.raises(HTTPException):
        signed_json(body + b" ", "secret", sig)

    def api(req):
        assert req.url.path == "/v27.0/123/messages"
        sent = json.loads(req.content)
        assert sent["recipient"] == user and "to" not in sent
        return httpx.Response(200, json={"messages": [{"id": "wamid.sent"}]})

    async with local(ch, tmp_path, api) as q:
        await ch.event(signed_json(body, "secret", sig))
        got = await asyncio.wait_for(q.get(), 1)
        assert got.sender.user_id == user and got.sender.user_name == "sam" and got.trigger_mind
        result = await ch.forward_message(request("whatsapp_cloud", user, "yes", reply="wamid.1"))
        assert result.message_ids == ["wamid.sent"] and result.submitted_reply_to == "wamid.1"
        assert not result.success and result.status == "accepted" and result.outcome == "pending"
        msg.update(id="old", timestamp=str(int(time.time() - 90000)), from_user_id="US.old123")
        await ch.event(
            {"object": "whatsapp_business_account", "entry": [{"changes": [{"field": "messages", "value": data}]}]}
        )
        assert not (await ch.forward_message(request("whatsapp_cloud", "US.old123", "expired"))).success
        status = {
            "metadata": {"phone_number_id": "123"},
            "statuses": [{"id": "wamid.sent", "status": "read"}, {"id": "wamid.sent", "status": "sent"}],
        }
        await ch.event(
            {"object": "whatsapp_business_account", "entry": [{"changes": [{"field": "messages", "value": status}]}]}
        )
        assert await ch.inbox.receipt_status("wamid.sent") == "read"


@pytest.mark.parametrize("early", ["read", "failed"])
async def test_callback_ahead_of_submission_is_already_reflected_in_the_tool_result(
    tmp_path, monkeypatch: pytest.MonkeyPatch, early: str,
) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from agent.channel import delivery, output_tools
    from agent.messages import build_entity_scope
    from channels._shared import receipts

    ch = WhatsAppCloudChannel()
    ch._config = WhatsAppConfig(phone_number_id="123", access_token="token", app_secret="secret")
    user = "US.13491208655302741918"
    scope = build_entity_scope("user", ch.channel_id, user)
    sink = AsyncMock()
    save = AsyncMock()
    monkeypatch.setattr(receipts, "receipt_sink", SimpleNamespace(get=lambda: sink))
    monkeypatch.setattr(output_tools, "_get_channel", lambda _: ch)
    monkeypatch.setattr(output_tools, "_record_sent_reply", save)
    monkeypatch.setattr("agent.channel.outbound_guard._recent", {})

    async def api(req: httpx.Request) -> httpx.Response:
        status = {"metadata": {"phone_number_id": "123"}, "statuses": [{"id": "wamid.sent", "status": early}]}
        await ch.event(
            {"object": "whatsapp_business_account", "entry": [{"changes": [{"field": "messages", "value": status}]}]}
        )
        return httpx.Response(200, json={"messages": [{"id": "wamid.sent"}]})

    async with local(ch, tmp_path, api):
        await ch.inbox.remember_latest("window/" + user, time.time())
        with delivery.capture_deliveries(scope):
            delivery.observe_reply_inputs(frozenset({1}))
            result = json.loads(await output_tools.send_text_to_channel(ch.channel_id, scope, "请确认时间"))
            assert result["success"] == (early == "read")
            assert result["status"] == ("sent" if early == "read" else "failed")
            assert "等待" not in result.get("hint", "")
            assert delivery.delivery_count() == int(early == "read")
            assert delivery.waiting_inputs() == (frozenset() if early == "read" else frozenset({1}))
        save.assert_not_awaited()
        sink.assert_awaited_once()
        assert sink.await_args.args[1] == result["status"]
        assert (await ch.inbox.progress()).awaiting_receipt == 0
