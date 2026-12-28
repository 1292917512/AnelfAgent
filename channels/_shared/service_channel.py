"""外部消息服务共用的生命周期、本地收件箱与可选 HTTP 客户端。"""

from __future__ import annotations

import asyncio
import hashlib
from abc import abstractmethod
from functools import partial
from pathlib import Path
from typing import Any, ClassVar, Literal, TypeVar

import httpx
from fastapi import HTTPException, Request
from pydantic import Field

from agent.channel import async_network_client
from agent.channel.base import BaseChannel, ChannelConfig
from agent.channel.channel_types import ChannelStatus
from agent.channel.group_trigger import GroupMentionConfig
from agent.channel.receipts import DeliveryWatch, ReceiptState
from agent.channel.schemas import (
    AdapterMessage,
    ChannelInfo,
    ChannelType,
    ChannelUser,
    HealthStatus,
    SendRequest,
    SendResponse,
)
from channels._shared.inbox import ChannelInbox
from channels._shared.messaging import Part, PartSender, parts, send_parts
from channels._shared.state import channel_data_dir


class ServiceConfig(ChannelConfig):
    enabled: bool = Field(default=False, description="启用频道")


class NativeGroupConfig(ServiceConfig, GroupMentionConfig):
    require_mention: bool = Field(default=True, description="群聊按 @ 或未提及触发概率唤醒")


class HttpServiceConfig(ServiceConfig):
    proxy_mode: Literal["system", "direct", "proxy"] = Field(default="system", description="平台 API 的网络策略")


class HttpChatConfig(HttpServiceConfig, GroupMentionConfig):
    require_mention: bool = Field(default=True, description="群聊按 @ 或未提及触发概率唤醒")


C = TypeVar("C", bound=ServiceConfig)


async def body_bytes(request: Request, limit: int = 2 * 1024 * 1024) -> bytes:
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > limit:
            raise HTTPException(413, "回调内容过大")
        data.extend(chunk)
    return bytes(data)


class ServiceChannel(BaseChannel[C]):
    """平台实现登录、事件解析和每段发送；账号切换后使用独立的收件箱。"""

    reconnect_fields: ClassVar[tuple[str, ...]] = ("proxy_mode",)
    text_limit: ClassVar[int] = 4000
    file_limit: ClassVar[int] = 0

    def __init__(self) -> None:
        self._http: httpx.AsyncClient | None = None
        self._inbox: ChannelInbox | None = None
        self._self: ChannelUser | None = None
        self._active: C | None = None
        self._life = asyncio.Lock()
        super().__init__()

    @property
    def http(self) -> httpx.AsyncClient:
        if self._http is None:
            raise RuntimeError("频道 HTTP 客户端未运行")
        return self._http

    @property
    def inbox(self) -> ChannelInbox:
        if self._inbox is None:
            raise RuntimeError("频道收件箱未运行")
        return self._inbox

    @abstractmethod
    async def identify(self) -> ChannelUser: ...

    async def connect_events(self) -> None:
        """有独立接收传输的频道在此建立连接。"""

    async def disconnect_events(self) -> None:
        """在关闭收件箱和 HTTP 连接前停止接收。"""

    async def deliver_inbound(self, msg: AdapterMessage) -> None:
        await self.on_message(msg)

    def account_key(self, user: ChannelUser) -> str:
        return user.user_id

    async def start(self) -> None:
        async with self._life:
            if self._active is not None:
                return
            self._status = ChannelStatus.STARTING
            try:
                self._active = self.config
                if isinstance(self.config, HttpServiceConfig):
                    self._http = async_network_client(proxy_mode=self.config.proxy_mode, timeout=20)
                self._self = await self.identify()
                key = self.account_key(self._self)
                if not key:
                    raise ValueError("缺少平台账号标识")
                database = hashlib.sha256(key.encode()).hexdigest() + ".sqlite3"
                self._inbox = await ChannelInbox.open(
                    Path(channel_data_dir(self.channel_id)) / database, self.deliver_inbound
                )
                await self.connect_events()
                self._status = ChannelStatus.RUNNING
            except (Exception, asyncio.CancelledError):
                await self._close()
                self._status = ChannelStatus.ERROR
                raise

    async def _close(self) -> None:
        try:
            await self.disconnect_events()
        finally:
            try:
                if self._inbox:
                    await self._inbox.close()
            finally:
                try:
                    if self._http:
                        await self._http.aclose()
                finally:
                    self._inbox = self._http = self._self = self._active = None

    async def stop(self) -> None:
        async with self._life:
            self._status = ChannelStatus.STOPPED
            await self._close()

    def _on_config_changed(self, key: str, value: Any) -> None:
        super()._on_config_changed(key, value)
        if self._active and any(getattr(self._active, k) != getattr(self.config, k) for k in self.reconnect_fields):
            self._status = ChannelStatus.ERROR

    async def accept(self, msg: AdapterMessage, key: str = "") -> bool:
        if self.status not in (ChannelStatus.RUNNING, ChannelStatus.STARTING, ChannelStatus.RECONNECTING):
            raise RuntimeError("频道未就绪")
        return await self.inbox.put(key or f"{msg.channel.channel_id}/{msg.message_id}", msg)

    def plan(self, request: SendRequest) -> list[Part]:
        return parts(request, self.text_limit, self.file_limit)

    async def post(self, request: SendRequest, part: Part) -> str | SendResponse | None:
        """逐条发送的平台实现此方法；原子发送整封邮件或任务的平台覆盖 forward_message。"""
        raise NotImplementedError

    async def prepare_sender(self, request: SendRequest) -> PartSender:
        """分段前只解析一次目标。需要远端查证的频道返回绑定了目标的提交函数。"""
        return partial(self.post, request)

    async def track_delivery(self, watch: DeliveryWatch) -> ReceiptState | None:
        return await self.inbox.receipts.track(watch)

    async def forward_message(self, request: SendRequest) -> SendResponse:
        try:
            if self.status != ChannelStatus.RUNNING:
                raise RuntimeError("频道尚未就绪")
            inbox = self._inbox
            plan = self.plan(request)
            submit = await self.prepare_sender(request)
        except httpx.HTTPError as exc:
            reason = f"HTTP {exc.response.status_code}" if isinstance(exc, httpx.HTTPStatusError) else type(exc).__name__
            return SendResponse(success=False, outcome="failed", error=f"发送前检查失败: {reason}")
        except Exception as exc:
            return SendResponse(success=False, outcome="failed", error=f"发送前检查失败: {exc}")

        async def send_current(part: Part) -> str | SendResponse | None:
            if self.status != ChannelStatus.RUNNING or self._inbox is not inbox:
                raise RuntimeError("频道连接已切换，未提交后续内容")
            return await submit(part)

        return await send_parts(plan, send_current)

    async def get_self_info(self) -> ChannelUser:
        if self._self is None:
            raise RuntimeError("平台账号尚未就绪")
        return self._self

    def is_known_group(self, target_id: str) -> bool:
        return False

    async def get_channel_info(self, channel_id: str) -> ChannelInfo:
        return ChannelInfo(
            channel_id=channel_id,
            channel_name=channel_id,
            channel_type=ChannelType.GROUP if self.is_known_group(channel_id) else ChannelType.PRIVATE,
        )

    async def health_check(self) -> HealthStatus:
        status = await self.transport_health()
        # 启停时只报告连接状态。查询期间由同一个生命周期锁保护 SQLite 连接。
        if self._life.locked() or self._inbox is None:
            return status
        async with self._life:
            progress = await self.inbox.progress()
        status.inbox = progress
        if progress.pending:
            status.detail += (f" · 待处理 {progress.pending}，处理中 {progress.processing}，"
                              f"重试 {progress.retrying}，最早等待 {progress.oldest_seconds}s")
            if progress.retrying:
                status.detail += f"（最多 {progress.max_attempts} 次，{progress.last_error}）"
        if progress.awaiting_receipt:
            status.detail += f" · 等待平台回执 {progress.awaiting_receipt}"
        if not progress.running:
            status.healthy = False
            status.last_error = "频道收件箱已停止"
        return status

    async def retry_inbound(self) -> int:
        """人工提前触发接收重试，仍经正常的队列和历史去重。"""
        async with self._life:
            if self.status != ChannelStatus.RUNNING:
                raise RuntimeError("频道未运行")
            return await self.inbox.retry_failed()

    async def transport_health(self) -> HealthStatus:
        return HealthStatus(
            healthy=self.status == ChannelStatus.RUNNING and self._inbox is not None and self._self is not None,
            detail=self.status.value,
        )
