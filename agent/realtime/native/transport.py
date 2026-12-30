"""原生实时 WebSocket 的握手、收发和收尾。消费端直接读有界传输缓冲。

模型可见：可选的三个无参数函数及有限任务回执，不能传入键鼠或截图参数。
Token：默认不声明，启用后增加三个短函数描述与调用结果。
缓存：声明仅随原生连接发送，不修改 Anelf 对话前缀。
"""

from __future__ import annotations

import asyncio
import json
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from typing import Any

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosedOK

from core.log import log

from .base import NativeEvent, NativeFunction

SocketFactory = Callable[..., Awaitable[ClientConnection]]
Message = dict[str, Any]


def desktop_functions() -> list[Message]:
    """仅提供无参数的委派、进度和停止。禁止供应商重写原话或直接派发输入。"""
    return [
        {"name": "anelf_" + name, "description": description,
         "parameters": {"type": "object", "properties": {}}}
        for name, description in (
            ("delegate", "用户明确说桌面任务或桌面口令时，委派本轮用户语音定稿，由 Anelf 检查权限并执行。受理不表示完成。"),
            ("status", "用户询问桌面进度时，查询本通话动作的有限执行事实。"),
            ("stop", "用户明确要求停止时，核实本轮定稿与当前桌面任务的停止状态。"),
        )
    ]


def native_functions(entries: object) -> tuple[NativeFunction, ...]:
    if not isinstance(entries, list):
        return ()
    calls = []
    for entry in entries[:16]:
        if not isinstance(entry, dict) or entry.get("type", "function_call") != "function_call":
            continue
        name, cid = entry.get("name"), entry.get("call_id", entry.get("id"))
        if not isinstance(name, str) or not 1 <= len(name) <= 64 or not isinstance(cid, str) or not 1 <= len(cid) <= 128:
            continue
        args = entry.get("arguments", entry.get("args", {}))
        if isinstance(args, str) and len(args) <= 128:
            try:
                args = json.loads(args)
            except ValueError:
                args = None
        calls.append(NativeFunction(name, cid, args == {}))
    return tuple(calls)


class NativeSocket(ABC):
    """连接由单一事件泵读取。握手失败、连接取消和正常 EOF 都有明确终点。"""

    def __init__(self, ws_factory: SocketFactory | None) -> None:
        self._factory = ws_factory or connect
        self._ws: ClientConnection | None = None
        self.desktop_tools = False
        self._input_turn = 0

    def bind_input(self, turn_id: int) -> None:
        self._input_turn = turn_id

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
