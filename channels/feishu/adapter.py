"""飞书频道 -- 基于 lark-oapi 的完整适配器。

继承 BaseChannel，声明完整能力集，支持 WebSocket 长连接和 Webhook 两种接入模式。
WebSocket 模式在独立线程中运行 lark.ws.Client，Webhook 模式启动 aiohttp HTTP 服务。
模型在各自的话题历史中看到聊天和附件；每条消息沿用原有动态 token 预算。
话题路由与唤醒决策在入站层完成，不修改提示词稳定前缀。
"""

from __future__ import annotations

import asyncio
import logging
import re
import threading
import time
from collections import OrderedDict
from typing import Any, ClassVar, Dict, Optional, Set

import lark_oapi as lark

from agent.channel.base import BaseChannel, ChannelMetadata
from agent.channel.channel_types import ChannelCapability, ChannelStatus, _ok
from agent.channel.dedup import MessageDedup
from agent.channel.schemas import (
    AdapterMessage,
    ChannelInfo,
    ChannelType,
    ChannelUser,
    ChannelUserRole,
    HealthStatus,
    SendRequest,
    SendResponse,
)
from agent.channel.tool_bridge import channel_tool
from agent.messages import build_entity_scope, build_session_scope_id
from core.log import log
from core.tool_context import request_trace

from .config import FeishuConfig
from .errors import not_ready_json, to_error_json
from .types import FeishuBotInfo
from .users import UserNameCache

_AT_RE = re.compile(r'\[at_uid:([^\]]+)\]')

# 变更后需要重建连接的配置字段（凭证 / 域 / 接入模式）
_RECONNECT_FIELDS = {
    "app_id", "app_secret", "domain",
    "encrypt_key", "verification_token", "connection_mode", "webhook_host", "webhook_port",
}


class FeishuChannel(BaseChannel[FeishuConfig]):
    """飞书频道（支持 WebSocket 长连接 / Webhook 双模式）。"""

    _entity_description = "飞书频道"

    metadata = ChannelMetadata(
        name="Feishu",
        description="基于 lark-oapi 的飞书频道（WebSocket / Webhook 双模式）",
        version="1.0.0",
        author="AnelfAgent",
    )
    _Configs = FeishuConfig

    # forward_message 段分发映射（飞书支持文本/图片/文件，见基类模板方法）
    _SEGMENT_SENDERS: ClassVar[Dict[str, str]] = {
        "text": "send_text",
        "image": "send_photo",
        "audio": "send_audio",
        "video": "send_video",
        "file": "send_file",
    }

    def __init__(self) -> None:
        self._client: Optional[lark.Client] = None
        self._ws_client: Optional[lark.ws.Client] = None
        self._bot_info: FeishuBotInfo = FeishuBotInfo()
        self._thread: Optional[threading.Thread] = None
        self._ready = threading.Event()
        self._stop_event: Optional[asyncio.Event] = None
        self._start_error: str = ""
        self._main_loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread_anchors: OrderedDict[str, tuple[str, str]] = OrderedDict()
        self._message_dedup = MessageDedup(ttl_seconds=None, max_size=2000)
        self._known_chats: OrderedDict[str, Dict[str, Any]] = OrderedDict()
        # 发送者昵称缓存（contact API，权限缺失自动降级）
        self._user_names = UserNameCache()
        # Webhook 模式的 aiohttp runner
        self._webhook_runner: Optional[Any] = None
        # WS 线程的事件循环（stop 时用于远程断开连接）
        self._ws_loop: Optional[asyncio.AbstractEventLoop] = None
        # 凭证热切换的去抖重连定时器
        self._reconnect_timer: Optional[asyncio.TimerHandle] = None
        super().__init__()

    # ------------------------------------------------------------------
    # 属性
    # ------------------------------------------------------------------

    channel_id = "feishu"

    display_name = "飞书"

    display_order = 23

    capabilities: Set[ChannelCapability] = {
            # 发送类
            ChannelCapability.SEND_TEXT,
            ChannelCapability.SEND_PHOTO,
            ChannelCapability.SEND_AUDIO,
            ChannelCapability.SEND_VIDEO,
            ChannelCapability.SEND_FILE,
            # 消息操作
            ChannelCapability.EDIT_MESSAGE,
            ChannelCapability.DELETE_MESSAGE,
            ChannelCapability.FORWARD_MESSAGE,
            ChannelCapability.PIN_MESSAGE,
            ChannelCapability.UNPIN_MESSAGE,
            # 信息查询
            ChannelCapability.GET_CHAT_INFO,
            ChannelCapability.GET_CHAT_MEMBERS,
            ChannelCapability.LIST_KNOWN_CHATS,
            # 互动
            ChannelCapability.MESSAGE_REACTION,
            # 高级
            ChannelCapability.REPLY_TO,
        }

    def get_status_info(self) -> Dict[str, Any]:
        info = super().get_status_info()
        online = self._status == ChannelStatus.RUNNING and bool(self._bot_info.open_id)
        info["online"] = online
        if self._bot_info.app_name:
            info["bot_name"] = self._bot_info.app_name
        if self._bot_info.open_id:
            info["bot_open_id"] = self._bot_info.open_id
        app_id = str(self.config.app_id or "")
        if app_id:
            info["app_id"] = app_id
            info["app_id_tail"] = app_id[-6:] if len(app_id) > 6 else app_id
        info["detail"] = (
            f"{self._bot_info.app_name} 在线" if online
            else ("连接失败" if self._start_error else "未连接")
        )
        if self._start_error:
            info["error"] = self._start_error
        return info

    # ------------------------------------------------------------------
    # 配置热更：凭证变更即自动重连（切换账号无需重启频道/进程）
    # ------------------------------------------------------------------

    def _on_config_changed(self, key: str, value: Any) -> None:
        """配置变更回调：物化后按需触发凭证热切换重连。"""
        super()._on_config_changed(key, value)
        field = key[len(self._config_key_prefix):] if key.startswith(self._config_key_prefix) else key
        if field in _RECONNECT_FIELDS and self._status == ChannelStatus.RUNNING:
            self._schedule_reconnect()

    def _schedule_reconnect(self) -> None:
        """线程安全地调度去抖重连（Web 配置与文件监听两个来源线程共用）。"""
        loop = self._main_loop
        if loop is None or loop.is_closed():
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
        if loop is None or loop.is_closed():
            log("飞书: 凭证变更但无可用事件循环，请手动重启频道使新凭证生效", "WARNING", tag="通道")
            return
        loop.call_soon_threadsafe(self._schedule_reconnect_on_loop, loop)

    def _schedule_reconnect_on_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """主循环上去抖合并（app_id/secret 连续保存只触发一次重连）。"""
        if self._reconnect_timer is not None:
            self._reconnect_timer.cancel()
            self._reconnect_timer = None
        self._reconnect_timer = loop.call_later(1.0, self._reconnect_now)

    def _reconnect_now(self) -> None:
        self._reconnect_timer = None
        if self._status != ChannelStatus.RUNNING:
            return
        log("飞书: 检测到凭证/连接配置变更，自动重连生效", tag="通道")
        asyncio.ensure_future(self._reconnect())

    async def _reconnect(self) -> None:
        """stop → start 完成凭证热切换（失败置 ERROR 并保留新配置待手动重启）。"""
        try:
            await self.stop()
            await self.start()
            log("飞书: 凭证热切换完成", tag="通道")
        except Exception as exc:
            self._status = ChannelStatus.ERROR
            log(f"飞书: 凭证热切换重连失败: {exc}", "ERROR", tag="通道")

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    async def start(self) -> None:
        app_id: str = self.config.app_id
        app_secret: str = self.config.app_secret
        if not app_id or not app_secret:
            log("飞书 App ID / App Secret 未配置，频道无法启动", "WARNING")
            self._status = ChannelStatus.ERROR
            return

        # 恢复持久化的已知会话注册表（scope 归一与群/私分类的事实源；
        # 按 app_id 分域，切换账号不携带旧 app 的 chat_id ↔ open_id 映射）
        from .state import load_known_chats
        self._known_chats.update(load_known_chats(app_id))

        domain_str: str = self.config.domain
        domain = lark.FEISHU_DOMAIN if domain_str == "feishu" else lark.LARK_DOMAIN

        # 创建 API Client
        self._client = lark.Client.builder() \
            .app_id(app_id) \
            .app_secret(app_secret) \
            .domain(domain) \
            .log_level(lark.LogLevel.WARNING) \
            .build()

        # 获取 Bot 身份
        try:
            from .send import get_bot_info
            bot_data = await get_bot_info(self._client)
            self._bot_info = FeishuBotInfo(
                open_id=bot_data.get("open_id", ""),
                app_name=bot_data.get("app_name", ""),
            )
            log(f"飞书 Bot: {self._bot_info.app_name} ({self._bot_info.open_id})")
        except Exception as exc:
            self._start_error = f"获取 Bot 信息失败: {exc}"
            self._status = ChannelStatus.ERROR
            log(f"飞书: {self._start_error}", "ERROR")
            return

        # 记住主事件循环以便 WS 线程回调
        try:
            self._main_loop = asyncio.get_running_loop()
        except RuntimeError:
            self._main_loop = None

        # 选择接入模式
        mode: str = self.config.connection_mode
        if mode == "webhook":
            await self._start_webhook(app_id, app_secret, domain_str)
        else:
            await self._start_websocket(app_id, app_secret, domain)

    async def stop(self) -> None:
        self._status = ChannelStatus.STOPPED
        # 取消未触发的凭证热切换重连
        if self._reconnect_timer is not None:
            self._reconnect_timer.cancel()
            self._reconnect_timer = None
        # 清运行期缓存：昵称缓存含权限缺失闩锁（换 app 后权限面可能不同），
        # 内存已知会话随之失效（start 按 app 分域重载）
        self._user_names = UserNameCache()
        self._known_chats.clear()
        self._thread_anchors.clear()
        # 停止 WebSocket 客户端：先在 WS 线程的 loop 上断开连接，再停 loop 让线程退出
        if self._ws_client:
            client = self._ws_client
            ws_loop = self._ws_loop
            if ws_loop and not ws_loop.is_closed():
                def _request_ws_stop() -> None:
                    client._auto_reconnect = False
                    asyncio.ensure_future(client._disconnect())
                    ws_loop.call_later(0.5, ws_loop.stop)
                try:
                    ws_loop.call_soon_threadsafe(_request_ws_stop)
                except Exception as exc:
                    log(f"飞书: 请求 WS 停止失败 -> {exc}", "DEBUG")
            self._ws_client = None
        # 停止 Webhook 服务
        if self._webhook_runner:
            try:
                await self._webhook_runner.cleanup()
            except Exception as exc:
                log(f"飞书: 清理 Webhook runner 异常 -> {exc}", "DEBUG")
            self._webhook_runner = None
        if self._thread:
            await asyncio.to_thread(self._thread.join, 10)
            if self._thread.is_alive():
                self._status = ChannelStatus.ERROR
                raise RuntimeError("飞书 WebSocket 线程未能在关停期限内退出")
            self._thread = None
        self._client = None
        log("飞书频道已停止")

    # ------------------------------------------------------------------
    # 消息处理器装配（WS / Webhook 共用）
    # ------------------------------------------------------------------

    def _record_known_chat(
        self, chat_id: str, chat_type: str = "", name: str = "", sender_open_id: str = ""
    ) -> None:
        """登记已知会话（LRU + 变更即持久化）。

        p2p 会话记录对端 open_id：规范会话 scope 为
        ``user_feishu:{open_id}#{chat_id}``，scope 归一钩子依赖该映射。
        """
        known = self._known_chats.get(chat_id)
        changed = False
        if known is None:
            known = {"chat_id": chat_id, "name": "", "type": ""}
            self._known_chats[chat_id] = known
            changed = True
        else:
            self._known_chats.move_to_end(chat_id)
        if chat_type and known.get("type") != chat_type:
            known["type"] = chat_type
            changed = True
        if name and known.get("name") != name:
            known["name"] = name
            changed = True
        if chat_type == "p2p" and sender_open_id and known.get("peer_open_id") != sender_open_id:
            known["peer_open_id"] = sender_open_id
            changed = True
        if changed:
            from .state import save_known_chats
            save_known_chats(self._known_chats, str(self.config.app_id or ""))

    def _on_chat_seen(self, chat_id: str, chat_type: str, sender_open_id: str = "") -> None:
        """入站消息时登记已知会话（list_known_chats / scope 归一数据源）。"""
        self._record_known_chat(chat_id, chat_type, sender_open_id=sender_open_id)

    def is_known_group(self, target_id: str) -> bool:
        """目标是否为已知群聊（resolve_channel_type 的重启后兜底判据）。"""
        return self._known_chats.get(target_id, {}).get("type") == "group"

    def conversation_scope_for_target(
        self, target_id: str, channel_type: str
    ) -> Optional[tuple[str, str]]:
        """把发送目标归一到规范会话 scope（与入站消息同键）。

        飞书私聊的发送目标是 chat_id 或对方 open_id，而入站会话 scope 为
        ``user_feishu:{open_id}#{chat_id}``；不做归一时 AI 主动发送的
        assistant 记录会写到 ``user_feishu:{chat_id}``，把同一会话的历史
        撕裂成两个 scope（AI 看不到自己说过什么，反复重发）。
        """
        if channel_type == "group":
            return None
        known = self._known_chats.get(target_id)
        if known is not None and known.get("type") != "group":
            peer = known.get("peer_open_id") or ""
            if peer:
                return "user", build_session_scope_id(self.channel_id, peer, target_id)
            return None
        if target_id.startswith("ou_"):
            for chat_id, info in self._known_chats.items():
                if info.get("peer_open_id") == target_id:
                    return "user", build_session_scope_id(self.channel_id, target_id, chat_id)
        return None

    async def _resolve_name(self, open_id: str) -> str:
        """解析用户昵称（client 未就绪或权限缺失时返回空串）。"""
        if not self._client:
            return ""
        return await self._user_names.get_name(self._client, open_id)

    async def _on_chat_message(self, message: AdapterMessage) -> None:
        if message.session_id.startswith("thread:") and message.message_id:
            self._thread_anchors[message.message_id] = (message.channel.channel_id, message.session_id)
            self._thread_anchors.move_to_end(message.message_id)
            if len(self._thread_anchors) > 2000:
                self._thread_anchors.popitem(last=False)
        await self.on_message(message)

    async def _reply_options(self, chat_id: str, options: dict[str, Any]) -> tuple[str | None, bool]:
        """优先使用已核验的指定原话。重连或缓存淘汰后，从平台确认原话归属。"""
        session = str(options.get("session_id") or "")
        reply_to = str(options.get("reply_to") or "")
        if not session.startswith("thread:"):
            return reply_to or None, bool(options.get("reply_in_thread", self.config.reply_in_thread))
        trace = request_trace()
        scope = build_entity_scope("group", self.channel_id, chat_id, session)
        origin = trace.get("message_id") if trace.get("scope") == scope else None
        thread = (chat_id, session)
        if not reply_to:
            reply_to = origin or next((mid for mid, key in reversed(self._thread_anchors.items()) if key == thread), "")
        if reply_to and (reply_to == origin or self._thread_anchors.get(reply_to) == thread):
            return reply_to, True
        if reply_to and reply_to not in self._thread_anchors and self._client:
            from .send import get_message

            msg = await asyncio.wait_for(get_message(self._client, reply_to), timeout=10)
            if (msg.get("message_id") == reply_to and msg.get("chat_id") == chat_id
                    and msg.get("thread_id") == session.removeprefix("thread:")):
                return reply_to, True
        raise ValueError("未能确认当前飞书话题的回复锚点")

    def _handler_kwargs(self) -> Dict[str, Any]:
        """构造消息处理器的公共参数（昵称解析 / 会话登记 / 下载上限）。"""
        cfg = self.config
        return {
            "client": self._client,
            "bot_open_id": self._bot_info.open_id,
            "config": lambda: self.config,
            "dedup": self._message_dedup,
            "on_message": self._on_chat_message,
            "main_loop": self._main_loop,
            "resolve_name": self._resolve_name if cfg.sender_name_enabled else None,
            "on_chat_seen": self._on_chat_seen,
            "max_download_bytes": int(cfg.max_download_mb) * 1024 * 1024,
        }

    # ------------------------------------------------------------------
    # WebSocket 长连接模式
    # ------------------------------------------------------------------

    @staticmethod
    def _setup_sdk_logger() -> None:
        """将 lark SDK 的内部日志桥接到我们的 log() 系统，以便捕获 WS 连接和事件处理错误。"""
        from lark_oapi.core.log import logger as _sdk_logger

        if any(isinstance(h, _LarkSdkLogHandler) for h in _sdk_logger.handlers):
            return
        handler = _LarkSdkLogHandler()
        handler.setLevel(logging.DEBUG)
        _sdk_logger.addHandler(handler)
        _sdk_logger.setLevel(logging.DEBUG)

    async def _start_websocket(self, app_id: str, app_secret: str, domain: str) -> None:
        """在独立线程中启动 lark.ws.Client 长连接。"""
        from .handlers import build_message_handler

        msg_handler = build_message_handler(**self._handler_kwargs())

        event_handler = lark.EventDispatcherHandler.builder("", "") \
            .register_p2_im_message_receive_v1(msg_handler) \
            .build()

        # 对未注册的事件类型静默处理，避免 SDK 抛 EventException 产生 ERROR 日志。
        # 必须同时挂私有 `_do_without_validation`：WS 传输层（ws/client.py）调用
        # 的是私有方法，公开 do_without_validation 仅 Webhook/外部调用方触达。
        def _wrap_silent_dispatch(attr: str) -> None:
            orig = getattr(event_handler, attr, None)
            if orig is None:
                return

            def _safe_dispatch(payload: bytes) -> object:
                try:
                    return orig(payload)
                except Exception as exc:
                    if "processor not found" in str(exc):
                        log(f"飞书: 忽略未订阅的事件类型 ({exc})", "DEBUG")
                        return None
                    raise

            setattr(event_handler, attr, _safe_dispatch)

        _wrap_silent_dispatch("_do_without_validation")
        _wrap_silent_dispatch("do_without_validation")

        self._ws_client = lark.ws.Client(
            app_id, app_secret,
            event_handler=event_handler, domain=domain,
            log_level=lark.LogLevel.DEBUG,
        )
        # Client.__init__ 会将 SDK logger 级别设为指定 level，必须在其之后调用
        self._setup_sdk_logger()

        self._ready.clear()
        self._status = ChannelStatus.STARTING
        self._start_error = ""
        self._thread = threading.Thread(
            target=self._run_ws_thread, daemon=True, name="feishu-ws",
        )
        self._thread.start()

        if not await asyncio.to_thread(self._ready.wait, 15):
            err = self._start_error or "WebSocket 启动超时"
            await self.stop()
            self._start_error = err
            self._status = ChannelStatus.ERROR
            raise RuntimeError(f"飞书频道启动失败: {err}")

        if self._ws_client is None or self._status == ChannelStatus.STOPPED:
            raise RuntimeError("飞书 WebSocket 启动已中止")
        if self._start_error or self._ws_client._conn is None:
            self._status = ChannelStatus.ERROR
            raise RuntimeError(f"飞书频道启动失败: {self._start_error or '连接未就绪'}")

        self._status = ChannelStatus.RUNNING
        log(f"飞书频道已启动 (WebSocket): {self._bot_info.app_name}")

    def _run_ws_thread(self) -> None:
        """WS 线程入口。

        lark SDK 在模块加载时将当时的事件循环保存为模块级变量 `loop`，
        Client.start() 硬编码使用该变量，导致无法直接在子线程中运行。
        解决方案：创建新 loop 后覆盖 SDK 的模块级变量，并重建 Lock。
        """
        import lark_oapi.ws.client as _lark_ws_module

        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._ws_loop = loop
        previous_loop = _lark_ws_module.loop
        _lark_ws_module.loop = loop  # 重定向 SDK 模块级 loop 到本线程 loop
        if self._ws_client:
            self._ws_client._lock = asyncio.Lock()  # Lock 需绑定当前 loop
        def _check_connection_status() -> None:
            if self._ws_client is None:
                return
            if self._ws_client._conn is not None:
                self._ready.set()
            else:
                loop.call_later(0.1, _check_connection_status)

        try:
            if self._ws_client:
                loop.call_soon(_check_connection_status)
                self._ws_client.start()
                if self._ws_client is not None and self._status != ChannelStatus.STOPPED:
                    # start() 在运行中正常返回 = 连接被 SDK 放弃（stop 路径状态已是 STOPPED）
                    self._start_error = "WebSocket 连接已断开（SDK start() 返回）"
                    self._status = ChannelStatus.ERROR
                log("飞书 WS 线程：start() 正常退出", "DEBUG")
        except Exception as exc:
            if self._status == ChannelStatus.STOPPED:
                log(f"飞书 WS 线程：收到停止请求，退出 ({exc})", "DEBUG")
            else:
                self._start_error = str(exc)
                # WS 线程死亡即频道失能：置 ERROR 让看门狗与健康检查看到真实状态
                self._status = ChannelStatus.ERROR
                log(f"飞书 WebSocket 异常退出: {exc}", "ERROR")
        finally:
            self._ready.set()
            self._ws_loop = None
            if _lark_ws_module.loop is loop:
                _lark_ws_module.loop = previous_loop
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.close()

    # ------------------------------------------------------------------
    # Webhook 模式
    # ------------------------------------------------------------------

    async def _start_webhook(self, app_id: str, app_secret: str, domain_str: str) -> None:
        """启动 aiohttp HTTP 服务监听飞书 Webhook 回调。"""
        from aiohttp import web

        encrypt_key: str = self.config.encrypt_key
        verification_token: str = self.config.verification_token
        host: str = self.config.webhook_host
        port: int = int(self.config.webhook_port)

        if host not in ("127.0.0.1", "localhost", "::1") and not (verification_token or encrypt_key):
            raise RuntimeError(
                f"飞书 Webhook 监听非回环地址 {host} 但未配置 verification_token/encrypt_key，"
                "拒绝启动（任何主机都可注入伪造飞书事件）。"
                "请配置验证 Token / 加密 Key，或将 webhook_host 改为 127.0.0.1"
            )

        from .handlers import build_message_handler

        # webhook 处理器在 aiohttp 请求协程内被同步调用（当前线程已有
        # 运行中的事件循环），缺 main_loop 会 fallback 到 asyncio.run 必炸
        msg_handler = build_message_handler(**self._handler_kwargs())

        event_handler = lark.EventDispatcherHandler.builder(
            encrypt_key, verification_token
        ).register_p2_im_message_receive_v1(msg_handler).build()

        async def _webhook_handler(request: web.Request) -> web.Response:
            body = await request.read()
            headers: Dict[str, str] = {}
            for k, v in request.headers.items():
                headers[k] = v
            http_req = lark.RawRequest()
            http_req.body = body
            http_req.headers = headers
            resp = event_handler.do(http_req)
            return web.Response(
                body=resp.body if hasattr(resp, "body") else b"",
                status=resp.status_code if hasattr(resp, "status_code") else 200,
                content_type="application/json",
            )

        app = web.Application()
        app.router.add_post("/feishu/webhook", _webhook_handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, host, port)
        await site.start()
        self._webhook_runner = runner

        self._status = ChannelStatus.RUNNING
        log(f"飞书频道已启动 (Webhook): {self._bot_info.app_name}, {host}:{port}"
            f"（验证: {'token/encrypt_key' if (verification_token or encrypt_key) else '仅回环'}）")

    # ------------------------------------------------------------------
    # 能力方法
    # ------------------------------------------------------------------

    async def send_text(self, chat_id: str, text: str, **kwargs: Any) -> str:
        """发送文本消息。含 Markdown 语法时自动以富文本渲染（markdown_render 配置可关）。"""
        if not self._client:
            return not_ready_json()
        cfg = self.config
        text = self._convert_at_to_lark(text)
        try:
            from . import send as feishu_send
            reply_to, in_thread = await self._reply_options(chat_id, kwargs)
            result = await feishu_send.send_text(
                self._client, chat_id, text,
                reply_to=reply_to,
                text_limit=int(cfg.text_limit),
                reply_to_mode="all" if in_thread and reply_to else str(kwargs.get("reply_to_mode") or cfg.reply_to_mode),
                render_markdown=bool(kwargs.get("render_markdown", cfg.markdown_render)),
                reply_in_thread=in_thread,
            )
            return _ok(result)
        except Exception as exc:
            log(f"飞书 send_text 失败: {exc}", "ERROR")
            return to_error_json(exc, "发送消息")

    @staticmethod
    def _convert_at_to_lark(text: str) -> str:
        """将 [at_uid:xxx] 转为飞书 <at> 格式。"""
        def _replacer(m: re.Match[str]) -> str:
            uid = m.group(1)
            if uid == "all":
                return '<at user_id="all">全体成员</at>'
            return f'<at user_id="{uid}">{uid}</at>'
        return _AT_RE.sub(_replacer, text)

    async def send_photo(self, chat_id: str, photo: str, caption: str = "", **kwargs: Any) -> str:
        """发送图片。"""
        if not self._client:
            return not_ready_json()
        try:
            from . import send as feishu_send
            reply_to, in_thread = await self._reply_options(chat_id, kwargs)
            result = await feishu_send.send_photo(
                self._client, chat_id, photo,
                caption=caption,
                reply_to=reply_to, reply_in_thread=in_thread,
            )
            return _ok(result)
        except Exception as exc:
            return to_error_json(exc, "发送图片")

    async def send_audio(self, chat_id: str, audio: str, caption: str = "", **kwargs: Any) -> str:
        """发送音频文件。"""
        if not self._client:
            return not_ready_json()
        try:
            from . import send as feishu_send
            reply_to, in_thread = await self._reply_options(chat_id, kwargs)
            result = await feishu_send.send_audio(
                self._client, chat_id, audio,
                caption=caption,
                reply_to=reply_to, reply_in_thread=in_thread,
            )
            return _ok(result)
        except Exception as exc:
            return to_error_json(exc, "发送音频")

    async def send_video(self, chat_id: str, video: str, caption: str = "", **kwargs: Any) -> str:
        """发送视频。"""
        if not self._client:
            return not_ready_json()
        try:
            from . import send as feishu_send
            reply_to, in_thread = await self._reply_options(chat_id, kwargs)
            result = await feishu_send.send_video(
                self._client, chat_id, video,
                caption=caption,
                reply_to=reply_to, reply_in_thread=in_thread,
            )
            return _ok(result)
        except Exception as exc:
            return to_error_json(exc, "发送视频")

    async def send_file(self, chat_id: str, file_path: str, caption: str = "", **kwargs: Any) -> str:
        """发送文件。"""
        if not self._client:
            return not_ready_json()
        try:
            from . import send as feishu_send
            reply_to, in_thread = await self._reply_options(chat_id, kwargs)
            result = await feishu_send.send_file(
                self._client, chat_id, file_path,
                caption=caption,
                reply_to=reply_to, reply_in_thread=in_thread,
            )
            return _ok(result)
        except Exception as exc:
            return to_error_json(exc, "发送文件")

    @channel_tool(description="编辑已发送的消息。format=text 编辑文本消息，format=markdown 以富文本渲染编辑 post 消息（飞书限 24 小时内，且编辑格式须与原消息类型一致）")
    async def edit_message(self, chat_id: str, message_id: str, text: str, format: str = "text", **kwargs: Any) -> str:
        """编辑消息。"""
        if not self._client:
            return not_ready_json()
        try:
            from . import send as feishu_send
            result = await feishu_send.edit_message(self._client, message_id, text, format=format)
            return _ok(result)
        except Exception as exc:
            return to_error_json(exc, "编辑消息")

    @channel_tool()
    async def delete_message(self, chat_id: str, message_id: str, **kwargs: Any) -> str:
        """删除消息。"""
        if not self._client:
            return not_ready_json()
        try:
            from . import send as feishu_send
            result = await feishu_send.delete_message(self._client, message_id)
            return _ok(result)
        except Exception as exc:
            return to_error_json(exc, "删除消息")

    @channel_tool()
    async def forward_msg(self, chat_id: str, from_chat_id: str, message_id: str, **kwargs: Any) -> str:
        """转发消息到另一个会话。"""
        if not self._client:
            return not_ready_json()
        try:
            from . import send as feishu_send
            result = await feishu_send.forward_message(self._client, message_id, chat_id)
            return _ok(result)
        except Exception as exc:
            return to_error_json(exc, "转发消息")

    @channel_tool()
    async def pin_message(self, chat_id: str, message_id: str, **kwargs: Any) -> str:
        """置顶消息。"""
        if not self._client:
            return not_ready_json()
        try:
            from . import send as feishu_send
            result = await feishu_send.pin_message(self._client, message_id)
            return _ok(result)
        except Exception as exc:
            return to_error_json(exc, "置顶消息")

    @channel_tool()
    async def unpin_message(self, chat_id: str, message_id: str, **kwargs: Any) -> str:
        """取消置顶消息。"""
        if not self._client:
            return not_ready_json()
        try:
            from . import send as feishu_send
            result = await feishu_send.unpin_message(self._client, message_id)
            return _ok(result)
        except Exception as exc:
            return to_error_json(exc, "取消置顶")

    @channel_tool(description="对指定消息添加表情回应（低成本确认/表态信号）。emoji 支持表情字符（如 👍✅❤️）或飞书 emoji_type 枚举（THUMBSUP/OK/DONE/HEART/SMILE 等）；返回 reaction_id 供 feishu_remove_reaction 移除")
    async def message_reaction(self, chat_id: str, message_id: str, emoji: str = "👍", **kwargs: Any) -> str:
        """添加表情回应。"""
        if not self._client:
            return not_ready_json()
        try:
            from . import send as feishu_send
            result = await feishu_send.add_reaction(self._client, message_id, emoji)
            return _ok(result)
        except Exception as exc:
            return to_error_json(exc, "添加表情回应")

    @channel_tool()
    async def remove_reaction(self, message_id: str, reaction_id: str, **kwargs: Any) -> str:
        """移除 Bot 此前对消息添加的表情回应。reaction_id 来自 message_reaction 的返回值。"""
        if not self._client:
            return not_ready_json()
        try:
            from . import send as feishu_send
            result = await feishu_send.remove_reaction(self._client, message_id, reaction_id)
            return _ok(result)
        except Exception as exc:
            return to_error_json(exc, "移除表情回应")

    @channel_tool(description="读取会话最近消息（新消息在前），用于了解群里刚才聊了什么。需要 im:message 相关读取权限")
    async def get_chat_history(self, chat_id: str, limit: int = 20, **kwargs: Any) -> str:
        """读取会话历史消息。"""
        if not self._client:
            return not_ready_json()
        try:
            from . import send as feishu_send
            result = await feishu_send.get_chat_history(self._client, chat_id, limit=limit)
            return _ok(result)
        except Exception as exc:
            return to_error_json(exc, "读取会话历史")

    @channel_tool(description="按 message_id 读取单条消息原文（可查看被引用消息的完整内容）。合并转发消息飞书未开放展开接口，只能读到占位文本")
    async def get_message(self, message_id: str, **kwargs: Any) -> str:
        """读取单条消息内容。"""
        if not self._client:
            return not_ready_json()
        try:
            from . import send as feishu_send
            result = await feishu_send.get_message(self._client, message_id)
            return _ok(result)
        except Exception as exc:
            return to_error_json(exc, "读取消息")

    @channel_tool()
    async def get_chat_info(self, chat_id: str, **kwargs: Any) -> str:
        """查询会话详细信息。"""
        if not self._client:
            return not_ready_json()
        try:
            from . import send as feishu_send
            result = await feishu_send.get_chat_info(self._client, chat_id)
            # 记录已知会话
            self._record_known_chat(
                chat_id, result.get("chat_type", ""), name=result.get("name", "")
            )
            return _ok(result)
        except Exception as exc:
            return to_error_json(exc, "查询群信息")

    @channel_tool(description="查询会话成员列表（自动分页，上限 500 人）")
    async def get_chat_members(self, chat_id: str, **kwargs: Any) -> str:
        """查询会话成员列表。"""
        if not self._client:
            return not_ready_json()
        try:
            from . import send as feishu_send
            result = await feishu_send.get_chat_members(self._client, chat_id)
            return _ok(result)
        except Exception as exc:
            return to_error_json(exc, "查询成员")

    # ------------------------------------------------------------------
    # 表情反馈（BaseChannel 钩子）
    # ------------------------------------------------------------------

    async def set_message_reaction(
        self,
        chat_id: str,
        message_id: str,
        emoji: str = "👍",
        on: bool = True,
    ) -> bool:
        """设置消息表情反应（on=False 需经 remove_reaction 与 reaction_id，钩子形态仅支持添加）。"""
        if not self._client or not on:
            return False
        try:
            from . import send as feishu_send
            await feishu_send.add_reaction(self._client, message_id, emoji)
            return True
        except Exception as exc:
            log(f"飞书 set_message_reaction 失败: {exc}", "DEBUG")
            return False

    # ------------------------------------------------------------------
    # BaseChannel 协议方法
    # ------------------------------------------------------------------

    async def forward_message(self, request: SendRequest) -> SendResponse:
        """统一发送入口（段分发模板见 BaseChannel._forward_via_segment_map）。"""
        return await self._forward_via_segment_map(request)

    async def get_self_info(self) -> ChannelUser:
        if not self._bot_info or not self._bot_info.open_id:
            raise RuntimeError("飞书频道未初始化")
        return ChannelUser(
            platform=self.channel_id,
            user_id=self._bot_info.open_id,
            user_name=self._bot_info.app_name or "FeishuBot",
            role=ChannelUserRole.MEMBER,
            is_bot=True,
        )

    async def get_user_info(self, user_id: str, channel_id: str) -> ChannelUser:
        """获取用户信息（经 contact API 昵称缓存，权限缺失回退 open_id）。"""
        name = ""
        if self._client:
            name = await self._user_names.get_name(self._client, user_id)
        return ChannelUser(
            platform=self.channel_id,
            user_id=user_id,
            user_name=name or user_id,
        )

    async def get_channel_info(self, channel_id: str) -> ChannelInfo:
        chat_type = ChannelType.GROUP if channel_id.startswith("oc_") else ChannelType.PRIVATE
        known = self._known_chats.get(channel_id, {})
        return ChannelInfo(
            channel_id=channel_id,
            channel_name=known.get("name", channel_id),
            channel_type=chat_type,
        )

    async def health_check(self) -> HealthStatus:
        if self._client is None:
            return HealthStatus(healthy=False, detail="client not initialized", last_error="not_initialized")
        try:
            started = time.time()
            # WS 模式探活：线程死亡即频道失能（_status 由 WS 线程退出路径置 ERROR）
            if self._ws_client is not None:
                thread = self._thread
                if thread is None or not thread.is_alive():
                    return HealthStatus(
                        healthy=False,
                        detail=f"WebSocket 线程已退出: {self._start_error or '未知原因'}",
                        last_error=self._start_error or "ws_thread_dead",
                    )
                if self._ws_client._conn is None:
                    return HealthStatus(healthy=False, detail="WebSocket 尚未连接", last_error="ws_disconnected")
            if self._bot_info and self._bot_info.open_id:
                return HealthStatus(
                    healthy=True,
                    detail=f"Feishu OK: {self._bot_info.app_name}",
                    latency_ms=(time.time() - started) * 1000,
                    last_success_at=time.time(),
                )
            return HealthStatus(healthy=False, detail="bot info missing", last_error="no_bot_info")
        except Exception as exc:
            return HealthStatus(healthy=False, detail=str(exc), last_error=str(exc))




class _LarkSdkLogHandler(logging.Handler):
    """将 lark-oapi SDK 的内部日志转发到项目统一日志系统。"""

    _LEVEL_MAP: Dict[int, str] = {
        logging.DEBUG: "DEBUG",
        logging.INFO: "INFO",
        logging.WARNING: "WARNING",
        logging.ERROR: "ERROR",
        logging.CRITICAL: "ERROR",
    }

    def emit(self, record: logging.LogRecord) -> None:
        level = self._LEVEL_MAP.get(record.levelno, "DEBUG")
        try:
            msg = self.format(record)
        except Exception:
            msg = record.getMessage()
        log(f"[lark-sdk] {msg}", level)



CHANNEL_CLASS = FeishuChannel
