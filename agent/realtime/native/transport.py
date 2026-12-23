"""原生实时 WebSocket 的握手、收发和收尾。消费端直接读有界传输缓冲，不再复制事件队列。"""

from __future__ import annotations

import asyncio
import json
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from typing import Any

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosedOK

from core.log import log

from .base import NativeEvent

SocketFactory = Callable[..., Awaitable[ClientConnection]]
Message = dict[str, Any]


class NativeSocket(ABC):
    """连接由单一事件泵读取。握手失败、连接取消和正常 EOF 都有明确终点。"""

    def __init__(self, ws_factory: SocketFactory | None) -> None:
        self._factory = ws_factory or connect
        self._ws: ClientConnection | None = None

    async def _open(
        self, url: str, setup: Message, *, ready: Callable[[Message], bool],
        headers: dict[str, str] | None = None,
    ) -> None:
        try:
            async with asyncio.timeout(6):
                self._ws = await self._factory(
                    url, additional_headers=headers, proxy=None, close_timeout=1.0,
                )
                await self._send(setup)
                while True:
                    message = await self._receive(self._ws)
                    if ready(message):
                        return
                    if "error" in message or message.get("type") == "error":
                        raise RuntimeError("实时语音服务拒绝了会话配置，请检查模型、音色和凭据")
        except asyncio.CancelledError:
            await self.close()
            raise
        except Exception as exc:
            await self.close()
            # 部分方言的 URL 携带凭据，不把网络异常或远端原文传给日志和客户端。
            raise RuntimeError(f"实时语音握手失败，请检查端点、凭据和模型配置（{type(exc).__name__}）") from None

    async def _send(self, message: Message) -> None:
        if self._ws is None:
            raise RuntimeError("实时语音连接已关闭")
        try:
            async with asyncio.timeout(5):
                await self._ws.send(json.dumps(message))
        except Exception as exc:
            # 收端同时退出，由会话唯一的读端下发关闭通知。
            await self.close()
            raise RuntimeError(f"实时语音发送失败（{type(exc).__name__}）") from None

    @staticmethod
    async def _receive(ws: ClientConnection) -> Message:
        message = json.loads(await ws.recv())
        if not isinstance(message, dict):
            raise ValueError("实时通道消息格式无效")
        return message

    @abstractmethod
    def _dispatch(self, message: Message) -> Iterator[NativeEvent]: ...

    async def events(self) -> AsyncIterator[NativeEvent]:
        ws = self._ws
        if ws is None:
            return
        reason = "实时语音服务已关闭连接"
        try:
            while ws is self._ws:
                message = await self._receive(ws)
                for event in self._dispatch(message):
                    yield event
                    if event.kind == "error":
                        return
        except ConnectionClosedOK:
            log("实时语音服务正常收线", "DEBUG", tag="实时语音")
        except Exception as exc:
            reason = f"实时语音接收失败（{type(exc).__name__}）"
        if ws is self._ws:
            yield NativeEvent(kind="error", message=reason)

    async def update_mode(self, *, manual: bool) -> bool:
        """仅当提供方允许通话途中重新配置断句时覆盖。"""
        return False

    async def close(self) -> None:
        ws, self._ws = self._ws, None
        if ws is not None:
            try:
                async with asyncio.timeout(2):
                    await ws.close()
            except Exception as exc:
                log(f"实时连接关闭异常: {type(exc).__name__}", "DEBUG", tag="实时语音")
