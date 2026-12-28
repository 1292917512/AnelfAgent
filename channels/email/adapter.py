"""使用 IMAPS 只读收件并通过加密 SMTP 提交邮件。

模型在发件人会话看到邮件正文、主题与附件，并按消息引用回复。
只有接收的内容和打开的附件增加 token，邮箱密码和游标留在频道内。
邮件会话进入动态历史，不触碰稳定前缀。
"""

import asyncio
import hashlib
import imaplib
import json
import mimetypes
import re
import smtplib
import ssl
from contextlib import contextmanager
from email import policy
from email.headerregistry import Address
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import make_msgid, parseaddr
from pathlib import Path
from typing import Iterator

from bs4 import BeautifulSoup

from agent.channel.base import ChannelMetadata
from agent.channel.channel_types import ChannelCapability as Cap
from agent.channel.media import MAX_DOWNLOAD_SIZE, get_upload_dir
from agent.channel.reply_policy import ReplyPolicy
from agent.channel.schemas import ChannelUser, MessageSegment, SendRequest, SendResponse
from agent.channel.utils.media import MAX_OUTBOUND_FILE_BYTES, safe_filename
from channels._shared.incoming import incoming, media_kind, platform_time
from channels._shared.receiver import ReceivingChannel

from .config import EmailConfig


def mail_address(value: str) -> str:
    if not value or any(c in value for c in "\r\n,;<>"):
        raise ValueError("需要单一有效邮箱地址")
    address = Address(addr_spec=value)
    if not address.username or not address.domain:
        raise ValueError("邮箱地址不完整")
    return address.addr_spec


class EmailChannel(ReceivingChannel[EmailConfig]):
    reply_policy = ReplyPolicy(reply_to_origin=True)
    channel_id, display_name, display_order = "email", "Email", 33
    capabilities = {Cap.SEND_TEXT, Cap.SEND_PHOTO, Cap.SEND_AUDIO, Cap.SEND_VIDEO, Cap.SEND_FILE, Cap.REPLY_TO}
    metadata = ChannelMetadata(
        name="Email",
        description="IMAPS 收件、加密 SMTP 发件和 MIME 附件",
        homepage="https://www.rfc-editor.org/rfc/rfc9051",
    )
    _Configs = EmailConfig
    text_limit, file_limit = 100000, MAX_OUTBOUND_FILE_BYTES
    reconnect_fields = (
        "address",
        "username",
        "password",
        "imap_host",
        "imap_port",
        "smtp_host",
        "smtp_port",
        "smtp_security",
        "mailbox",
    )

    @contextmanager
    def _imap(self) -> Iterator[imaplib.IMAP4_SSL]:
        c = self.config
        with imaplib.IMAP4_SSL(c.imap_host, c.imap_port, ssl_context=ssl.create_default_context(), timeout=15) as mail:
            mail.login(c.username or c.address, c.password)
            status, _ = mail.select(c.mailbox, readonly=True)
            if status != "OK":
                raise ValueError("无法只读打开配置的邮箱文件夹")
            yield mail

    @contextmanager
    def _smtp(self) -> Iterator[smtplib.SMTP]:
        c = self.config
        tls = ssl.create_default_context()
        connection: smtplib.SMTP
        if c.smtp_security == "tls":
            connection = smtplib.SMTP_SSL(c.smtp_host, c.smtp_port, context=tls, timeout=20)
        else:
            connection = smtplib.SMTP(c.smtp_host, c.smtp_port, timeout=20)
        with connection as smtp:
            if c.smtp_security == "starttls":
                smtp.starttls(context=tls)
            smtp.login(c.username or c.address, c.password)
            yield smtp

    async def identify(self) -> ChannelUser:
        c = self.config
        addr = mail_address(c.address)
        if not c.password or not c.imap_host or not c.smtp_host or not c.mailbox:
            raise ValueError("请配置收发服务器、邮箱账号及应用密码")

        def check() -> None:
            with self._smtp():
                return

        await asyncio.to_thread(check)
        return ChannelUser(platform=self.channel_id, user_id=addr, user_name=addr, is_bot=True)

    def account_key(self, user: ChannelUser) -> str:
        return "/".join((self.config.imap_host, self.config.mailbox, user.user_id))

    def _fetch(self, cursor: str) -> tuple[str, int, list[tuple[int, bytes]]]:
        with self._imap() as mail:
            validity = str(int(mail.response("UIDVALIDITY")[1][0]))
            prior = json.loads(cursor) if cursor else {}
            if prior.get("validity") != validity:
                uidnext = mail.response("UIDNEXT")[1][0]
                if not uidnext:
                    raise ValueError("IMAP 未返回 UIDNEXT")
                return validity, int(uidnext) - 1, []
            last = int(prior["uid"])
            status, ids = mail.uid("SEARCH", "UID", f"{last + 1}:*")
            if status != "OK":
                raise RuntimeError("IMAP UID SEARCH 失败")
            out = []
            for uid in [int(x) for x in ids[0].split() if int(x) > last][:10]:
                status, chunks = mail.uid("FETCH", str(uid), f"(BODY.PEEK[]<0.{MAX_DOWNLOAD_SIZE + 1}>)")
                if status != "OK":
                    raise RuntimeError("IMAP UID FETCH 失败")
                for val in chunks:
                    if isinstance(val, tuple) and isinstance(val[1], bytes):
                        out.append((uid, val[1]))
                        break
                else:
                    # 在 SEARCH 与 FETCH 之间被服务器删除。
                    out.append((uid, b""))
                if out[-1][1]:
                    break
            return validity, last, out

    async def receive(self) -> None:
        while True:
            cursor = await self.inbox.target("cursor") or ""
            validity, last, batch = await asyncio.to_thread(self._fetch, cursor)
            for uid, raw in batch:
                if raw:
                    await self.event(validity, uid, raw)
                last = uid
            await self.inbox.remember("cursor", json.dumps({"validity": validity, "uid": last}))
            self.connected()
            if not batch:
                await asyncio.sleep(self.config.poll_seconds)

    async def event(self, validity: str, uid: int, raw: bytes) -> None:
        msg = BytesParser(policy=policy.default).parsebytes(raw)
        name, addr = parseaddr(str(msg.get("From", "")))
        try:
            sender = mail_address(addr)
        except ValueError:
            return
        allow = {a.strip().lower() for a in self.config.allowed_senders.split(",") if a.strip()}
        if sender.lower() == self.config.address.lower() or (allow and sender.lower() not in allow):
            return
        if str(msg.get("Auto-Submitted", "no")).lower() != "no" or str(msg.get("Return-Path", "")).strip() == "<>":
            return
        mid = str(msg.get("Message-ID") or f"imap-{validity}-{uid}")
        subject = str(msg.get("Subject", ""))
        if len(raw) > MAX_DOWNLOAD_SIZE:
            text = "邮件超过本地接收上限，仅保留主题。"
            media: list[MessageSegment] = []
        else:
            text, media = await asyncio.to_thread(self._content, msg, mid)
        refs = re.findall(r"<[^<>\s]+>", str(msg.get("References", "")) + " " + str(msg.get("In-Reply-To", "")))
        await self.inbox.remember("mail/" + sender + "/" + mid, json.dumps({"subject": subject, "refs": refs[-12:]}))
        await self.accept(
            incoming(
                self.channel_id,
                room=sender,
                user=sender,
                mid=mid,
                username=name,
                timestamp=platform_time(getattr(msg.get("Date"), "datetime", None)),
                text=(subject + "\n" + text).strip(),
                media=media,
                reply=refs[-1] if refs else "",
            ),
            validity + "/" + str(uid),
        )

    def _content(self, msg: EmailMessage, mid: str) -> tuple[str, list[MessageSegment]]:
        body = msg.get_body(preferencelist=("plain", "html"))
        text = str(body.get_content()) if body else ""
        if body and body.get_content_type() == "text/html":
            text = BeautifulSoup(text, "html.parser").get_text("\n", strip=True)
        media = []
        for index, p in enumerate(msg.iter_attachments()):
            blob = p.get_payload(decode=True)
            if not isinstance(blob, bytes) or not blob:
                continue
            name = safe_filename(p.get_filename() or "attachment")
            folder = Path(get_upload_dir()) / self.channel_id
            folder.mkdir(parents=True, exist_ok=True)
            key = hashlib.sha256(mid.encode() + str(index).encode() + blob).hexdigest()
            file = folder / (key + "-" + name[:100])
            file.write_bytes(blob)
            media.append(
                MessageSegment(
                    type=media_kind(p.get_content_type()),
                    file_path=str(file),
                    file_name=name,
                    mime_type=p.get_content_type(),
                )
            )
        return text, media

    async def forward_message(self, request: SendRequest) -> SendResponse:
        try:
            if not (await self.health_check()).healthy:
                raise RuntimeError("邮箱未就绪")
            address = mail_address(request.channel.channel_id)
            parts = self.plan(request)
            if sum(p.file.stat().st_size for p in parts if p.file) > self.file_limit:
                raise ValueError("邮件附件总量过大")
            msg = EmailMessage()
            msg["From"], msg["To"] = self.config.address, address
            msg["Auto-Submitted"] = "auto-replied"
            msg["Message-ID"] = make_msgid(domain=self.config.address.rsplit("@", 1)[1])
            stored = await self.inbox.target("mail/" + address + "/" + request.reply_to) if request.reply_to else None
            meta = json.loads(stored) if stored else {}
            msg["Subject"] = str(request.extra.get("subject") or ("Re: " + meta["subject"] if meta else "AnelfAgent"))
            if stored and request.reply_to and re.fullmatch(r"<[^<>\s]+>", request.reply_to):
                msg["In-Reply-To"] = request.reply_to
                msg["References"] = " ".join([*meta["refs"], request.reply_to])
            msg.set_content("\n".join(p.text for p in parts if p.text))
            for p in parts:
                if p.file:
                    mime = p.mime or mimetypes.guess_type(p.file.name)[0] or "application/octet-stream"
                    major, minor = mime.split("/", 1)
                    msg.add_attachment(
                        await asyncio.to_thread(p.file.read_bytes), maintype=major, subtype=minor, filename=p.file.name
                    )
            await asyncio.to_thread(self._submit, msg)
            mid = str(msg["Message-ID"])
            return SendResponse(success=True, message_id=mid, message_ids=[mid])
        except Exception as exc:
            return SendResponse(success=False, error=str(exc))

    def _submit(self, msg: EmailMessage) -> None:
        with self._smtp() as smtp:
            if smtp.send_message(msg):
                raise RuntimeError("SMTP 拒绝收件人")


CHANNEL_CLASS = EmailChannel
