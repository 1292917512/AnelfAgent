"""企业微信智能机器人长连接。每条连接独占回执表，断线后不重发结果不明的请求。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import uuid4

import aiohttp

from agent.channel import resolve_network_route
from core.log import log

from .config import WeComBotConfig

_URL = "wss://openws.work.weixin.qq.com"
_HEARTBEAT = 30.0
_ACK_TIMEOUT = 10.0
Frame = dict[str, Any]


def _request_id(frame: Frame) -> str:
    headers = frame.get("headers")
    value = headers.get("req_id") if isinstance(headers, dict) else None
    return value if isinstance(value, str) else ""


def _check_ack(cmd: str, frame: Frame) -> Frame:
    code = frame.get("errcode")
    if type(code) is not int:
        raise RuntimeError("企业微信未返回有效的回执状态")
    if code:
        hint = "，请核对 Bot ID、Secret 和长连接模式" if cmd == "aibot_subscribe" else ""
        raise RuntimeError(f"企业微信 {cmd} 被拒绝（错误码 {code}）{hint}")
    body = frame.get("body")
    return body if isinstance(body, dict) else {}


class BotSocket:
    """单一读取协程按 req_id 分派回执，心跳和消息发送共用同一条已认证连接。"""

    def __init__(self) -> None:
        self._session: aiohttp.ClientSession | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._pending: dict[str, asyncio.Future[Frame | None]] = {}
        self._write = asyncio.Lock()
        self._slots = asyncio.Semaphore(8)
        self._bot_id = ""

    @property
    def online(self) -> bool:
        return bool(self._bot_id) and self._ws is not None and not self._ws.closed

    async def _open(self, config: WeComBotConfig) -> aiohttp.ClientWebSocketResponse:
        """仅在认证前的建连失败时按项目路由换路，证书错误直接终止。"""
        route = resolve_network_route(_URL, config.proxy_mode)
        for index, proxy in enumerate(route.proxies):
            connector = None
            if proxy and proxy.startswith(("socks5://", "socks5h://")):
                from aiohttp_socks import ProxyConnector

                connector = ProxyConnector.from_url(proxy.replace("socks5h://", "socks5://", 1), rdns=True)
                proxy = None
            self._session = aiohttp.ClientSession(trust_env=False, connector=connector)
            fallback = index + 1 < len(route.proxies)
            try:
                async with asyncio.timeout(route.connect_timeout if fallback else None):
                    return await self._session.ws_connect(_URL, proxy=proxy, max_msg_size=2 * 1024 * 1024)
            except aiohttp.ClientSSLError:
                raise
            except (TimeoutError, aiohttp.ClientConnectionError):
                if not fallback:
                    raise
                await self._session.close()
        raise ConnectionError("企业微信没有可用的网络路由")

    async def connect(self, config: WeComBotConfig) -> None:
        """订阅回执成功后才向频道公开可用连接。"""
        try:
            async with asyncio.timeout(12):
                ws = self._ws = await self._open(config)
                rid = uuid4().hex
                await ws.send_json(
                    {
                        "cmd": "aibot_subscribe",
                        "headers": {"req_id": rid},
                        "body": {"bot_id": config.bot_id.strip(), "secret": config.secret.strip()},
                    }
                )
                ack = await ws.receive_json()
                if not isinstance(ack, dict) or _request_id(ack) != rid:
                    raise RuntimeError("企业微信订阅回执与请求不匹配")
                _check_ack("aibot_subscribe", ack)
                self._bot_id = config.bot_id.strip()
        except BaseException:
            await self.close()
            raise

    async def request(self, cmd: str, body: Frame | None = None, *, req_id: str = "") -> Frame:
        """仅匹配的成功回执算受理，不把请求号当作平台消息 ID。"""
        rid = req_id or uuid4().hex
        frame: Frame = {"cmd": cmd, "headers": {"req_id": rid}}
        if body is not None:
            frame["body"] = body
        try:
            async with asyncio.timeout(_ACK_TIMEOUT), self._slots:
                ws = self._ws
                if ws is None or not self.online:
                    raise ConnectionError("企业微信连接已关闭")
                if rid in self._pending:
                    raise RuntimeError("企业微信同一请求仍在等待回执")
                future: asyncio.Future[Frame | None] = asyncio.get_running_loop().create_future()
                self._pending[rid] = future
                try:
                    async with self._write:
                        await ws.send_json(frame)
                    ack = await future
                    if ack is None:
                        raise ConnectionError("企业微信长连接断开，发送结果未确认")
                    return _check_ack(cmd, ack)
                finally:
                    self._pending.pop(rid, None)
        except TimeoutError:
            raise TimeoutError(f"企业微信 {cmd} 等待回执超时，结果未确认") from None

    async def _heartbeat(self) -> None:
        while True:
            await asyncio.sleep(_HEARTBEAT)
            await self.request("ping")

    async def run(self, receive: Callable[[str, Frame], Awaitable[None]]) -> bool:
        """仅当平台明确通知其他连接接管时返回 True。"""
        ws = self._ws
        if ws is None:
            raise RuntimeError("企业微信未订阅")
        async with asyncio.TaskGroup() as tasks:
            heartbeat = tasks.create_task(self._heartbeat(), name="wecombot-heartbeat")
            try:
                async for packet in ws:
                    if packet.type != aiohttp.WSMsgType.TEXT:
                        continue
                    try:
                        frame = json.loads(packet.data)
                    except ValueError:
                        log("企业微信忽略无效的 JSON 帧", "WARNING", tag="通道")
                        continue
                    if not isinstance(frame, dict) or not (rid := _request_id(frame)):
                        continue
                    cmd, body = frame.get("cmd"), frame.get("body")
                    if cmd == "aibot_msg_callback":
                        if isinstance(body, dict):
                            await receive(rid, body)
                    elif cmd == "aibot_event_callback":
                        if not isinstance(body, dict) or body.get("aibotid") != self._bot_id:
                            continue
                        event = body.get("event")
                        if isinstance(event, dict) and event.get("eventtype") == "disconnected_event":
                            return True
                    elif "errcode" in frame:
                        future = self._pending.get(rid)
                        if future is not None and not future.done():
                            future.set_result(frame)
            finally:
                heartbeat.cancel()
        return False

    async def close(self) -> None:
        ws, self._ws = self._ws, None
        session, self._session = self._session, None
        for future in self._pending.values():
            if not future.done():
                future.set_result(None)
        try:
            if ws is not None:
                async with asyncio.timeout(3):
                    await ws.close()
        except (TimeoutError, aiohttp.ClientError, OSError) as exc:
            log(f"企业微信关闭连接异常 ({type(exc).__name__})", "DEBUG", tag="通道")
        finally:
            if session is not None:
                await session.close()
