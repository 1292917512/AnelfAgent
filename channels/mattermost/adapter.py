"""Mattermost WebSocket 入站和 REST v4 收发。

模型接收私聊、频道和原帖线程中的文字及附件，按本地策略唤醒。
事件序号、网络重连和已处理标识均在模型外，无固定 token 增量。
消息进入动态会话历史，稳定前缀不变。
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from functools import partial
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import aiohttp
import httpx

from agent.channel import get_proxy_url
from agent.channel.base import ChannelMetadata
from agent.channel.channel_types import ChannelCapability as Cap
from agent.channel.channel_types import ChannelStatus, _err, _ok
from agent.channel.schemas import (
    AdapterMessage,
    ChannelInfo,
    ChannelType,
    ChannelUser,
    MessageSegment,
    SendRequest,
    SendResponse,
)
from agent.channel.tool_bridge import channel_tool
from channels._shared.attachments import download
from channels._shared.incoming import incoming, media_kind
from channels._shared.messaging import Part, PartSender, UnconfirmedDelivery, receipt_id
from channels._shared.service_channel import ServiceChannel
from channels._shared.threads import requested_thread
from core.log import log

from .config import MattermostConfig

_ID = re.compile(r"[a-z0-9]{26}")


def mid(value: str) -> str:
    if not _ID.fullmatch(value):
        raise ValueError("无效的 Mattermost ID")
    return value


class MattermostChannel(ServiceChannel[MattermostConfig]):
    channel_id, display_name, display_order = "mattermost", "Mattermost", 28
    capabilities = {
        Cap.SEND_TEXT,
        Cap.SEND_PHOTO,
        Cap.SEND_FILE,
        Cap.SEND_VIDEO,
        Cap.SEND_AUDIO,
        Cap.EDIT_MESSAGE,
        Cap.DELETE_MESSAGE,
        Cap.REPLY_TO,
        Cap.MESSAGE_REACTION,
    }
    metadata = ChannelMetadata(
        name="Mattermost", description="自托管实例的私聊、频道与线程", homepage="https://docs.mattermost.com/api"
    )
    _Configs = MattermostConfig
    file_limit = 100 * 1024 * 1024
    reconnect_fields = ("server_url", "bot_token", "proxy_mode")

    def __init__(self) -> None:
        self._base = ""
        self._watch: asyncio.Task[None] | None = None
        self._ready = asyncio.Event()
        super().__init__()

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": "Bearer " + self.config.bot_token}

    async def identify(self) -> ChannelUser:
        url = urlsplit(self.config.server_url)
        if (
            url.scheme not in ("http", "https")
            or not url.hostname
            or url.username
            or url.password
            or url.fragment
            or url.query
            or not self.config.bot_token
        ):
            raise ValueError("请设置 Mattermost 实例地址与机器人令牌")
        self._base = self.config.server_url.rstrip("/") + "/api/v4"
        result = await self.http.get(self._base + "/users/me", headers=self.headers)
        result.raise_for_status()
        who = result.json()
        return ChannelUser(
            platform=self.channel_id, user_id=mid(who["id"]), user_name=who["username"], is_bot=bool(who.get("is_bot"))
        )

    def account_key(self, user: ChannelUser) -> str:
        return self._base + "/" + user.user_id

    async def connect_events(self) -> None:
        self._ready.clear()
        self._watch = asyncio.create_task(self._listen(), name="mattermost-gateway")
        async with asyncio.timeout(30):
            await self._ready.wait()

    async def disconnect_events(self) -> None:
        if self._watch:
            self._watch.cancel()
            await asyncio.gather(self._watch, return_exceptions=True)
            self._watch = None
        self._ready.clear()

    async def _listen(self) -> None:
        addr = urlsplit(self._base + "/websocket")
        ws_url = urlunsplit(("wss" if addr.scheme == "https" else "ws", addr.netloc, addr.path, "", ""))
        cursor = json.loads(await self.inbox.target("ws-cursor") or "{}")
        delay = 1
        async with aiohttp.ClientSession(trust_env=False) as session:
            while True:
                try:
                    params = (
                        {"connection_id": str(cursor["id"]), "sequence_number": str(cursor["seq"])}
                        if cursor.get("id")
                        else {}
                    )
                    async with session.ws_connect(
                        ws_url,
                        headers=self.headers,
                        params=params,
                        heartbeat=30,
                        proxy=get_proxy_url(ws_url, self.config.proxy_mode),
                    ) as ws:
                        if cursor.get("id"):
                            self._ready.set()
                            if self.status != ChannelStatus.ERROR:
                                self._status = ChannelStatus.RUNNING
                        async for frame in ws:
                            if frame.type != aiohttp.WSMsgType.TEXT:
                                continue
                            data = frame.json()
                            if data.get("event") == "hello":
                                identity = (data.get("data") or {}).get("connection_id", "")
                                if cursor.get("seen") and (not identity or identity != cursor.get("id")):
                                    await self._backfill(int(cursor["seen"]) - 60000)
                                cursor["id"] = identity
                                cursor["seq"] = data.get("seq", 0)
                                self._ready.set()
                                if self.status != ChannelStatus.ERROR:
                                    self._status = ChannelStatus.RUNNING
                                delay = 1
                            if (
                                cursor.get("id")
                                and isinstance(data.get("seq"), int)
                                and data["seq"] != cursor.get("seq", data["seq"])
                            ):
                                cursor.pop("id", None)
                                await self.inbox.remember("ws-cursor", json.dumps(cursor))
                                raise ConnectionError("Mattermost 网关序号不连续")
                            if data.get("event") == "posted":
                                await self.event(data.get("data") or {})
                            if isinstance(data.get("seq"), int):
                                cursor["seen"] = int(time.time() * 1000)
                                cursor["seq"] = data["seq"] + 1
                                await self.inbox.remember("ws-cursor", json.dumps(cursor))
                except aiohttp.WSServerHandshakeError as exc:
                    if exc.status == 400 and cursor:
                        cursor.pop("id", None)
                        await self.inbox.remember("ws-cursor", json.dumps(cursor))
                    log(f"Mattermost 握手状态 {exc.status}", "DEBUG", tag="通道")
                except Exception as exc:
                    log(f"Mattermost 连接恢复: {type(exc).__name__}", "WARNING", tag="通道")
                self._ready.clear()
                if self.status != ChannelStatus.ERROR:
                    self._status = ChannelStatus.RECONNECTING
                await asyncio.sleep(delay)
                delay = min(30, delay * 2)

    async def _backfill(self, since: int) -> None:
        user = (await self.get_self_info()).user_id
        listing = await self.http.get(self._base + "/users/" + mid(user) + "/channels", headers=self.headers)
        listing.raise_for_status()
        for room in listing.json():
            if room.get("delete_at") or room.get("last_post_at", 0) < since:
                continue
            cid = mid(room["id"])
            if (room["type"] == "D" and not self.config.allow_dms) or (room["type"] != "D" and not self._allows(cid)):
                continue
            recovered: list[dict[str, Any]] = []
            before = ""
            while True:
                params = {"per_page": "100"}
                if before:
                    params["before"] = before
                reply = await self.http.get(
                    self._base + "/channels/" + cid + "/posts", headers=self.headers, params=params
                )
                reply.raise_for_status()
                page = reply.json()
                ordered = [page["posts"][key] for key in page["order"]]
                recovered.extend(post for post in ordered if post["create_at"] >= since and not post.get("delete_at"))
                if len(ordered) < 100 or ordered[-1]["create_at"] < since or ordered[-1]["id"] == before:
                    break
                before = ordered[-1]["id"]
            for post in reversed(recovered):
                await self.event(
                    {"post": post, "channel_type": room["type"], "channel_display_name": room.get("display_name", "")}
                )

    def is_known_group(self, target_id: str) -> bool:
        return target_id.startswith("channel.")

    def _allows(self, room: str) -> bool:
        allow = {s.strip() for s in self.config.allowed_channels.split(",") if s.strip()}
        return not allow or room in allow

    async def event(self, data: dict[str, Any]) -> None:
        post = json.loads(data["post"]) if isinstance(data.get("post"), str) else data.get("post") or {}
        me = await self.get_self_info()
        if (
            post.get("type")
            or post.get("user_id") == me.user_id
            or (post.get("props") or {}).get("from_webhook") in ("true", True)
        ):
            return
        group = data.get("channel_type") != "D"
        room, user = mid(post["channel_id"]), mid(post["user_id"])
        if (group and not self._allows(room)) or (not group and not self.config.allow_dms):
            return
        text = str(post.get("message") or "")
        mentions = data.get("mentions") or []
        if isinstance(mentions, str):
            mentions = json.loads(mentions)
        media = [
            MessageSegment(type=media_kind(""), file_id=mid(fid), file_name=fid) for fid in post.get("file_ids") or []
        ]
        if not text and not media:
            return
        root = str(post.get("root_id") or "")
        await self.accept(
            incoming(
                self.channel_id,
                room="channel." + room if group else user,
                user=user,
                mid=mid(post["id"]),
                text=text,
                group=group,
                media=media,
                username=data.get("sender_name", ""),
                room_name=data.get("channel_display_name", ""),
                mentioned=me.user_id in mentions
                or bool(re.search(r"(?<!\w)@" + re.escape(me.user_name) + r"(?![\w.-])", text, re.I)),
                require_mention=self.config.require_mention,
                percent=self.config.unmentioned_trigger_percent,
                session="thread:" + root if root else "",
                reply=root,
                timestamp=float(post["create_at"]) / 1000,
            )
        )

    async def deliver_inbound(self, msg: AdapterMessage) -> None:
        for seg in msg.segments:
            if not seg.file_id:
                continue
            url = self._base + "/files/" + mid(seg.file_id)
            try:
                info = await self.http.get(url + "/info", headers=self.headers)
                info.raise_for_status()
                detail = info.json()
                seg.file_name, seg.mime_type, seg.file_size = detail["name"], detail["mime_type"], detail["size"]
                seg.type = media_kind(seg.mime_type)
                seg.file_path = await download(
                    self.http, url, channel=self.channel_id, name=seg.file_name, headers=self.headers
                )
            except (httpx.HTTPError, OSError, ValueError) as exc:
                log(f"Mattermost 附件保留元数据: {type(exc).__name__}", "DEBUG", tag="通道")
        await self.on_message(msg)

    async def _room(self, address: str) -> str:
        if self.is_known_group(address):
            room = mid(address.removeprefix("channel."))
            if not self._allows(room):
                raise ValueError("Mattermost 频道未获允许")
            return room
        if not self.config.allow_dms:
            raise ValueError("Mattermost 私聊已关闭")
        result = await self.http.post(
            self._base + "/channels/direct",
            headers=self.headers,
            json=[(await self.get_self_info()).user_id, mid(address)],
        )
        result.raise_for_status()
        return mid(result.json()["id"])

    async def prepare_sender(self, request: SendRequest) -> PartSender:
        thread = requested_thread(request)
        room = await self._room(request.channel.channel_id)
        root = ""
        if key := request.reply_to or thread:
            parent = await self._post_in_room(room, key)
            root = mid(parent.get("root_id") or parent["id"])
            if thread and thread != root:
                raise ValueError("引用与目标 Mattermost 线程不一致")
        return partial(self._post, room, root)

    async def _post(self, room: str, root: str, part: Part) -> SendResponse:
        data: dict[str, Any] = {"channel_id": room, "message": part.text}
        if root:
            data["root_id"] = root
        if part.file:
            with part.file.open("rb") as file:
                res = await self.http.post(
                    self._base + "/files",
                    params={"channel_id": room},
                    headers=self.headers,
                    files={"files": (part.file.name, file, part.mime or "application/octet-stream")},
                )
            res.raise_for_status()
            data["file_ids"] = [res.json()["file_infos"][0]["id"]]
        resp = await self.http.post(self._base + "/posts", json=data, headers=self.headers)
        key = receipt_id(resp)
        if not _ID.fullmatch(key):
            raise UnconfirmedDelivery("Mattermost 回执中的消息 ID 无效")
        return SendResponse(success=True, message_id=key, submitted_reply_to=root or None)

    async def _post_in_room(self, room: str, key: str) -> dict[str, Any]:
        res = await self.http.get(self._base + "/posts/" + mid(key), headers=self.headers)
        res.raise_for_status()
        post = res.json()
        if post.get("id") != key or post["channel_id"] != room:
            raise ValueError("消息不属于目标会话")
        return post

    async def _change(self, chat_id: str, key: str, text: str | None) -> str:
        try:
            room = await self._room(chat_id)
            post = await self._post_in_room(room, key)
            if post.get("user_id") != (await self.get_self_info()).user_id:
                raise ValueError("只能修改本机器人的消息")
            endpoint = self._base + "/posts/" + key
            res = (
                await self.http.delete(endpoint, headers=self.headers)
                if text is None
                else await self.http.put(endpoint + "/patch", json={"message": text}, headers=self.headers)
            )
            res.raise_for_status()
            return _ok({"message_id": key})
        except Exception as exc:
            return _err(str(exc))

    @channel_tool()
    async def edit_message(self, chat_id: str, message_id: str, text: str) -> str:
        """编辑本机器人的帖子。"""
        return await self._change(chat_id, message_id, text)

    @channel_tool(sensitive=True)
    async def delete_message(self, chat_id: str, message_id: str) -> str:
        """删除本机器人的帖子。"""
        return await self._change(chat_id, message_id, None)

    async def set_message_reaction(
        self, chat_id: str, message_id: str, emoji: str = "thumbsup", on: bool = True
    ) -> bool:
        try:
            await self._post_in_room(await self._room(chat_id), message_id)
            uid = (await self.get_self_info()).user_id
            name = "thumbsup" if emoji == "👍" else emoji.strip(":")
            if not re.fullmatch(r"[A-Za-z0-9_+-]+", name):
                raise ValueError("需要 Mattermost 表情名称")
            resp = (
                await self.http.post(
                    self._base + "/reactions",
                    headers=self.headers,
                    json={"user_id": uid, "post_id": message_id, "emoji_name": name},
                )
                if on
                else await self.http.delete(
                    f"{self._base}/users/{uid}/posts/{message_id}/reactions/{name}", headers=self.headers
                )
            )
            resp.raise_for_status()
            return True
        except Exception as exc:
            log(f"Mattermost 表情失败: {type(exc).__name__}", "DEBUG", tag="通道")
            return False

    async def get_channel_info(self, channel_id: str) -> ChannelInfo:
        resp = await self.http.get(self._base + "/channels/" + await self._room(channel_id), headers=self.headers)
        resp.raise_for_status()
        data = resp.json()
        return ChannelInfo(
            channel_id=channel_id,
            channel_name=data.get("display_name") or data["name"],
            channel_type=ChannelType.PRIVATE if data["type"] == "D" else ChannelType.GROUP,
        )


CHANNEL_CLASS = MattermostChannel
