"""AcFun 直播间连接 — 单房间 klink websocket 生命周期。

状态机（对齐看门狗契约：RECONNECTING 为自愈中，不打扰守护）：

    DISCONNECTED → CONNECTING → REGISTERED → CONNECTED（已进房，收发弹幕）
        ↑                |             |            |
        └── 网络异常退避重连 ┘             └─ 换票重进 ┘└─ LIVE_CLOSED/BANNED → CLOSED（慢速重探）

心跳：进房 ack 返回 heartbeatIntervalMs（默认 10s，钳制 3~60s），周期发送
ZtLiveCsHeartbeat（每 5 拍附一次 Basic.KeepAlive）；连续 miss 2 个周期无任何
下行（心跳 ack / push 均算活跃）判连接死亡强制重连。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from enum import Enum
from typing import Any, Awaitable, Callable, Dict, Optional

import aiohttp

from core.async_helper import finish_owned
from core.log import log

from . import signals as live_signals
from .entry import EnterParams, broadcast_key
from .media import LiveMedia
from .protocol import (
    DownstreamPayload,
    KlinkCodec,
    ProtocolError,
    decode_sc_message,
    enter_room_body,
    heartbeat_body,
    parse_cs_cmd_ack,
    parse_enter_room_ack,
    parse_register_response,
    user_exit_body,
)
from .stream import Playback

WS_ENDPOINTS = (
    "wss://klink-newproduct-ws2.kwaizt.com",
    "wss://klink-newproduct-ws3.kwaizt.com",
    "wss://klink-newproduct-ws2.kuaishouzt.com",
    "wss://klink-newproduct-ws3.kuaishouzt.com",
)

_BACKOFF_BASE = 2.0
_BACKOFF_CAP = 120.0
_HEARTBEAT_DEFAULT_MS = 10_000
_HEARTBEAT_MIN_MS = 3_000
_HEARTBEAT_MAX_MS = 60_000


class RoomState(str, Enum):
    """直播间连接状态。"""

    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    RECONNECTING = "reconnecting"
    CLOSED = "closed"          # 主播未开播/已下播，慢速重探
    STOPPED = "stopped"        # 已解除观察或频道停止


@dataclass
class RoomStats:
    """连接诊断计数（acfun_live_status 工具与上下文注入的数据源）。"""

    danmaku: int = 0
    likes: int = 0
    enters: int = 0
    follows: int = 0
    gifts: int = 0
    unknown_signals: int = 0
    reconnects: int = 0
    ticket_rotations: int = 0
    param_refreshes: int = 0
    last_error: str = ""
    last_signal_at: float = 0.0
    connected_since: float = 0.0
    watching: str = ""
    like_total: str = ""
    banana_total: str = ""


EnterParamsFn = Callable[[str], Awaitable[EnterParams | None]]
CredentialsFn = Callable[[], Optional[Dict[str, Any]]]
EventCallback = Callable[[str, "live_signals.LiveEvent"], Awaitable[None]]
StateCallback = Callable[[str, RoomState, str], Awaitable[None]]


class LiveRoomConnection:
    """单个直播间的 klink 连接（独立后台任务，由 LiveSessionManager 驱动）。"""

    def __init__(
        self,
        uid: str,
        *,
        enter_params_fn: EnterParamsFn,
        credentials_fn: CredentialsFn,
        on_event: EventCallback,
        on_state: StateCallback,
        closed_retry_seconds: float = 300.0,
    ) -> None:
        self.uid = str(uid)
        self._enter_params_fn = enter_params_fn
        self._credentials_fn = credentials_fn
        self._event_cb = on_event
        self._state_cb = on_state
        self._closed_retry = max(closed_retry_seconds, 30.0)
        self.state = RoomState.DISCONNECTED
        self.state_detail = ""
        self.stats = RoomStats()
        self._task: Optional[asyncio.Task] = None
        self._session: Optional[aiohttp.ClientSession] = None
        self._ws: Optional[Any] = None
        self._codec: Optional[KlinkCodec] = None
        self._params = EnterParams()
        self.media: LiveMedia | None = None
        self._ticket_index = 0
        self._endpoint_index = 0
        self._heartbeat_interval = _HEARTBEAT_DEFAULT_MS / 1000
        self._heartbeat_seq = 0
        self._last_inbound_at = 0.0
        self._last_heartbeat_sent_at = 0.0
        self._registered = False

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    @property
    def broadcast(self) -> str:
        return broadcast_key(self._params.live_id)

    @property
    def title(self) -> str:
        return self._params.title

    @property
    def user_name(self) -> str:
        return self._params.user_name

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        if self.running:
            return
        self._task = asyncio.create_task(self._run(), name=f"acfun-live-{self.uid}")

    async def stop(self) -> None:
        """停止连接（离开房间 + 关闭 websocket，幂等）。"""
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
        await self._close_media()
        if task is not None:
            await finish_owned(asyncio.gather(task, return_exceptions=True))
        self._set_state(RoomState.STOPPED, "已停止")

    async def refresh_params_now(self) -> None:
        """外部要求立即重连（如 NEW_LIVE_OPENED 后）：标记参数失效，踢醒连接循环。"""
        await self._close_media()
        if self._ws is not None and not self._ws.closed:
            await self._safe_ws_close()
        self._params = EnterParams()

    async def _close_media(self) -> None:
        media, self.media = self.media, None
        if media is not None:
            await finish_owned(asyncio.create_task(media.close()))

    async def _renew_playback(self) -> Playback | None:
        """签名失效时仅换取同一场直播的播放地址，不覆盖弹幕连接的票据。"""
        media = self.media
        params = await self._enter_params_fn(self.uid)
        if media is None or media is not self.media:
            return None
        if params is None or params.live_id != media.live_id:
            await self._safe_ws_close()
            return None
        return params.playback

    async def _bind_media(self, playback: Playback | None) -> None:
        """同场重连保持视觉监视，换场先撤销旧帧。无画面时弹幕独立工作。"""
        if playback is None or not self._params.live_id:
            await self._close_media()
        elif self.media is not None and self.media.live_id == self._params.live_id:
            self.media.playback = playback
        else:
            await self._close_media()
            self.media = LiveMedia(self.uid, self._params.live_id, playback, self._renew_playback)

    # ------------------------------------------------------------------
    # 主循环
    # ------------------------------------------------------------------

    async def _run(self) -> None:
        try:
            await self._reconnect_loop()
        finally:
            await self._close_media()

    async def _reconnect_loop(self) -> None:
        failures = 0
        while True:
            try:
                connected = await self._connect_and_enter()
                if connected:
                    await self._listen()
                # _listen 正常返回 = 连接断开（主播关播/服务端踢出已处理）
            except Exception as exc:
                self.stats.last_error = f"连接异常（{type(exc).__name__}）"
                log(f"AcFun直播: 房间 {self.uid} {self.stats.last_error}", "WARNING", tag="通道")
            finally:
                await finish_owned(asyncio.create_task(self._teardown()))

            if self.state == RoomState.CLOSED:
                # 主播未开播：慢速重探，不计失败
                await asyncio.sleep(self._closed_retry)
                continue

            if self.state == RoomState.CONNECTED:
                failures = 0
            failures += 1
            self.stats.reconnects += 1
            backoff = min(_BACKOFF_BASE * (2 ** min(failures - 1, 6)), _BACKOFF_CAP)
            self._set_state(RoomState.RECONNECTING, f"第 {failures} 次重连，{backoff:.0f}s 后")
            await self._notify_state()
            await asyncio.sleep(backoff)

    async def _connect_and_enter(self) -> bool:
        """取进房参数并发送注册，收到服务端确认后才允许发送房间指令。"""
        self._set_state(RoomState.CONNECTING, "获取进房参数")
        previous = self._params.live_id
        self._params = await self._enter_params_fn(self.uid) or EnterParams()
        if previous != self._params.live_id:
            self.stats.watching = self.stats.like_total = self.stats.banana_total = ""
            self.stats.last_signal_at = 0.0
        if not self._params.live_id:
            await self._close_media()
            self._set_state(RoomState.CLOSED, f"主播未开播 {self.title}".strip())
            await self._notify_state()
            return False
        self._ticket_index = 0

        credentials = self._credentials_fn()
        if not credentials:
            await self._close_media()
            raise RuntimeError("AcFun 登录态不可用，无法建立直播连接")
        await self._bind_media(self._params.playback)
        self._codec = KlinkCodec(
            uid=int(credentials["uid"]),
            did=str(credentials["did"]),
            ssecurity=str(credentials["ssecurity"]),
            service_token=str(credentials["token"]),
        )
        self._registered = False

        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        endpoint = WS_ENDPOINTS[self._endpoint_index % len(WS_ENDPOINTS)]
        self._endpoint_index += 1
        async with asyncio.timeout(15):
            self._ws = await self._session.ws_connect(
                endpoint, origin="https://live.acfun.cn", heartbeat=10.0,
            )

        await self._send(self._codec.register())
        self._set_state(RoomState.CONNECTING, "等待注册确认")
        return True

    async def _listen(self) -> None:
        """读循环：处理下行帧；进房 ack 到达后才算 CONNECTED。"""
        ws = self._ws
        if ws is None:
            raise ConnectionError("直播 websocket 未建立")
        entered = False
        self._last_inbound_at = time.time()
        enter_deadline = time.monotonic() + 30
        while True:
            in_room = entered and self._codec is not None and self._codec.has_session
            if in_room:
                await self._send_heartbeat()
                timeout = max(0.1, self._last_heartbeat_sent_at + self._heartbeat_interval - time.time())
            else:
                timeout = enter_deadline - time.monotonic()
                if timeout <= 0:
                    raise TimeoutError("直播间进房确认超时")
            try:
                msg = await ws.receive(timeout=timeout)
            except asyncio.TimeoutError:
                if in_room and self._is_stale():
                    log(f"AcFun直播: 房间 {self.uid} 心跳超时判死，重连", "WARNING", tag="通道")
                    return
                continue
            if msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR):
                return
            if msg.type != aiohttp.WSMsgType.BINARY or msg.data is None:
                continue
            self._last_inbound_at = time.time()
            codec = self._codec
            if codec is None:
                continue
            try:
                down = codec.decode(bytes(msg.data))
            except ProtocolError:
                if not self._registered:
                    raise
                self.stats.last_error = "下行帧解析失败"
                log(f"AcFun直播: 房间 {self.uid} 下行帧解析失败", "DEBUG", tag="通道")
                continue
            if down.is_error and down.command != "Push.ZtLiveInteractive.Message":
                self.stats.last_error = f"下行错误 code={down.error_code}"
                if not entered:
                    raise ProtocolError(self.stats.last_error)
                continue
            entered = await self._handle_downlink(down, entered) or entered

    # ------------------------------------------------------------------
    # 下行分发
    # ------------------------------------------------------------------

    async def _handle_downlink(self, down: DownstreamPayload, entered: bool) -> bool:
        command = down.command
        if command in ("Basic.Register", "Basic.RegisterAck"):
            if self._registered:
                return entered
            sess_key, instance_id = parse_register_response(down.payload_data)
            if self._codec is None or down.header is None or not sess_key:
                raise ProtocolError("直播注册回执不完整")
            self._codec.adopt_session(sess_key, instance_id, down.header.app_id)
            self._registered = True
            await self._send(self._codec.client_config_get())
            await self._send(self._codec.keepalive())
            await self._send(self._codec.cs_cmd(
                "ZtLiveCsEnterRoom",
                enter_room_body(self._params.enter_room_attach, self._params.is_author),
                self._params.live_id, self._current_ticket,
            ))
            self._set_state(RoomState.CONNECTING, "等待进房确认")
            return entered
        if not self._registered:
            return entered
        if command in ("Global.ZtLiveInteractive.CsCmd", "Global.ZtLiveInteractive.CsCmdAck"):
            return await self._handle_cs_ack(down.payload_data, entered)
        if command == "Push.ZtLiveInteractive.Message":
            if self._codec is not None:
                await self._send(self._codec.push_reply())
            await self._handle_sc_push(down.payload_data)
            return entered
        # KeepAlive / Ping / ClientConfigGet 等 ack：保活流量，无需处理
        return entered

    async def _handle_cs_ack(self, payload: bytes, entered: bool) -> bool:
        ack_type, error_code, _, ack_payload = parse_cs_cmd_ack(payload)
        if ack_type == "ZtLiveCsEnterRoomAck":
            if error_code:
                raise ProtocolError(f"进房失败 code={error_code}")
            self._heartbeat_interval = min(
                max(parse_enter_room_ack(ack_payload) / 1000 or _HEARTBEAT_DEFAULT_MS / 1000,
                    _HEARTBEAT_MIN_MS / 1000),
                _HEARTBEAT_MAX_MS / 1000,
            )
            self._heartbeat_seq = 0
            self._last_heartbeat_sent_at = 0.0
            self.stats.last_error = ""
            self._set_state(RoomState.CONNECTED, self._params.title)
            self.stats.connected_since = time.time()
            await self._notify_state()
            await self._send_heartbeat()
            return True
        if ack_type == "ZtLiveCsHeartbeatAck":
            self._last_inbound_at = time.time()
            return entered
        return entered

    async def _handle_sc_push(self, payload: bytes) -> None:
        try:
            sc_signals = decode_sc_message(payload)
        except ProtocolError as exc:
            self.stats.last_error = str(exc)
            return
        for sc in sc_signals:
            if sc.live_id and self._params.live_id and sc.live_id != self._params.live_id:
                continue
            if sc.message_type == "ZtLiveScTicketInvalid":
                await self._rotate_ticket()
                continue
            for item_payload in sc.payloads:
                event = live_signals.interpret(sc.signal_type, item_payload)
                if event is None:
                    self.stats.unknown_signals += 1
                    continue
                event.ts_ms = event.ts_ms or sc.server_ts_ms
                await self._absorb_event(event)

    async def _absorb_event(self, event: "live_signals.LiveEvent") -> None:
        """事件落计数 + 上抛管理器。"""
        self.stats.last_signal_at = time.time()
        kind = event.kind
        if kind == live_signals.EVT_COMMENT:
            self.stats.danmaku += 1
        elif kind == live_signals.EVT_LIKE:
            self.stats.likes += 1
        elif kind == live_signals.EVT_ENTER:
            self.stats.enters += 1
        elif kind == live_signals.EVT_FOLLOW:
            self.stats.follows += 1
        elif kind in (live_signals.EVT_GIFT, live_signals.EVT_BANANA):
            self.stats.gifts += 1
        elif kind == live_signals.EVT_DISPLAY:
            if event.extra.get("watching"):
                self.stats.watching = str(event.extra["watching"])
            if event.extra.get("likes"):
                self.stats.like_total = str(event.extra["likes"])
            if event.extra.get("banana"):
                self.stats.banana_total = str(event.extra["banana"])
        elif kind == live_signals.EVT_STATUS_CHANGED:
            change = event.extra.get("change")
            if change in ("live_closed", "live_banned"):
                await self._close_media()
                await self._event_cb(self.uid, event)
                self._set_state(RoomState.CLOSED, "主播已下播" if change == "live_closed"
                                else f"直播被封禁: {event.extra.get('reason', '')}")
                await self._notify_state()
                await self._safe_ws_close()
                return
            if change in ("new_live_opened", "live_url_changed"):
                await self._event_cb(self.uid, event)
                self.stats.param_refreshes += 1
                await self.refresh_params_now()  # 立即断开，主循环取新参数重连
                return
        await self._event_cb(self.uid, event)

    async def _rotate_ticket(self) -> None:
        """进房票失效：换下一张票重进（不重建 ws）。"""
        self.stats.ticket_rotations += 1
        if self._ticket_index + 1 < len(self._params.tickets):
            self._ticket_index += 1
        if self._codec is not None:
            await self._send(self._codec.cs_cmd(
                "ZtLiveCsEnterRoom",
                enter_room_body(self._params.enter_room_attach, self._params.is_author,
                                reconnect_count=1),
                self._params.live_id, self._current_ticket,
            ))
            log(f"AcFun直播: 房间 {self.uid} 已换票重进 (ticket#{self._ticket_index})",
                "DEBUG", tag="通道")
        else:
            await self._safe_ws_close()

    # ------------------------------------------------------------------
    # 心跳与工具
    # ------------------------------------------------------------------

    @property
    def _current_ticket(self) -> str:
        tickets = self._params.tickets
        return tickets[self._ticket_index] if tickets else ""

    def _is_stale(self) -> bool:
        """超过 2 个心跳周期无任何下行视为连接死亡。"""
        return time.time() - self._last_inbound_at > self._heartbeat_interval * 2

    async def _send_heartbeat(self) -> None:
        if self._codec is None:
            return
        now = time.time()
        if now - self._last_heartbeat_sent_at < self._heartbeat_interval:
            return
        self._last_heartbeat_sent_at = now
        self._heartbeat_seq += 1
        await self._send(self._codec.cs_cmd(
            "ZtLiveCsHeartbeat", heartbeat_body(int(now * 1000), self._heartbeat_seq),
            self._params.live_id, self._current_ticket,
        ))
        if self._heartbeat_seq % 5 == 0:
            await self._send(self._codec.keepalive())

    async def _send(self, frame: bytes) -> None:
        if self._ws is None or self._ws.closed:
            raise ConnectionError("直播 websocket 已关闭")
        await self._ws.send_bytes(frame)

    async def _safe_ws_close(self) -> None:
        try:
            async with asyncio.timeout(2):
                await self._leave_room()
        except TimeoutError:
            log(f"AcFun直播: 房间 {self.uid} 等待离场确认超时", "DEBUG", tag="通道")

    async def _leave_room(self) -> None:
        if self._ws is not None and not self._ws.closed:
            try:
                if self._registered and self._codec is not None:
                    await self._send(self._codec.cs_cmd(
                        "ZtLiveCsUserExit", user_exit_body(),
                        self._params.live_id, self._current_ticket,
                    ))
                    await self._send(self._codec.unregister())
            except Exception as exc:
                log(f"AcFun直播: 发送离场指令失败 {type(exc).__name__}", "DEBUG", tag="通道")
            try:
                await self._ws.close()
            except Exception as exc:
                log(f"AcFun直播: 关闭直播连接失败 {type(exc).__name__}", "DEBUG", tag="通道")

    async def _teardown(self) -> None:
        await self._safe_ws_close()
        if self._session is not None and not self._session.closed:
            try:
                await self._session.close()
            except Exception as exc:
                log(f"AcFun直播: 关闭直播会话失败 {type(exc).__name__}", "DEBUG", tag="通道")
        self._session = None
        self._ws = None
        self._registered = False
        self._codec = None

    def _set_state(self, state: RoomState, detail: str = "") -> None:
        self.state = state
        self.state_detail = detail

    async def _notify_state(self) -> None:
        await self._state_cb(self.uid, self.state, self.state_detail)
