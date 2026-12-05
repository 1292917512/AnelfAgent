"""用真实 SQLite、受控 HTTP 和入站队列驱动频道协议测试。"""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx

from agent.channel.channel_types import ChannelStatus
from agent.channel.schemas import AdapterChannel, AdapterMessage, ChannelUser, SendRequest, SendSegment
from channels._shared.inbox import ChannelInbox
from channels._shared.service_channel import ServiceChannel


def request(channel: str, room: str, text: str, reply: str | None = None, **extra: Any) -> SendRequest:
    return SendRequest(
        adapter_key=channel,
        channel=AdapterChannel(channel_id=room),
        segments=[SendSegment(content=text)],
        reply_to=reply,
        extra=extra,
    )


@asynccontextmanager
async def local(
    channel: ServiceChannel,
    root: Path,
    handler: Callable[[httpx.Request], httpx.Response] | None = None,
    *,
    uid: str = "bot",
    name: str = "Bot",
) -> AsyncIterator[asyncio.Queue[AdapterMessage]]:
    def unexpected(req: httpx.Request) -> httpx.Response:
        raise AssertionError(f"未预期的 HTTP 请求 {req.method} {req.url.path}")

    queue: asyncio.Queue[AdapterMessage] = asyncio.Queue()
    channel._self = ChannelUser(platform=channel.channel_id, user_id=uid, user_name=name, is_bot=True)
    channel._status = ChannelStatus.RUNNING
    channel._http = httpx.AsyncClient(transport=httpx.MockTransport(handler or unexpected))
    channel._inbox = await ChannelInbox.open(root / (channel.channel_id + ".sqlite"), queue.put)
    try:
        yield queue
    finally:
        await channel.stop()
