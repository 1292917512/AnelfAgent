"""A2A 1.0 的 Agent Card、JSON-RPC 消息与持久化任务。

模型看到认证客户端同一上下文中的文字任务，每条回复绑定发起消息。
客户端请求和模型回复增加动态 token，任务状态、访问密钥和轮询在本地处理。
任务写入普通动态会话，稳定前缀不变。
"""

import asyncio
import hmac
import json
import re
import time
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request, Response

from agent.channel.base import ChannelMetadata
from agent.channel.channel_types import ChannelCapability as Cap
from agent.channel.reply_policy import ReplyPolicy
from agent.channel.schemas import AdapterMessage, ChannelUser, SendRequest, SendResponse
from channels._shared.callbacks import active
from channels._shared.incoming import incoming, platform_time
from channels._shared.service_channel import ServiceChannel, body_bytes
from core.async_helper import wait_for_event
from core.http_endpoints import self_authenticated

from .config import A2AConfig

_PENDING = ("TASK_STATE_SUBMITTED", "TASK_STATE_WORKING")


class RpcError(ValueError):
    def __init__(self, code: int, msg: str) -> None:
        self.code = code
        super().__init__(msg)


def now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def trim(task: dict[str, Any], length: int | None) -> dict[str, Any]:
    result = dict(task)
    if length is not None:
        if type(length) is not int or length < 0:
            raise RpcError(-32602, "historyLength 必须为非负整数")
        result["history"] = task.get("history", [])[-length:] if length else []
    return result


class A2AChannel(ServiceChannel[A2AConfig]):
    reply_policy = ReplyPolicy(reply_to_origin=True)
    channel_id, display_name, display_order = "a2a", "Agent2Agent (A2A)", 37
    metadata = ChannelMetadata(
        name="A2A",
        description="Agent Card 和 JSON-RPC 任务服务",
        homepage="https://a2a-protocol.org/latest/specification/",
    )
    capabilities = {Cap.SEND_TEXT, Cap.REPLY_TO}
    _Configs = A2AConfig
    reconnect_fields = ("client_tokens", "public_url", "agent_name")

    def __init__(self) -> None:
        self.clients: dict[str, str] = {}
        self._changed = asyncio.Condition()
        super().__init__()

    async def identify(self) -> ChannelUser:
        u = urlsplit(self.config.public_url)
        if u.scheme != "https" or not u.hostname or u.username or u.query or u.fragment:
            raise ValueError("请配置 A2A 公开 HTTPS 地址")
        tokens = json.loads(self.config.client_tokens)
        if (
            not isinstance(tokens, dict)
            or not tokens
            or not all(
                re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", k) and isinstance(v, str) and len(v) >= 16
                for k, v in tokens.items()
            )
            or len(set(tokens.values())) != len(tokens)
        ):
            raise ValueError("请为每个 A2A 客户端配置独立令牌（至少 16 个字符）")
        self.clients = tokens
        return ChannelUser(
            platform=self.channel_id, user_id=self.config.public_url, user_name=self.config.agent_name, is_bot=True
        )

    def owner(self, token: str) -> str:
        for owner, secret in self.clients.items():
            if hmac.compare_digest(secret.encode(), token.encode()):
                return owner
        raise HTTPException(401, "无效的 A2A 客户端身份", headers={"WWW-Authenticate": "Bearer"})

    def card(self) -> dict[str, Any]:
        return {
            "name": self.config.agent_name,
            "description": "AnelfAgent 文本会话",
            "version": "1.0.0",
            "supportedInterfaces": [
                {
                    "url": self.config.public_url.rstrip("/") + "/rpc",
                    "protocolBinding": "JSONRPC",
                    "protocolVersion": "1.0",
                }
            ],
            "capabilities": {"streaming": False, "pushNotifications": False},
            "defaultInputModes": ["text/plain"],
            "defaultOutputModes": ["text/plain"],
            "securitySchemes": {"client": {"httpAuthSecurityScheme": {"scheme": "Bearer"}}},
            "securityRequirements": [{"schemes": {"client": {"list": []}}}],
            "skills": [{"id": "chat", "name": "对话", "description": "提交文字任务并获取智能体回复", "tags": ["chat"]}],
        }

    async def connect_events(self) -> None:
        await self.inbox.db.executescript("""
            CREATE TABLE IF NOT EXISTS tasks (id TEXT PRIMARY KEY, owner TEXT NOT NULL, mid TEXT NOT NULL, context TEXT NOT NULL,
                deadline REAL NOT NULL, doc TEXT NOT NULL, UNIQUE(owner,mid));
            CREATE INDEX IF NOT EXISTS task_context ON tasks(owner,context);
        """)
        async with self.inbox.db.execute("SELECT owner,doc FROM tasks WHERE deadline>?", (time.time(),)) as cur:
            rows = await cur.fetchall()
        for owner, raw in rows:
            task = json.loads(raw)
            if task["status"]["state"] in _PENDING:
                await self._enqueue(owner, task)

    async def _enqueue(self, owner: str, task: dict[str, Any]) -> None:
        msg = task["history"][0]
        await self.accept(
            incoming(
                self.channel_id,
                room=owner,
                user=owner,
                mid=msg["messageId"],
                text="\n".join(p["text"] for p in msg["parts"]),
                session="context:" + task["contextId"],
                timestamp=platform_time(task["status"].get("timestamp")),
            ),
            task["id"],
        )

    async def _save(self, task: dict[str, Any], state: str, message: dict[str, Any] | None = None) -> None:
        task["status"] = {"state": state, "timestamp": now()}
        if message:
            task["status"]["message"] = message
            task.setdefault("history", []).append(message)
        await self.inbox.db.execute("UPDATE tasks SET doc=? WHERE id=?", (json.dumps(task), task["id"]))
        self._changed.notify_all()

    async def _task(self, owner: str, key: str, *, by_message: bool = False) -> dict[str, Any]:
        query = "SELECT doc,deadline FROM tasks WHERE owner=? AND " + ("mid=?" if by_message else "id=?")
        async with self.inbox.db.execute(query, (owner, key)) as cur:
            row = await cur.fetchone()
        if not row:
            raise RpcError(-32001, "任务不存在")
        task = json.loads(row[0])
        if task["status"]["state"] in _PENDING and time.time() >= row[1]:
            await self._save(task, "TASK_STATE_FAILED")
        return task

    async def deliver_inbound(self, msg: AdapterMessage) -> None:
        async with self._changed:
            task = await self._task(msg.sender.user_id, msg.message_id, by_message=True)
            if task["status"]["state"] not in _PENDING:
                return
            await self._save(task, "TASK_STATE_WORKING")
        await self.on_message(msg)

    async def _send_message(self, owner: str, params: dict[str, Any]) -> dict[str, Any]:
        msg = params.get("message") or {}
        cfg = params.get("configuration") or {}
        if (
            not isinstance(msg, dict)
            or not isinstance(cfg, dict)
            or msg.get("role") != "ROLE_USER"
            or not isinstance(msg.get("messageId"), str)
            or not 0 < len(msg["messageId"]) <= 256
        ):
            raise RpcError(-32602, "需要用户消息和有效的 messageId")
        if cfg.get("taskPushNotificationConfig"):
            raise RpcError(-32003, "未启用任务推送")
        if cfg.get("acceptedOutputModes") and "text/plain" not in cfg["acceptedOutputModes"]:
            raise RpcError(-32005, "仅支持 text/plain")
        parts = msg.get("parts")
        if (
            not isinstance(parts, list)
            or not parts
            or not all(
                isinstance(p, dict) and isinstance(p.get("text"), str) and set(p).isdisjoint({"raw", "url", "data"})
                for p in parts
            )
        ):
            raise RpcError(-32005, "需要文本消息段")
        if not any(p["text"].strip() for p in parts):
            raise RpcError(-32602, "消息为空")
        if "contextId" in msg and (not isinstance(msg["contextId"], str) or not 0 < len(msg["contextId"]) <= 256):
            raise RpcError(-32602, "无效的 contextId")
        trim({}, cfg.get("historyLength"))
        async with self._changed:
            try:
                task = await self._task(owner, msg["messageId"], by_message=True)
            except RpcError:
                if msg.get("taskId"):
                    await self._task(owner, msg["taskId"])
                    raise RpcError(-32004, "此任务不接受追加输入") from None
                key = uuid4().hex
                context = msg.get("contextId") or uuid4().hex
                canonical = {
                    "messageId": msg["messageId"],
                    "role": "ROLE_USER",
                    "parts": parts,
                    "contextId": context,
                    "taskId": key,
                }
                task = {
                    "id": key,
                    "contextId": context,
                    "status": {"state": _PENDING[0], "timestamp": now()},
                    "history": [canonical],
                }
                await self.inbox.db.execute(
                    "INSERT INTO tasks VALUES (?,?,?,?,?,?)",
                    (key, owner, msg["messageId"], context, time.time() + self.config.task_timeout, json.dumps(task)),
                )
            original = task["history"][0]
            if (
                original["parts"] != parts
                or msg.get("contextId", task["contextId"]) != task["contextId"]
                or msg.get("taskId", task["id"]) != task["id"]
            ):
                raise RpcError(-32602, "messageId 已用于不同的请求")
            if task["status"]["state"] in _PENDING:
                await self._enqueue(owner, task)
            while not cfg.get("returnImmediately") and task["status"]["state"] in _PENDING:
                await wait_for_event(self._changed, min(5, self.config.task_timeout))
                task = await self._task(owner, task["id"])
            return {"task": trim(task, cfg.get("historyLength"))}

    async def rpc(self, owner: str, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if params.get("tenant"):
            raise RpcError(-32602, "未配置此租户")
        if method == "SendMessage":
            return await self._send_message(owner, params)
        async with self._changed:
            if method in ("GetTask", "CancelTask"):
                task = await self._task(owner, params.get("id", ""))
                if method == "CancelTask":
                    if task["status"]["state"] != _PENDING[0]:
                        raise RpcError(-32002, "任务已交给执行器或已终止")
                    await self._save(task, "TASK_STATE_CANCELED")
                return trim(task, params.get("historyLength"))
            if method == "ListTasks":
                size = params.get("pageSize") or 50
                token = params.get("pageToken") or ""
                if (
                    type(size) is not int
                    or not 1 <= size <= 100
                    or not isinstance(token, str)
                    or (token and not token.isdecimal())
                ):
                    raise RpcError(-32602, "无效的分页参数")
                offset = int(token or 0)
                sql = "SELECT id FROM tasks WHERE owner=?"
                args = [owner]
                if params.get("contextId"):
                    sql += " AND context=?"
                    args.append(params["contextId"])
                async with self.inbox.db.execute(sql + " ORDER BY rowid DESC", args) as cur:
                    ids = await cur.fetchall()
                matches = []
                for (key,) in ids:
                    task = await self._task(owner, key)
                    if params.get("status") in (None, "", task["status"]["state"]):
                        matches.append(trim(task, params.get("historyLength", 0)))
                return {
                    "tasks": matches[offset : offset + size],
                    "nextPageToken": str(offset + size) if offset + size < len(matches) else "",
                    "pageSize": size,
                    "totalSize": len(matches),
                }
        if "PushNotification" in method:
            raise RpcError(-32003, "未启用任务推送")
        if method in ("SendStreamingMessage", "SubscribeToTask"):
            raise RpcError(-32004, "未启用流式传输")
        raise RpcError(-32601, "未知方法")

    async def forward_message(self, request: SendRequest) -> SendResponse:
        try:
            content = "".join(p.text for p in self.plan(request))
            owner = request.channel.channel_id
            if not request.reply_to:
                raise ValueError("A2A 回复需要对应的入站 messageId")
            async with self._changed:
                task = await self._task(owner, request.reply_to, by_message=True)
                if task["status"]["state"] not in _PENDING:
                    raise ValueError("A2A 任务已结束")
                key = uuid4().hex
                reply = {
                    "role": "ROLE_AGENT",
                    "parts": [{"text": content}],
                    "messageId": key,
                    "contextId": task["contextId"],
                    "taskId": task["id"],
                }
                task["artifacts"] = [{"artifactId": key, "parts": reply["parts"]}]
                await self._save(task, "TASK_STATE_COMPLETED", reply)
            return SendResponse(success=True, message_id=key, message_ids=[key])
        except Exception as exc:
            return SendResponse(success=False, error=str(exc))


def build_router() -> APIRouter:
    router = APIRouter()

    @router.get("/.well-known/agent-card.json")
    @self_authenticated
    async def card() -> dict:
        return active(A2AChannel).card()

    @router.post("/rpc")
    @self_authenticated
    async def call(req: Request) -> Response:
        channel = active(A2AChannel)
        scheme, _, token = req.headers.get("Authorization", "").partition(" ")
        owner = channel.owner(token if scheme.lower() == "bearer" else "")
        msg_id = None
        try:
            try:
                obj = json.loads(await body_bytes(req))
            except ValueError as exc:
                raise RpcError(-32700, "无效 JSON") from exc
            if not isinstance(obj, dict) or obj.get("jsonrpc") != "2.0" or not isinstance(obj.get("method"), str):
                raise RpcError(-32600, "无效的 JSON-RPC 请求")
            msg_id = obj.get("id")
            if req.headers.get("A2A-Version", req.query_params.get("A2A-Version", "")) != "1.0":
                raise RpcError(-32009, "支持 A2A 1.0")
            params = obj.get("params", {})
            if not isinstance(params, dict):
                raise RpcError(-32602, "无效参数")
            result = {"result": await channel.rpc(owner, obj["method"], params)}
        except RpcError as exc:
            result = {"error": {"code": exc.code, "message": str(exc)}}
        return Response(
            json.dumps({"jsonrpc": "2.0", "id": msg_id, **result}, ensure_ascii=False), media_type="application/json"
        )

    return router


CHANNEL_CLASS = A2AChannel
