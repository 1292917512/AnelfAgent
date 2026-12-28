import asyncio
from contextlib import contextmanager
from email.message import EmailMessage

from channels._shared.tests.transport import local, request
from channels.email.adapter import EmailChannel
from channels.email.config import EmailConfig


async def test_mailbox_uid_epoch_and_mime_reply(tmp_path, monkeypatch):
    ch = EmailChannel()
    ch._config = EmailConfig(address="bot@example.org")

    class Mail:
        def response(self, key):
            return key, [b"8" if key == "UIDVALIDITY" else b"51"]

        def uid(self, command, *args):
            assert command == "SEARCH" and args == ("UID", "51:*")
            return "OK", [b"50"]

    @contextmanager
    def imap():
        yield Mail()

    monkeypatch.setattr(ch, "_imap", imap)
    assert ch._fetch('{"validity":"7","uid":150}') == ("8", 50, [])
    assert ch._fetch('{"validity":"8","uid":50}') == ("8", 50, [])
    source = EmailMessage()
    source["From"] = "Alice <user@example.org>"
    source["Subject"] = "项目进度"
    source["Message-ID"] = "<1@example.org>"
    source["Date"] = "Tue, 14 Nov 2023 14:13:20 -0800"
    source.set_content("hello")
    source.add_attachment(b"sample", maintype="application", subtype="octet-stream", filename="sample.bin")
    monkeypatch.setattr("channels.email.adapter.get_upload_dir", lambda: str(tmp_path))
    sent = []
    monkeypatch.setattr(ch, "_submit", sent.append)
    async with local(ch, tmp_path) as q:
        await ch.event("8", 51, source.as_bytes())
        msg = await asyncio.wait_for(q.get(), 1)
        assert msg.timestamp == 1700000000
        assert msg.sender.user_id == "user@example.org" and msg.segments[-1].file_name == "sample.bin"
        response = await ch.forward_message(request("email", "user@example.org", "答复", reply=msg.message_id))
        assert response.success and response.message_id == sent[0]["Message-ID"]
        assert sent[0]["References"] == "<1@example.org>" and sent[0]["Subject"] == "Re: 项目进度"
        assert not (await ch.forward_message(request("email", "a@b.org\r\nCc: c@a.org", "oops"))).success
