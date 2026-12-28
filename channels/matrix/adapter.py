"""Matrix Client-Server API 的房间、私聊和线程。

模型在动态会话中看到已加入房间的明文、媒体与已核验来源的变更；加密房间通过本机 Matrix 设备解密。
入站文本、引用和附件贡献动态 token；同步游标和出站事务由频道保存。
稳定前缀不变。
"""

import asyncio
import json
import mimetypes
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit
from uuid import uuid4

import httpx
from nio.exceptions import EncryptionError

from agent.channel.base import ChannelMetadata
from agent.channel.channel_types import ChannelCapability as Cap
from agent.channel.channel_types import _err, _ok
from agent.channel.schemas import AdapterMessage, ChannelUser, MessageSegment, SegmentType, SendRequest
from agent.channel.tool_bridge import channel_tool
from channels._shared.attachments import download
from channels._shared.incoming import incoming, media_kind
from channels._shared.messaging import Part
from channels._shared.receiver import ReceivingChannel
from core.log import log

from .config import MatrixConfig
from .crypto import MatrixCrypto


def path(value: str) -> str:
    return quote(value, safe="")


class MatrixChannel(ReceivingChannel[MatrixConfig]):
    channel_id, display_name, display_order = "matrix", "Matrix", 32
    metadata = ChannelMetadata(
        name="Matrix",
        description="Homeserver 上已加入房间的消息、加密设备和线程",
        homepage="https://spec.matrix.org/latest/client-server-api/",
    )
    _Configs = MatrixConfig
    capabilities = {
        Cap.SEND_TEXT,
        Cap.SEND_PHOTO,
        Cap.SEND_VIDEO,
        Cap.SEND_AUDIO,
        Cap.SEND_FILE,
        Cap.REPLY_TO,
        Cap.DELETE_MESSAGE,
    }
    reconnect_fields = ("homeserver", "access_token", "encryption", "trusted_devices", "proxy_mode")
    file_limit = 50 * 1024 * 1024

    def __init__(self) -> None:
        self.crypto: MatrixCrypto | None = None
        super().__init__()

    async def disconnect_events(self) -> None:
        try:
            await super().disconnect_events()
        finally:
            if self.crypto:
                await self.crypto.close()
                self.crypto = None

    @property
    def api(self) -> str:
        return self.config.homeserver.rstrip("/") + "/_matrix"

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": "Bearer " + self.config.access_token}

    async def identify(self) -> ChannelUser:
        u = urlsplit(self.config.homeserver)
        if u.scheme != "https" and not (u.scheme == "http" and u.hostname in ("localhost", "127.0.0.1", "::1")):
            raise ValueError("Matrix 服务需要 HTTPS 或本机地址")
        if not u.hostname or u.username or u.query or u.fragment or not self.config.access_token:
            raise ValueError("请配置 homeserver 和访问令牌")
        res = await self.http.get(self.api + "/client/v3/account/whoami", headers=self.headers)
        res.raise_for_status()
        uid = str(res.json()["user_id"])
        if self.config.encryption:
            device = res.json().get("device_id")
            if not device:
                raise ValueError("端到端加密需要独立 Matrix 设备的访问令牌")
            self.crypto = MatrixCrypto(self.config, uid, device)
        return ChannelUser(platform=self.channel_id, user_id=uid, user_name=uid, is_bot=True)

    def account_key(self, user: ChannelUser) -> str:
        return self.api + "/" + user.user_id

    def is_known_group(self, target_id: str) -> bool:
        return target_id.startswith("!")

    def _allowed(self, room: str) -> bool:
        allow = {s.strip() for s in self.config.allowed_rooms.split(",") if s.strip()}
        return room.startswith("!") and (not allow or room in allow)

    async def receive(self) -> None:
        since = await self.inbox.target("sync")
        first = True
        await self.inbox.db.execute(
            "CREATE TABLE IF NOT EXISTS matrix_ciphertext (id TEXT PRIMARY KEY,room TEXT NOT NULL,body TEXT NOT NULL)"
        )
        while True:
            params: dict[str, str] = {"timeout": "25000" if since else "0"}
            if since:
                params["since"] = since
            else:
                params["filter"] = json.dumps({"room": {"timeline": {"limit": 0}}})
            if first and self.crypto:
                params["full_state"] = "true"
            response = await self.http.get(
                self.api + "/client/v3/sync", headers=self.headers, params=params, timeout=40
            )
            response.raise_for_status()
            data = response.json()
            decrypted = await self.crypto.sync(data) if self.crypto else {}
            for entry in (data.get("account_data") or {}).get("events", []):
                if entry.get("type") == "m.direct":
                    await self.inbox.remember("direct", json.dumps(entry.get("content") or {}))
            directs = json.loads(await self.inbox.target("direct") or "{}")
            for room, info in (data.get("rooms") or {}).get("join", {}).items():
                if not self._allowed(room) or not since:
                    continue
                timeline = info.get("timeline") or {}
                if timeline.get("limited") and timeline.get("prev_batch"):
                    await self._gap(room, timeline["prev_batch"], since, directs)
                for event in timeline.get("events", []):
                    await self.event(room, decrypted.get(event.get("event_id", ""), event), directs)
            if self.crypto:
                await self._retry_keys(directs)
            first = False
            since = str(data["next_batch"])
            await self.inbox.remember("sync", since)
            self.connected()

    async def _gap(self, room: str, start: str, end: str, directs: dict[str, list[str]]) -> None:
        pages: list[list[dict[str, Any]]] = []
        seen = set()
        while start and start != end and start not in seen:
            seen.add(start)
            res = await self.http.get(
                self.api + "/client/v3/rooms/" + path(room) + "/messages",
                headers=self.headers,
                params={"dir": "b", "from": start, "to": end, "limit": "100"},
            )
            res.raise_for_status()
            page = res.json()
            pages.append(page["chunk"])
            start = page.get("end", "")
        for chunk in reversed(pages):
            for event in reversed(chunk):
                await self.event(room, event, directs)

    async def _retry_keys(self, directs: dict[str, list[str]]) -> None:
        if not self.crypto:
            return
        async with self.inbox.db.execute("SELECT id,room,body FROM matrix_ciphertext ORDER BY rowid") as cur:
            async for mid, room, body in cur:
                decoded = self.crypto.decrypt(room, json.loads(body))
                if decoded:
                    await self.event(room, decoded, directs)
                    await self.inbox.db.execute("DELETE FROM matrix_ciphertext WHERE id=?", (mid,))

    async def _original(
        self, room: str, target: str, directs: dict[str, list[str]],
    ) -> tuple[str, bool, str, str] | None:
        """同房间原话的发言人、私聊归属、线程和引用。缺少本地线索时由平台核实。"""
        saved = await self.inbox.transient(f"original/{room}/{target}")
        if saved:
            author, private, session, reply = json.loads(saved)
            return author, private, session, reply
        response = await self.http.get(
            self.api + "/client/v3/rooms/" + path(room) + "/event/" + path(target), headers=self.headers,
        )
        if response.status_code in (403, 404):
            return None
        response.raise_for_status()
        event = response.json()
        if (event.get("room_id") != room or event.get("event_id") != target
                or event.get("type") != "m.room.message" or not event.get("sender")):
            return None
        return _origin(room, event["sender"], event.get("content") or {}, directs)

    async def event(self, room: str, evt: dict[str, Any], directs: dict[str, list[str]]) -> None:
        if evt.get("type") == "m.room.encrypted":
            if self.crypto and evt.get("event_id"):
                await self.inbox.db.execute(
                    "INSERT OR IGNORE INTO matrix_ciphertext VALUES (?,?,?)", (evt["event_id"], room, json.dumps(evt))
                )
            return
        content = evt.get("content") or {}
        if not isinstance(content, dict):
            return
        relation = content.get("m.relates_to") or {}
        uid, mid = str(evt.get("sender") or ""), str(evt.get("event_id") or "")
        me = (await self.get_self_info()).user_id
        if (evt.get("type") not in ("m.room.message", "m.room.redaction")
                or uid == me or not uid or not mid or not isinstance(relation, dict)):
            return
        deleted = evt.get("type") == "m.room.redaction"
        edited = relation.get("rel_type") == "m.replace"
        if deleted or edited:
            target = (evt.get("redacts") or content.get("redacts")) if deleted else relation.get("event_id")
            if not isinstance(target, str) or not target or target == mid:
                return
            origin = await self._original(room, target, directs)
            if not origin:
                return
            author, private, session, reply = origin
            if not deleted and uid != author:
                return
            content = {"body": "消息已撤回"} if deleted else content.get("m.new_content")
            if not isinstance(content, dict):
                return
        else:
            target = mid
            author, private, session, reply = _origin(room, uid, content, directs)
        if private:
            await self.inbox.remember("dm/" + author, room)
        media = []
        mime = (content.get("info") or {}).get("mimetype", "")
        body = str(content.get("body") or "")
        file = content.get("file") or {}
        mxc = str(file.get("url") or content.get("url") or "")
        if mxc.startswith("mxc://"):
            if file:
                await self.inbox.remember_once("media/" + mid, json.dumps(file), time.time() + 7 * 86400)
            media.append(
                MessageSegment(
                    type=media_kind(mime),
                    file_id=mxc,
                    mime_type=mime,
                    file_name=content.get("filename") or body or "attachment",
                )
            )
        if not body and not media:
            return
        mentioned = me in (content.get("m.mentions") or {}).get("user_ids", [])
        msg = incoming(
            self.channel_id, room=author if private else room, user=author if private else uid,
            mid=target, text=body, group=not private, mentioned=mentioned, media=media,
            require_mention=self.config.require_mention, percent=self.config.unmentioned_trigger_percent,
            session=session, reply=reply, timestamp=float(evt["origin_server_ts"]) / 1000,
        )
        if not private:
            msg.addressed_by = "mention" if mentioned else "thread" if session else ""
        if deleted or edited:
            msg.mark_revision("recall" if deleted else "edit", mid)
        else:
            await self.inbox.remember_once(
                f"original/{room}/{mid}", json.dumps([author, private, session, reply]), time.time() + 7 * 86400,
            )
        await self.accept(msg, room + "/" + mid)

    async def deliver_inbound(self, msg: AdapterMessage) -> None:
        for seg in msg.segments:
            if not seg.file_id.startswith("mxc://"):
                continue
            uri = urlsplit(seg.file_id)
            if not uri.netloc or not uri.path or "/" in uri.path[1:]:
                continue
            res = self.api + "/client/v1/media/download/" + path(uri.netloc) + "/" + path(uri.path[1:])
            try:
                local = Path(
                    await download(self.http, res, channel=self.channel_id, name=seg.file_name, headers=self.headers)
                )
                keys = await self.inbox.transient("media/" + (msg.revision.event_id if msg.revision else msg.message_id))
                if keys:
                    try:
                        await asyncio.to_thread(MatrixCrypto.open_attachment, local, json.loads(keys))
                    except Exception:
                        local.unlink(missing_ok=True)
                        raise
                seg.file_path = str(local)
            except (OSError, ValueError, KeyError, EncryptionError, httpx.HTTPError) as exc:
                log(f"Matrix 附件保留元数据: {type(exc).__name__}", "DEBUG", tag="通道")
        await self.on_message(msg)

    async def _room(self, address: str, session: str = "") -> str:
        if address.startswith("@"):
            room = session[5:] if session.startswith("room:") else await self.inbox.target("dm/" + address)
            directs = json.loads(await self.inbox.target("direct") or "{}")
            if not room or room not in directs.get(address, []):
                raise ValueError("未找到该用户的已验证私聊房间")
        else:
            room = address
        if not self._allowed(room):
            raise ValueError("Matrix 房间未获允许")
        return room

    async def post(self, request: SendRequest, part: Part) -> str:
        session = str(request.extra.get("session_id") or "")
        room = await self._room(request.channel.channel_id, session)
        base = self.api + "/client/v3/rooms/" + path(room)
        check = await self.http.get(base + "/state/m.room.encryption/", headers=self.headers)
        observed = await self.inbox.target("encrypted/" + room)
        if check.is_success:
            await self.inbox.remember("encrypted/" + room, "1")
        if observed and check.status_code == 404:
            raise ValueError("已知加密房间的服务端加密状态不一致")
        encrypted = check.is_success
        if encrypted and (
            not self.crypto or not self.crypto.client.rooms.get(room) or not self.crypto.client.rooms[room].encrypted
        ):
            raise ValueError("加密房间需要已同步的本机设备，禁止明文发送")
        if not encrypted and (check.status_code != 404 or check.json().get("errcode") != "M_NOT_FOUND"):
            check.raise_for_status()
            raise ValueError("无法确认房间加密状态")
        data: dict[str, Any] = {"msgtype": "m.text", "body": part.text}
        if part.file:
            mime = part.mime or mimetypes.guess_type(part.file.name)[0] or "application/octet-stream"
            blob = await asyncio.to_thread(part.file.read_bytes)
            keys = None
            if encrypted:
                blob, keys = await MatrixCrypto.attachment(blob)
            upload = await self.http.post(
                self.api + "/media/v3/upload",
                headers={**self.headers, "Content-Type": "application/octet-stream" if encrypted else mime},
                params={} if encrypted else {"filename": part.file.name},
                content=blob,
            )
            upload.raise_for_status()
            kind = {
                SegmentType.IMAGE: "m.image",
                SegmentType.VIDEO: "m.video",
                SegmentType.AUDIO: "m.audio",
                SegmentType.VOICE: "m.audio",
            }.get(part.kind, "m.file")
            data = {
                "msgtype": kind,
                "body": part.text or part.file.name,
                "filename": part.file.name,
                "url": upload.json()["content_uri"],
                "info": {"mimetype": mime, "size": part.file.stat().st_size},
            }
            if keys:
                data["file"] = {**keys, "url": data.pop("url")}
        relation: dict[str, Any] = {}
        if request.reply_to:
            relation["m.in_reply_to"] = {"event_id": request.reply_to}
        if session.startswith("thread:"):
            relation.update(
                {
                    "rel_type": "m.thread",
                    "event_id": session[7:],
                    "m.in_reply_to": {"event_id": request.reply_to or session[7:]},
                }
            )
        if relation:
            data["m.relates_to"] = relation
        txn = uuid4().hex
        if encrypted and self.crypto:
            return await self.crypto.send(room, data, txn, self.config.allow_unverified_devices)
        for attempt in range(2):
            try:
                res = await self.http.put(base + "/send/m.room.message/" + txn, headers=self.headers, json=data)
                res.raise_for_status()
                return str(res.json()["event_id"])
            except httpx.TransportError:
                if attempt:
                    raise
        raise RuntimeError("Matrix 未返回事件 ID")

    @channel_tool(sensitive=True)
    async def delete_message(self, chat_id: str, message_id: str) -> str:
        """撤回当前房间中有权限撤回的事件。"""
        try:
            room = await self._room(chat_id)
            res = await self.http.put(
                self.api + "/client/v3/rooms/" + path(room) + "/redact/" + path(message_id) + "/" + uuid4().hex,
                headers=self.headers,
                json={},
            )
            res.raise_for_status()
            return _ok({"message_id": res.json()["event_id"]})
        except Exception as exc:
            return _err(str(exc))


CHANNEL_CLASS = MatrixChannel


def _origin(
    room: str, sender: str, content: dict[str, Any], directs: dict[str, list[str]],
) -> tuple[str, bool, str, str]:
    relation = content.get("m.relates_to") or {}
    root = relation.get("event_id", "") if relation.get("rel_type") == "m.thread" else ""
    private = room in directs.get(sender, [])
    session = "thread:" + root if root else ("room:" + room if private else "")
    return sender, private, session, (relation.get("m.in_reply_to") or {}).get("event_id", "")
