"""企业微信个人号，使用员工授权的会话记录和文本发送接口。

模型通过标准频道消息看到所选私聊、群聊正文及附件类型和文件名。
仅正文和附件说明增加动态 token，授权说明、通讯录查询与轮询数据不进入模型。
使用平台返回的成员和群会话 ID，消息写入动态会话，不改变稳定前缀。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from agent.channel.base import ChannelMetadata
from agent.channel.channel_types import ChannelCapability, ChannelStatus
from agent.channel.schemas import AdapterMessage, ChannelType, ChannelUser, HealthStatus, SendRequest
from channels._shared.messaging import Part
from core.log import log

from . import protocol
from .cli import CliError, DeliveryUnknown, PermissionDenied
from .config import WeComConfig
from .events import fingerprint, messages
from .login import login
from .protocol import identifiers
from .router import build_router
from .tools import WeComTools


class WeComChannel(WeComTools):
    channel_id, display_name, display_order = "wecom", "企业微信个人号", 21
    metadata = ChannelMetadata(
        name=display_name,
        description="用企业微信扫码授权，以员工本人身份收取指定私聊和群聊、发送文本",
        homepage="https://github.com/WecomTeam/wecom-cli",
    )
    capabilities = {ChannelCapability.SEND_TEXT}
    _Configs = WeComConfig
    text_limit = 2048
    reconnect_fields = ("my_userid", "my_name", "allow_groups", "allowed_groups", "dm_userids")

    def __init__(self) -> None:
        self._reader: asyncio.Task[None] | None = None
        self._sending = asyncio.Lock()
        self._detail = ""
        self._last_success: float | None = None
        self._groups: set[str] = set()
        self._dms: set[str] = set()
        self._cursor_key = ""
        self._since = 0
        self._first = 0
        super().__init__()

    def get_router(self) -> Any:
        return build_router()

    async def identify(self) -> ChannelUser:
        self._detail = ""
        self._last_success = None
        name = self.config.my_name.strip()
        try:
            if login.busy:
                raise PermissionDenied("正在安装或扫码授权，请完成后再启用频道")
            member = await protocol.employee_profile(self.config.my_userid.strip(), name)
            me = member.userid
            self._dms = identifiers(self.config.dm_userids) - {me}
            if self._dms & identifiers(self.config.allowed_groups) and self.config.allow_groups:
                raise CliError("同一 ID 不能同时设为同事和群聊，请核对接收范围")
            await protocol.check_access(self.config.allow_groups, self._dms)
        except CliError as exc:
            self._detail = str(exc)
            raise
        return ChannelUser(platform="wecom", user_id=me, user_name=name or member.name, is_bot=False)

    async def connect_events(self) -> None:
        self._groups = identifiers(self.config.allowed_groups) if self.config.allow_groups else set()
        self._cursor_key = "sync/" + fingerprint(
            str(self.config.allow_groups), *sorted(self._groups), "", *sorted(self._dms)
        )
        now = int(time.time())
        saved = await self.inbox.target(self._cursor_key)
        if saved is None:
            await self.inbox.remember(self._cursor_key + "/first", str(now))
            await self.inbox.remember(self._cursor_key, str(now))
        self._first = int(await self.inbox.target(self._cursor_key + "/first") or now)
        self._since = int(saved or now)
        self._last_success = time.time()
        self._reader = asyncio.create_task(self._poll(), name="wecom-personal-receiver")

    async def disconnect_events(self) -> None:
        task, self._reader = self._reader, None
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        async with self._sending:
            self._groups.clear()
            self._dms.clear()

    async def _poll(self) -> None:
        try:
            while self.status in (ChannelStatus.STARTING, ChannelStatus.RUNNING):
                now = int(time.time())
                if now > self._since:
                    await self.sync(now)
                    self._last_success = time.time()
                if self._since >= now:
                    await asyncio.sleep(self.config.poll_interval_seconds)
        except Exception as exc:
            self._detail = str(exc) if isinstance(exc, CliError) else f"员工消息轮询异常（{type(exc).__name__}）"
            log(self._detail, "WARNING", tag="通道")
            self._status = ChannelStatus.ERROR

    async def sync(self, now: int) -> None:
        """重叠查询覆盖平台入库延迟。整段入箱后再推进进度，失败重查由持久化收件箱去重。"""
        begin = max(self._first, self._since - 30, now - 7 * 86400 + 60)
        end = min(now, begin + 3600)
        if begin >= end:
            return
        rooms: dict[str, str] = dict.fromkeys(sorted(self._dms), "")
        if self.config.allow_groups:
            allowed = identifiers(self.config.allowed_groups)
            for item in await protocol.history(begin, end):
                room = item.get("chat_id")
                if not isinstance(room, str) or not room or room in self._dms:
                    raise CliError("企业微信返回无效或冲突的群会话 ID")
                if not allowed or room in allowed:
                    self._groups.add(room)
                    rooms[room] = item.get("chat_name") or room
        targets = list(rooms.items())
        failure: BaseException | None = None
        for i in range(0, len(targets), 3):
            results = await asyncio.gather(
                *(self._receive_room(room, name, begin, end) for room, name in targets[i : i + 3]),
                return_exceptions=True,
            )
            for result in results:
                if isinstance(result, PermissionDenied):
                    raise result
                if isinstance(result, BaseException):
                    failure = result
        if failure is not None:
            raise failure
        await self.inbox.remember(self._cursor_key, str(end))
        self._since = end

    async def _receive_room(self, room: str, name: str, begin: int, end: int) -> None:
        rows = await protocol.history(begin, end, room)
        me = await self.get_self_info()
        for msg, ambiguous in messages(
            rows,
            room=room,
            room_name=name,
            group=bool(name),
            me=me.user_id,
            display_name=me.user_name,
            config=self.config,
        ):
            if not begin <= msg.timestamp <= end:
                continue
            if ambiguous:
                async with self._sending:
                    key = "out/" + fingerprint(room, msg.content)
                    minute = int(msg.timestamp) // 60
                    sent = await self.inbox.transient(f"{key}/{minute}") or await self.inbox.transient(
                        f"{key}/{minute - 1}"
                    )
                    if sent and -2 <= msg.timestamp - int(sent) <= 60:
                        continue
            await self.accept(msg)

    async def deliver_inbound(self, msg: AdapterMessage) -> None:
        """重启时重新核对积压消息的范围，避免已移除的会话继续投递。"""
        room = msg.channel.channel_id
        if msg.channel.channel_type == ChannelType.GROUP:
            allowed = identifiers(self.config.allowed_groups)
            if not self.config.allow_groups or (allowed and room not in allowed):
                return
        elif room not in self._dms:
            return
        await self.on_message(msg)

    async def post(self, request: SendRequest, part: Part) -> None:
        room = request.channel.channel_id
        if room not in self._dms and room not in self._groups:
            raise CliError("发送目标未加入接收范围，请先选择同事或群聊")
        async with self._sending:
            if self.status != ChannelStatus.RUNNING:
                raise CliError("企业微信个人号已停止")
            now = int(time.time())
            try:
                await protocol.send(room, part.text)
            except (DeliveryUnknown, asyncio.CancelledError):
                await self._remember_echo(room, part.text, now)
                raise
            await self._remember_echo(room, part.text, now)

    async def _remember_echo(self, room: str, text: str, now: int) -> None:
        if room in self._dms:
            key = "out/" + fingerprint(room, text)
            await self.inbox.remember_once(f"{key}/{now // 60}", str(now), now + 7 * 86400)

    def is_known_group(self, target_id: str) -> bool:
        return target_id in self._groups

    def get_status_info(self) -> dict[str, Any]:
        info = super().get_status_info()
        online = self.status == ChannelStatus.RUNNING and self._reader is not None and not self._reader.done()
        info.update(online=online, detail=self._detail or ("已连接企业微信个人号" if online else self.status.value))
        return info

    async def transport_health(self) -> HealthStatus:
        info = self.get_status_info()
        return HealthStatus(
            healthy=info["online"],
            detail=info["detail"],
            last_error=self._detail or None,
            last_success_at=self._last_success,
        )


CHANNEL_CLASS = WeComChannel
