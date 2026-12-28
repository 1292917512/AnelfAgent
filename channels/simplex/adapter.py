"""连接 SimpleX 官方本地 CLI 的 JSON WebSocket API。

模型看到联系人、群成员发来的文字、引用与可用附件。
会话内容增加动态 token，CLI 命令、关联 ID 和本地数据库身份在频道内处理。
稳定前缀不变。
"""

import asyncio
import json
import mimetypes
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import aiohttp

from agent.channel.base import ChannelMetadata
from agent.channel.channel_types import ChannelCapability as Cap
from agent.channel.media import MAX_DOWNLOAD_SIZE
from agent.channel.schemas import ChannelUser, MessageSegment, SendRequest, SendResponse
from channels._shared.inbox import EVENT_TTL
from channels._shared.incoming import incoming, media_kind, platform_time
from channels._shared.messaging import Part, UnconfirmedDelivery
from channels._shared.receiver import ReceivingChannel

from .config import SimplexConfig


def chat_ref(address: str) -> str:
    if not re.fullmatch(r"[@#][1-9][0-9]*", address):
        raise ValueError("SimpleX 地址需要 @联系人ID 或 #群ID")
    return address


class SimplexChannel(ReceivingChannel[SimplexConfig]):
    channel_id, display_name, display_order = "simplex", "SimpleX Chat", 36
    _Configs = SimplexConfig
    metadata = ChannelMetadata(
        name="SimpleX Chat", description="官方 CLI 的联系人、群和文件", homepage="https://simplex.chat/docs/cli.html"
    )
    capabilities = {Cap.SEND_TEXT, Cap.SEND_FILE, Cap.REPLY_TO}
    reconnect_fields = ("endpoint", "profile_id", "files_dir")
    file_limit = MAX_DOWNLOAD_SIZE

    def __init__(self) -> None:
        self._socket: aiohttp.ClientWebSocketResponse | None = None
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        super().__init__()

    async def identify(self) -> ChannelUser:
        uri = urlsplit(self.config.endpoint)
        if (
            uri.scheme not in ("ws", "wss")
            or uri.hostname not in ("localhost", "127.0.0.1", "::1")
            or uri.username
            or uri.query
            or uri.fragment
        ):
            raise ValueError("SimpleX CLI 的无认证接口需要本机 WebSocket 地址")
        if self.config.files_dir and not Path(self.config.files_dir).is_dir():
            raise ValueError("SimpleX 接收目录不存在")
        return ChannelUser(
            platform=self.channel_id, user_id=str(self.config.profile_id), user_name="SimpleX Bot", is_bot=True
        )

    def account_key(self, user: ChannelUser) -> str:
        return self.config.endpoint + "/" + user.user_id

    def is_known_group(self, target_id: str) -> bool:
        return target_id.startswith("#")

    async def command(self, cmd: str) -> dict[str, Any]:
        ws = self._socket
        if ws is None or ws.closed:
            raise ConnectionError("SimpleX CLI 未连接")
        key = uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self._pending[key] = future
        try:
            await ws.send_json({"corrId": key, "cmd": cmd})
            obj = await asyncio.wait_for(future, 20)
            if obj.get("type") == "chatCmdError":
                raise RuntimeError("SimpleX CLI 拒绝命令")
            return obj
        finally:
            self._pending.pop(key, None)

    async def receive(self) -> None:
        async with aiohttp.ClientSession(trust_env=False) as http:
            async with http.ws_connect(self.config.endpoint, heartbeat=25) as ws:
                self._socket = ws
                try:
                    hello = uuid4().hex
                    await ws.send_json({"corrId": hello, "cmd": "/user"})
                    startup: list[dict[str, Any]] = []
                    catchup = ""
                    previous = await self.inbox.target("last-item")
                    cursor = int((previous or "0").partition(".")[0])
                    live_max = 0
                    async for frame in ws:
                        if frame.type != aiohttp.WSMsgType.TEXT:
                            continue
                        obj = frame.json()
                        corr = obj.get("corrId")
                        response = obj.get("resp") or {}
                        if corr == hello:
                            user = response.get("user") or {}
                            if response.get("type") != "activeUser" or user.get("userId") != self.config.profile_id:
                                raise ValueError("SimpleX 活跃账号与频道绑定不匹配")
                            self._self = ChannelUser(
                                platform=self.channel_id,
                                user_id=str(user["userId"]),
                                user_name=user["localDisplayName"],
                                is_bot=True,
                            )
                            hello = ""
                            catchup = uuid4().hex
                            await ws.send_json(
                                {
                                    "corrId": catchup,
                                    "cmd": f"/_get items after={cursor} count=100"
                                    if previous
                                    else "/_get items count=1",
                                }
                            )
                            self.connected()
                            for event in startup:
                                live_max = max(live_max, await self.event(event))
                            startup.clear()
                        elif catchup and corr == catchup:
                            if (
                                response.get("type") != "chatItems"
                                or (response.get("user") or {}).get("userId") != self.config.profile_id
                            ):
                                raise ValueError("SimpleX 未返回本账号的历史游标")
                            items = sorted(response.get("chatItems", []), key=self.item_id)
                            for item in items:
                                if previous and self.item_id(item) > cursor:
                                    await self._item(item, completed=False)
                                cursor = max(cursor, self.item_id(item))
                            await self.inbox.remember_latest("last-item", cursor)
                            if previous and len(items) >= 100:
                                catchup = uuid4().hex
                                await ws.send_json({"corrId": catchup, "cmd": f"/_get items after={cursor} count=100"})
                            else:
                                catchup = ""
                                await self.inbox.remember_latest("last-item", max(cursor, live_max))
                        elif corr:
                            future = self._pending.get(corr)
                            if future and not future.done():
                                future.set_result(response)
                        elif hello:
                            if len(startup) >= 200:
                                raise RuntimeError("SimpleX 身份握手超时")
                            startup.append(response)
                        else:
                            latest = await self.event(response)
                            if catchup:
                                live_max = max(live_max, latest)
                            elif latest:
                                await self.inbox.remember_latest("last-item", latest)
                finally:
                    self._socket = None
                    for future in self._pending.values():
                        if not future.done():
                            future.set_exception(ConnectionError("SimpleX 连接已中断，发送状态未知"))

    @staticmethod
    def item_id(wrapped: dict[str, Any]) -> int:
        return int(((wrapped.get("chatItem") or {}).get("meta") or {}).get("itemId") or 0)

    async def event(self, obj: dict[str, Any]) -> int:
        if (obj.get("user") or {}).get("userId") != self.config.profile_id:
            return 0
        if obj.get("type") == "rcvFileDescrReady":
            wrapped = obj.get("chatItem") or {}
            file = (wrapped.get("chatItem") or {}).get("file") or {}
            fid = str(file.get("fileId") or "")
            if (
                self.config.files_dir
                and self._socket
                and fid.isdecimal()
                and 0 < int(file.get("fileSize") or 0) <= MAX_DOWNLOAD_SIZE
                and not file.get("fileProhibited")
            ):
                name = "simplex-" + fid + "-" + uuid4().hex
                dest = Path(self.config.files_dir).resolve() / name
                if not any(c in str(dest) for c in "\r\n"):
                    await self._socket.send_json({"corrId": uuid4().hex, "cmd": f"/freceive {fid} encrypt=off {dest}"})
            return 0
        if obj.get("type") == "newChatItems":
            items = obj.get("chatItems", [])
        elif obj.get("type") in ("newChatItem", "rcvFileComplete"):
            items = [obj.get("chatItem") or {}]
        else:
            return 0
        for wrapped in items:
            await self._item(wrapped, completed=obj.get("type") == "rcvFileComplete")
        return max((self.item_id(item) for item in items), default=0) if obj.get("type") != "rcvFileComplete" else 0

    async def _item(self, obj: dict[str, Any], *, completed: bool) -> None:
        info, item = obj.get("chatInfo") or {}, obj.get("chatItem") or {}
        kind, content, meta = info.get("type"), item.get("content") or {}, item.get("meta") or {}
        direction = item.get("chatDir") or {}
        if (
            kind not in ("group", "direct")
            or direction.get("type") not in ("groupRcv", "directRcv")
            or content.get("type") != "rcvMsgContent"
        ):
            return
        group = kind == "group"
        party = (direction.get("groupMember") if group else info.get("contact")) or {}
        uid = str(party.get("memberId" if group else "contactId") or "")
        if not uid:
            return
        room = "#" + str((info.get("groupInfo") or {}).get("groupId")) if group else "@" + uid
        chat_ref(room)
        username = party.get("localDisplayName") or (party.get("memberProfile" if group else "profile") or {}).get(
            "displayName", ""
        )
        if not meta.get("itemId"):
            return
        mid = str(meta["itemId"])
        key = room + "/" + mid
        media = []
        details = item.get("file") or {}
        if completed and not details:
            return
        if details:
            name = str(details.get("fileName") or "attachment")
            mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
            seg = MessageSegment(
                type=media_kind(mime),
                file_name=name,
                file_id=str(details.get("fileId") or ""),
                mime_type=mime,
                file_size=int(details.get("fileSize") or 0),
            )
            source = details.get("fileSource") or {}
            if self.config.files_dir and source.get("filePath") and not source.get("cryptoArgs"):
                root = Path(self.config.files_dir).resolve()
                file = (root / source["filePath"]).resolve()
                if file.is_relative_to(root) and file.is_file():
                    size = file.stat().st_size
                    if 0 < size <= MAX_DOWNLOAD_SIZE and seg.file_size in (0, size):
                        seg.file_path = str(file)
            if not seg.file_path:
                if completed:
                    return
                if seg.file_size > MAX_DOWNLOAD_SIZE:
                    seg.download_status = "too_large"
                elif self.config.files_dir and not details.get("fileProhibited") and not source.get("cryptoArgs"):
                    seg.download_status = "pending"
            media.append(seg)
        text = str((content.get("msgContent") or {}).get("text") or "")
        if not text and not media:
            return
        # 用同一个原生 ID 定位原话，文件完成只追加可用版本，不重复唤醒。
        msg = incoming(
            self.channel_id,
            room=room,
            user=uid if group else room,
            mid=mid,
            username=username,
            text=text,
            group=group,
            mentioned=bool(meta.get("userMention")),
            media=media,
            timestamp=platform_time(meta.get("itemTs")),
            require_mention=self.config.require_mention,
            percent=self.config.unmentioned_trigger_percent,
            reply=str((item.get("quotedItem") or {}).get("itemId") or ""),
        )
        ready = bool(media and media[0].file_path)
        if not completed and await self.accept(msg, key):
            if ready:
                await self.inbox.remember_once("ready/" + key, "1", time.time() + EVENT_TTL)
            return
        # 离线期间完成的文件也可能只在补读时出现。原话已受理时只补文件。
        if ready and not await self.inbox.transient("ready/" + key):
            msg.mark_revision("attachment", mid + ".file")
            await self.accept(msg, key + "/file")

    async def post(self, request: SendRequest, part: Part) -> SendResponse:
        room = chat_ref(request.channel.channel_id)
        obj: dict[str, Any] = {
            "msgContent": {"type": "file" if part.file else "text", "text": part.text},
            "mentions": {},
        }
        if part.file:
            obj["fileSource"] = {"filePath": str(part.file.resolve())}
        if request.reply_to:
            obj["quotedItemId"] = int(request.reply_to.removesuffix(".file"))
        response = await self.command("/_send " + room + " json " + json.dumps([obj], ensure_ascii=False))
        if (
            response.get("type") != "newChatItems"
            or (response.get("user") or {}).get("userId") != self.config.profile_id
        ):
            raise UnconfirmedDelivery("SimpleX 未返回本账号的消息回执")
        try:
            message_id = int(response["chatItems"][0]["chatItem"]["meta"]["itemId"])
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise UnconfirmedDelivery("SimpleX 未返回消息编号") from exc
        return SendResponse(success=True, message_id=str(message_id),
                            submitted_reply_to=str(obj["quotedItemId"]) if request.reply_to else None)


CHANNEL_CLASS = SimplexChannel
