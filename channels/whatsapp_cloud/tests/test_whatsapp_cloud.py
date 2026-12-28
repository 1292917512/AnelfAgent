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
