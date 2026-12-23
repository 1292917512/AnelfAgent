"""本地与远端共用的交互终端契约。每个实体在自己的生命周期内持有会话池。

模型可见：按会话列出终端、状态和未读量。输入回执只确认交付，退出码属于整个 Shell。
Token：空闲时零注入。每个活动终端约 30 token，工具调用只取新增的有界输出。
缓存：状态随操作态势进入动态尾部，输出只进工具结果，不改变稳定前缀。
"""

from __future__ import annotations

import asyncio
import json
import secrets
import time
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, replace
from typing import Any, Literal, Protocol

from core.async_helper import finish_owned
from core.cancellation import ToolCancelled, get_execution_signal
from core.entity import EntityRegistry
from core.lifecycle import Lifecycle
from core.log import log
from core.terminal_output import TerminalOutput
from core.tool_preconditions import tool_precondition_port
from entities._sdk import (
    ErrorCause,
    ProxyMode,
    check_tool_permission,
    error_from_exception,
    get_current_scope,
    tool_error,
)

Action = Literal["open", "send", "read", "interrupt", "close", "list"]


@dataclass(frozen=True, slots=True)
class Target:
    """打开时绑定的逻辑目标。发输入时不能更换解释器、主机或路由。"""

    name: str
    cwd: str = ""
    route: ProxyMode | None = None


class Transport(Protocol):
    """每个终端只有一条读流；空串表示 EOF。"""

    @property
    def returncode(self) -> int | None: ...

    def cwd(self) -> str: ...
    async def read(self) -> str: ...
    async def write(self, text: str) -> None: ...
    async def close(self) -> None: ...


class _Session:
    def __init__(self, scope: str, target: Target, transport: Transport) -> None:
        self.id = secrets.token_hex(8)
        self.scope = scope
        self.target = target
        self.transport = transport
        self.output = TerminalOutput()
        self.lock = asyncio.Lock()
        self.changed = asyncio.Event()
        self.state = "running"
        self.last_active = time.monotonic()
        self._cleanup: asyncio.Task[None] | None = None
        self.reader = asyncio.create_task(self._drain(), name=f"terminal-{self.id}")

    async def _release(self) -> None:
        if self._cleanup is None:
            self._cleanup = asyncio.create_task(self.transport.close())
        await finish_owned(self._cleanup)

    async def _drain(self) -> None:
        try:
            while text := await self.transport.read():
                if self.output.feed(text):
                    self.last_active = time.monotonic()
                    self.changed.set()
                await asyncio.sleep(0)
            self.state = "exited" if self.transport.returncode is not None else "lost"
        except Exception as exc:
            self.state = "lost"
            log(f"交互终端读流中断: {type(exc).__name__}", "DEBUG")
        finally:
            self.changed.set()
            try:
                await self._release()
            except Exception as exc:
                log(f"交互终端回收失败: {exc}", "WARNING")

    async def close(self) -> None:
        self.state = "closed"
        self.reader.cancel()
        self.changed.set()
        await asyncio.gather(self.reader, return_exceptions=True)
        # 可能在读任务进入 try 前就已取消。
        await self._release()

    def status(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "terminal_id": self.id, "target": self.target.name, "state": self.state,
            "unread_chars": len(self.output),
        }
        if self.state == "exited":
            result["shell_exit_code"] = self.transport.returncode
        return result

    async def collect(self, wait_ms: int, limit: int, *, sent: bool) -> dict[str, Any]:
        """有新内容后只等一个短暂的安静窗口，绝不把沉默当作命令完成。"""
        until = time.monotonic() + wait_ms / 1000
        while self.state == "running" and len(self.output) < limit:
            if self.output and not sent:
                break
            self.changed.clear()
            remaining = until - time.monotonic()
            if remaining <= 0:
                break
            try:
                async with asyncio.timeout(min(remaining, .08) if self.output else remaining):
                    await self.changed.wait()
            except TimeoutError:
                break
        text, dropped = self.output.take(limit)
        result = {**self.status(), "output": text}
        if sent:
            result["input_sent"] = True
        if dropped:
            result["dropped_chars"] = dropped
        return result

    async def exchange(self, line: str | None, wait_ms: int, limit: int) -> str:
        """确认输入和读取是两个阶段。取消等待时保留终端与未读内容供下一轮核对。"""
        delivered: bool | None = False
        try:
            if line is not None:
                if signal := get_execution_signal():
                    signal.checkpoint()
                delivered = None
                try:
                    async with asyncio.timeout(5):
                        await self.transport.write(line)
                except Exception as exc:
                    return tool_error(f"终端输入未确认 ({type(exc).__name__})", cause=ErrorCause.STATE,
                                      outcome="unknown", retryable=False, **self.status())
                delivered = True
            self.last_active = time.monotonic()
            result = await self.collect(wait_ms, limit, sent=line is not None)
        except asyncio.CancelledError:
            raise ToolCancelled(tool_error(
                "已停止等待，先读取终端核对进度", cause=ErrorCause.USER_CANCEL, retryable=False,
                input_sent=delivered, outcome="unknown", **self.status(),
            )) from None
        if result["state"] == "lost":
            return tool_error("终端连接已中断，先核对已有输出及目标状态", cause=ErrorCause.STATE,
                              retryable=False, outcome="unknown", **result)
        return json.dumps({"ok": True, **result}, ensure_ascii=False)


class TerminalPool:
    """仅拥有传输和输出。没有命令队列、自动重试或后台决策。"""

    def __init__(self, factory: Callable[[Target], Coroutine[Any, Any, Transport]],
                 authorize: Callable[[Target, str | None], Awaitable[str]]) -> None:
        self._factory = factory
        self._authorize = authorize
        self._sessions: dict[str, _Session] = {}
        self._opening: dict[asyncio.Task[Transport], str] = {}
        self._closed = False

    def _owned(self, scope: str) -> list[_Session]:
        return [s for s in self._sessions.values() if s.scope == scope]

    def summary(self, scope: str, tool: str) -> str:
        """只暴露控制所需的元数据，不向别的会话披露主机或屏幕内容。"""
        return "\n".join(
            f"{tool} {s.id} · {s.target.name[:64]} · {s.state} · 未读 {len(s.output)} 字符"
            for s in self._owned(scope) if s.state == "running" or s.output
        )

    async def prune(self) -> None:
        """心跳只释放结束后的短期记录，不代替 Anelf 终止正常运行的工作。"""
        now = time.monotonic()
        for key, session in list(self._sessions.items()):
            if session.reader.done() and not session.lock.locked() and now - session.last_active > 300:
                self._sessions.pop(key, None)

    async def close(self) -> None:
        self._closed = True
        for task in self._opening:
            task.cancel()
        await asyncio.gather(*self._opening, return_exceptions=True)
        sessions, self._sessions = self._sessions, {}
        results = await asyncio.gather(*(s.close() for s in sessions.values()), return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                log(f"终端关闭异常: {result}", "WARNING")

    def _check_capacity(self, scope: str) -> None:
        if self._closed:
            raise RuntimeError("终端服务已停止")
        if (len(self._sessions) + len(self._opening) >= 16 or
                len(self._owned(scope)) + list(self._opening.values()).count(scope) >= 4):
            raise ValueError("可用终端已满，请先 list 并关闭不用的终端")

    async def _open(self, scope: str, target: Target) -> _Session:
        await self.prune()
        self._check_capacity(scope)
        if signal := get_execution_signal():
            signal.checkpoint()
        task = asyncio.create_task(self._factory(target))
        self._opening[task] = scope
        try:
            transport = await task
            if self._closed:
                await transport.close()
                raise RuntimeError("终端服务已停止")
            session = _Session(scope, target, transport)
            self._sessions[session.id] = session
            return session
        finally:
            self._opening.pop(task, None)

    async def invoke(self, action: Action, terminal_id: str, command: str, wait_ms: int,
                     max_chars: int, target: Target | None = None) -> str:
        scope = get_current_scope()
        if self._closed:
            return tool_error("终端服务已停止", cause=ErrorCause.STATE)
        if action not in {"open", "read", "send", "list", "interrupt", "close"}:
            return tool_error("不支持此终端操作", cause=ErrorCause.PARAM)
        if (action not in {"open", "send"} and command or action in {"open", "list"} and terminal_id
                or (action == "open") != (target is not None)):
            return tool_error("操作与终端标识、目标或输入不匹配", cause=ErrorCause.PARAM)
        if len(command.encode("utf-8")) > 4095 or not command.isprintable():
            return tool_error("每次只接受一行可打印文本，最多 4095 字节；长脚本请写入文件", cause=ErrorCause.PARAM)
        wait_ms, max_chars = max(0, min(int(wait_ms), 10000)), max(1, min(int(max_chars), 16000))
        if action == "list":
            return json.dumps({"terminals": [s.status() for s in self._owned(scope)]}, ensure_ascii=False)
        session = self._sessions.get(terminal_id)
        if action != "open" and (session is None or session.scope != scope):
            return tool_error("当前会话找不到该终端", cause=ErrorCause.NOT_FOUND, retryable=False)
        if session is not None and action == "close":
            self._sessions.pop(terminal_id)
            await finish_owned(asyncio.create_task(session.close()))
            return json.dumps({"ok": True, "state": "closed", "terminal_id": terminal_id})
        if target is not None:
            if denied := await self._authorize(target, None):
                return denied
            if command and (denied := await self._authorize(target, command)):
                return denied
            session = await self._open(scope, target)
        assert session is not None
        async with session.lock:
            send = action in {"send", "interrupt"} or bool(command)
            if send and session.state != "running":
                return tool_error("终端已结束，未发送输入", cause=ErrorCause.STATE, **session.status())
            if action == "send":
                current = replace(session.target, cwd=session.transport.cwd())
                if denied := await self._authorize(current, command):
                    return denied
            if self._closed or (send and session.state != "running"):
                return tool_error("终端已关闭，未发送输入", cause=ErrorCause.STATE)
            line = "\x03" if action == "interrupt" else command + "\r" if send else None
            return await session.exchange(line, wait_ms, max_chars)


async def command_permission(tool: str, command: str, **details: Any) -> str:
    """终端不会绕过原命令被禁用、权限规则或来源评审。"""
    if not await EntityRegistry.get_active_tools([tool]):
        return tool_error(f"{tool} 不可用，不能启动或写入终端", cause=ErrorCause.PERMISSION, retryable=False)
    if tool_precondition_port.bound and (blocked := tool_precondition_port.get()(tool)):
        return blocked
    verdict = await check_tool_permission(tool, {"command": command, "interactive": True, **details},
                                          "交互终端启动或接收一行输入")
    if not verdict["allowed"]:
        return tool_error(verdict["reason"], cause=ErrorCause.PERMISSION, retryable=False)
    return ""


async def terminal_tool(service: str, action: Action, terminal_id: str, command: str, wait_ms: int,
                        max_chars: int, target: Target | None = None) -> str:
    """实体通过注册的生命周期实例调用终端，关闭状态绝不隐式重建。"""
    pool = Lifecycle.get(service)
    if not isinstance(pool, TerminalPool):
        return tool_error("终端服务尚未启动", cause=ErrorCause.STATE)
    try:
        return await pool.invoke(action, terminal_id, command, wait_ms, max_chars, target)
    except ValueError as exc:
        return tool_error(str(exc), cause=ErrorCause.PARAM, retryable=False)
    except Exception as exc:
        return error_from_exception(exc, action="操作终端")


def terminal_context(service: str, scope: str, base: str | None) -> str | None:
    """复用实体原有动态区，活跃终端优先于体积较大的旧记录。"""
    pool = Lifecycle.get(service)
    summary = pool.summary(scope, service) if isinstance(pool, TerminalPool) else ""
    return "\n".join(part for part in (summary, base) if part) or None
