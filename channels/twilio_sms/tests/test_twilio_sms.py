import asyncio
from urllib.parse import parse_qs

import httpx
from fastapi import FastAPI
from twilio.request_validator import RequestValidator

from channels._shared.tests.transport import local, request
from channels.twilio_sms import adapter
from channels.twilio_sms.config import TwilioConfig


async def test_signed_sms_and_independent_submission_receipt(tmp_path, monkeypatch):
    ch = adapter.TwilioSmsChannel()
    sid = "AC" + "a" * 32
    uid = "+15551230001"
    ch._config = TwilioConfig(
        account_sid=sid,
        auth_token="secret",
        from_number="+15551230002",
        public_url="https://test.invalid/api/channels/twilio_sms",
    )

    def api(req):
        assert req.url.path.endswith("/Messages.json") and parse_qs(req.content.decode())["To"] == [uid]
        assert req.headers["authorization"].startswith("Basic ")
        return httpx.Response(201, json={"sid": "SM" + "b" * 32, "status": "queued"})

    monkeypatch.setattr(adapter, "active", lambda _: ch)
    app = FastAPI()
    app.include_router(adapter.build_router())
    async with (
        local(ch, tmp_path, api) as q,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://internal") as http,
    ):
        form = {
            "From": uid,
            "To": ch.config.from_number,
            "MessageSid": "SM" + "d" * 32,
            "AccountSid": sid,
            "Body": "hello",
            "NumMedia": "0",
        }
        sig = RequestValidator("secret").compute_signature(ch.config.public_url + "/webhook", form)
        assert (await http.post("/webhook", data=form)).status_code == 403
        res = await http.post("/webhook", data=form, headers={"X-Twilio-Signature": sig})
        assert res.status_code == 200 and res.text == "<Response/>"
        assert (await asyncio.wait_for(q.get(), 1)).sender.user_id == uid
        result = await ch.forward_message(request("twilio_sms", uid, "bye"))
        assert result.message_ids == ["SM" + "b" * 32]
        assert not result.success and result.status == "queued" and result.outcome == "pending"
        event = {"AccountSid": sid, "MessageSid": "SM" + "b" * 32, "MessageStatus": "delivered"}
        sig = RequestValidator("secret").compute_signature(ch.config.public_url + "/status", event)
        assert (await http.post("/status", data=event, headers={"X-Twilio-Signature": sig})).status_code == 204
        assert await ch.inbox.receipt_status(event["MessageSid"]) == "delivered"
