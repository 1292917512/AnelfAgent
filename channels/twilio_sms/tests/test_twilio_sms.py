import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi import FastAPI
from twilio.request_validator import RequestValidator

from agent.channel import delivery, output_tools
from agent.messages import build_entity_scope
from channels._shared import receipts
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


@pytest.mark.parametrize(("last", "early", "written"), [
    ("", True, []), ("sent", True, ["乙"]), ("delivered", True, ["乙"]),
    ("delivered", False, ["甲乙"]), ("rejected", False, ["甲"]), ("rejected", True, []),
])
async def test_sent_response_respects_failure_of_an_earlier_part(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, last: str, early: bool, written: list[str],
) -> None:
    ch = adapter.TwilioSmsChannel()
    ch._config = TwilioConfig(account_sid="AC" + "a" * 32, auth_token="test", from_number="+15551230002",
                              public_url="https://test.invalid/api/channels/twilio_sms")
    ch.text_limit = 1
    scope = build_entity_scope("user", ch.channel_id, "+15551230001")
    first, second = "SM" + "b" * 32, "SM" + "c" * 32
    sink, direct = AsyncMock(), AsyncMock()
    monkeypatch.setattr(receipts, "receipt_sink", SimpleNamespace(get=lambda: sink))
    monkeypatch.setattr(output_tools, "_get_channel", lambda _: ch)
    monkeypatch.setattr(output_tools, "_record_sent_reply", direct)
    monkeypatch.setattr("agent.channel.outbound_guard._recent", {})

    async def api(req: httpx.Request) -> httpx.Response:
        if parse_qs(req.content.decode())["Body"] == ["甲"]:
            if early:
                await ch.inbox.receipt(first, "undelivered")
            return httpx.Response(201, json={"sid": first, "status": "sent"})
        if last == "rejected":
            return httpx.Response(400)
        return httpx.Response(201, json={"sid": second, "status": last})

    async with local(ch, tmp_path, api):
        with delivery.capture_deliveries(scope):
            delivery.observe_reply_inputs(frozenset({8}))
            result = json.loads(await output_tools.send_text_to_channel(ch.channel_id, scope, "甲乙" if last else "甲"))
            whole = not early and last != "rejected"
            assert result["success"] is whole and delivery.delivery_count() == int(whole)
            if early:
                assert delivery.waiting_inputs() == {8}
                if last:
                    assert result["outcome"] == "partial"
                    assert result["completed_segments"] == ([2] if written else [])
                    assert result["failed_segments"] == ([1] if written else [1, 2])
                else:
                    assert result["outcome"] == "failed"
        await ch.inbox.receipt(first, "undelivered")
        await ch.inbox.receipt(first, "sent")
        await ch.inbox.receipts.recover()
        direct.assert_not_awaited()
        events = [c.args for c in sink.await_args_list]
        assert [w.message_ids for w, state in events if state == "failed"] == [(first,)]
        assert [w.content for w, state in events if state == "sent"] == written
        assert all(w.inputs == ({8} if whole else set()) for w, state in events if state == "sent")
