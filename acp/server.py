"""ACP 服务端 — ndjson JSON-RPC over stdio，驱动守护进程完成会话与任务。

外部 ACP 客户端（acpx 等）以 ``anelf-acp acp serve`` 拉起本进程；
会话映射：ACP session ↔ 守护进程 http_api 会话（``acp_{sessionId}``），
对话历史持久化在守护进程侧，本进程重启后 ``session/load`` 无损续接。

命令面（兼容 feishu-task-agent 启动器的 traecli readiness 探测）：
- ``acp serve``          启动 ACP 服务
- ``acp serve --help``   帮助文本（含 readiness 探测正则所需的描述）
- ``doctor --json``      就绪诊断 JSON（checks 数组，无 error 即 ready）
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import threading
import time
import uuid
from typing import Any, Dict, List, Optional, TextIO

from .daemon import DaemonClient, resolve_config

PROTOCOL_VERSION = 1
AGENT_NAME = "anelf-acp"
AGENT_TITLE = "AnelfAgent"
AGENT_VERSION = "1.0.0"

HELP_TEXT = """anelf-acp — AnelfAgent ACP adapter

Usage:
  anelf-acp acp serve            Start the ACP server (ndjson JSON-RPC over stdio)
  anelf-acp acp serve --help     Show this help
  anelf-acp doctor --json        Run readiness diagnostics and print JSON

The `acp serve` subcommand speaks the Agent Client Protocol; task prompts
are executed by the local AnelfAgent daemon via its http_api channel."""

# 方法未注册（JSON-RPC 2.0）
_ERR_METHOD_NOT_FOUND = -32601
# 内部错误（守护进程不可达 / 执行失败）
_ERR_INTERNAL = -32603
_CANCEL_CONFIRM_TIMEOUT = 30.0


class _Session:
    """一个 ACP 会话的本地状态（守护进程会话键 + 取消旗标）。"""

    __slots__ = ("session_id", "user_id", "cancel_event")

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.user_id = f"acp_{session_id}"
        self.cancel_event = asyncio.Event()


class AcpServer:
    """ACP 服务端：stdio 上的 ndjson JSON-RPC 分发循环。"""

    def __init__(
        self,
        daemon: Optional[DaemonClient] = None,
        out: Optional[TextIO] = None,
        err: Optional[TextIO] = None,
    ) -> None:
        self._daemon = daemon or DaemonClient()
        self._sessions: Dict[str, _Session] = {}
        self._prompt_tasks: Dict[str, "asyncio.Task[None]"] = {}
        self._out: TextIO = out or sys.stdout
        self._err: TextIO = err or sys.stderr

    # ------------------------------------------------------------------
    # 传输
    # ------------------------------------------------------------------

    def _send(self, payload: Dict[str, Any]) -> None:
        self._out.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self._out.flush()

    def _notify(self, method: str, params: Dict[str, Any]) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def _respond(self, request_id: Any, result: Dict[str, Any]) -> None:
        self._send({"jsonrpc": "2.0", "id": request_id, "result": result})

    def _respond_error(self, request_id: Any, code: int, message: str) -> None:
        self._send({"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}})

    async def run(self) -> None:
        """主循环：后台线程读 stdin（跨平台，Windows 无 connect_read_pipe）。"""
        loop = asyncio.get_running_loop()
        queue: "asyncio.Queue[str]" = asyncio.Queue()

        def _pipe_stdin() -> None:
            for raw in sys.stdin:
                loop.call_soon_threadsafe(queue.put_nowait, raw)
            loop.call_soon_threadsafe(queue.put_nowait, "")

        threading.Thread(target=_pipe_stdin, daemon=True).start()
        while True:
            line = await queue.get()
            if not line:
                break
            text = line.strip()
            if not text:
                continue
            try:
                message = json.loads(text)
            except ValueError:
                continue
            if not isinstance(message, dict):
                continue
            try:
                await self._dispatch(message)
            except Exception as exc:  # noqa: BLE001 — 分发层兜底，单条消息异常不终止服务
                if "id" in message:
                    self._respond_error(message["id"], _ERR_INTERNAL, f"internal error: {exc}")
        # stdin 关闭：取消在途 prompt 轮次，守护进程链路随事件循环关停
        pending = list(self._prompt_tasks.values())
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    # ------------------------------------------------------------------
    # 分发
    # ------------------------------------------------------------------

    async def _dispatch(self, message: Dict[str, Any]) -> None:
        method = str(message.get("method") or "")
        request_id = message.get("id")
        is_request = "id" in message
        if method == "initialize":
            self._respond(request_id, self._initialize(message.get("params") or {}))
        elif method == "initialized":
            pass  # 客户端就绪通知，无需应答
        elif method == "session/new":
            self._respond(request_id, self._session_new(message.get("params") or {}))
        elif method == "session/load":
            self._respond(request_id, self._session_load(message.get("params") or {}))
        elif method == "session/prompt":
            if not is_request:
                return
            self._spawn_prompt(request_id, message.get("params") or {})
        elif method == "session/cancel":
            self._session_cancel(message.get("params") or {})
            if is_request:
                self._respond(request_id, {})
        elif method == "session/set_mode":
            # 单模式智能体：确认即可（模式语义由守护进程自身配置决定）
            self._respond(request_id, {})
        else:
            if is_request:
                self._respond_error(request_id, _ERR_METHOD_NOT_FOUND, f"method not found: {method}")

    # ------------------------------------------------------------------
    # 协议方法
    # ------------------------------------------------------------------

    def _initialize(self, _params: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "protocolVersion": PROTOCOL_VERSION,
            "agentCapabilities": {"loadSession": True},
            "agentInfo": {
                "name": AGENT_NAME,
                "title": AGENT_TITLE,
                "version": AGENT_VERSION,
            },
        }

    def _session_new(self, _params: Dict[str, Any]) -> Dict[str, Any]:
        session_id = uuid.uuid4().hex
        self._sessions[session_id] = _Session(session_id)
        return {"sessionId": session_id}

    def _session_load(self, params: Dict[str, Any]) -> Dict[str, Any]:
        # 守护进程侧历史按 user_id 持久化，load 即按原 session 键续接
        session_id = str(params.get("sessionId") or "")
        if session_id and session_id not in self._sessions:
            self._sessions[session_id] = _Session(session_id)
        return {}

    def _spawn_prompt(self, request_id: Any, params: Dict[str, Any]) -> None:
        """prompt 轮次派生为并发任务：分发循环保持响应（session/cancel 即时生效）。

        内联 await 整轮执行时，cancel 消息排在 prompt 后面永远无法处理。
        同会话已有进行中 prompt 拒绝新的（turn 边界唯一）；任务完成按会话键
        自清。stdio 写帧 write+flush 之间无 await，多任务交错输出帧级原子。
        """
        session_id = str(params.get("sessionId") or "")
        running = self._prompt_tasks.get(session_id)
        if running is not None and not running.done():
            self._respond_error(request_id, _ERR_INTERNAL, f"prompt already in progress: {session_id}")
            return
        # 取消标记在受理时刻复位（而非任务首行）：任务尚未被调度时到达的
        # cancel 仍须生效——在任务内复位会把先到的 cancel 抹掉
        session = self._sessions.get(session_id)
        if session is not None:
            session.cancel_event.clear()
        task = asyncio.ensure_future(self._session_prompt(request_id, params))
        self._prompt_tasks[session_id] = task

        def forget(finished: asyncio.Task[None]) -> None:
            if self._prompt_tasks.get(session_id) is finished:
                del self._prompt_tasks[session_id]

        task.add_done_callback(forget)

    async def _session_prompt(self, request_id: Any, params: Dict[str, Any]) -> None:
        session_id = str(params.get("sessionId") or "")
        session = self._sessions.get(session_id)
        if session is None:
            self._respond_error(request_id, _ERR_INTERNAL, f"unknown session: {session_id}")
            return
        prompt_text = self._join_prompt(params.get("prompt"))
        if not prompt_text:
            self._respond_error(request_id, _ERR_INTERNAL, "empty prompt")
            return

        try:
            stop_reason = await self._run_turn(session, prompt_text)
        except Exception as exc:  # noqa: BLE001 — 守护进程链路失败归因为 JSON-RPC 错误
            self._respond_error(request_id, _ERR_INTERNAL, f"daemon execution failed: {exc}")
            return
        self._respond(request_id, {"stopReason": stop_reason})

    async def _run_turn(self, session: _Session, prompt_text: str) -> str:
        if session.cancel_event.is_set():
            return "cancelled"
        message_id = uuid.uuid4().hex
        submitted = asyncio.Event()
        accepted: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        exchange = asyncio.create_task(self._exchange(session, prompt_text, message_id, submitted, accepted))
        cancel = asyncio.create_task(session.cancel_event.wait())
        stop: asyncio.Task[None] | None = None
        try:
            await asyncio.wait((exchange, cancel), return_when=asyncio.FIRST_COMPLETED)
            if exchange.done():
                return exchange.result()
            if not submitted.is_set():
                return "cancelled"
            try:
                async with asyncio.timeout(_CANCEL_CONFIRM_TIMEOUT):
                    await asyncio.wait((exchange, accepted), return_when=asyncio.FIRST_COMPLETED)
                    if exchange.done():
                        return exchange.result()
                    stop = asyncio.create_task(self._daemon.stop_message(session.user_id, message_id))
                    await asyncio.wait((exchange, stop), return_when=asyncio.FIRST_COMPLETED)
                    if exchange.done():
                        return exchange.result()
                    stop.result()
                    return await exchange
            except TimeoutError as exc:
                raise RuntimeError("daemon cancellation not confirmed by turn_end") from exc
        finally:
            tasks = (cancel, exchange, stop) if stop is not None else (cancel, exchange)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _exchange(
        self, session: _Session, prompt_text: str, message_id: str, submitted: asyncio.Event,
        accepted: asyncio.Future[None],
    ) -> str:
        """订阅单条入站消息，再投递并流出增量，只有对应终帧可以结算。"""
        emitted: list[str] = []
        resync_text = False
        reply_text: Optional[str] = None
        buffer_text: List[str] = []
        buffer_thought: List[str] = []
        last_flush = 0.0

        def _flush(force: bool) -> None:
            nonlocal last_flush
            now = time.monotonic()
            if not force and now - last_flush < 0.15:
                return
            if buffer_text:
                chunk = "".join(buffer_text)
                self._emit_chunk(session.session_id, chunk, thought=False)
                buffer_text.clear()
                emitted.append(chunk)
            if buffer_thought:
                self._emit_chunk(session.session_id, "".join(buffer_thought), thought=True)
                buffer_thought.clear()
            last_flush = now

        frames = self._daemon.stream_frames(session.user_id, message_id=message_id)
        try:
            # 先等待订阅通道建立（open 哨兵帧）再投递消息，避免竞态丢帧
            open_frame = await frames.__anext__()
            if open_frame.get("type") != "open":
                raise RuntimeError("unexpected first stream frame")
            if session.cancel_event.is_set():
                return "cancelled"
            submitted.set()
            await self._daemon.send_message(session.user_id, prompt_text, message_id=message_id)
            accepted.set_result(None)
            async for frame in frames:
                ftype = str(frame.get("type") or "")
                if ftype == "resync":
                    if "delta" in frame.get("missing", ("delta",)):
                        # 增量已不连续，后面的正文必须按终稿核对。思考文本不能混入正文。
                        buffer_text.clear()
                        resync_text = True
                elif ftype == "delta":
                    if resync_text and not frame.get("reasoning"):
                        continue
                    target = buffer_thought if frame.get("reasoning") else buffer_text
                    target.append(str(frame.get("delta") or ""))
                    _flush(force=False)
                elif ftype == "tool_call":
                    _flush(force=True)
                    self._emit_tool_call(session.session_id, frame)
                elif ftype == "reply":
                    reply_text = str(frame.get("content") or "")
                elif ftype == "turn_end":
                    reason = frame.get("reason", "completed")
                    if frame.get("error") or reason == "failed":
                        raise RuntimeError(f"daemon turn failed ({reason})")
                    if reason == "interrupted":
                        return "cancelled"
                    if reason == "budget_exhausted":
                        return "max_turn_requests"
                    if reason == "completed":
                        if resync_text and not reply_text:
                            raise RuntimeError("daemon stream dropped text without a final reply")
                        return "end_turn"
                    raise RuntimeError(f"unknown daemon turn_end reason: {reason}")
            raise RuntimeError("stream closed before turn_end")
        finally:
            try:
                _flush(force=True)
                if reply_text and (not emitted or resync_text):
                    shown = "".join(emitted)
                    suffix = reply_text[len(shown):] if reply_text.startswith(shown) else "\n\n" + reply_text
                    if suffix:
                        self._emit_chunk(session.session_id, suffix, thought=False)
            finally:
                await frames.aclose()

    def _session_cancel(self, params: Dict[str, Any]) -> None:
        session = self._sessions.get(str(params.get("sessionId") or ""))
        if session is not None:
            session.cancel_event.set()

    # ------------------------------------------------------------------
    # session/update 发射
    # ------------------------------------------------------------------

    def _emit_chunk(self, session_id: str, text: str, thought: bool) -> None:
        update: Dict[str, Any] = {
            "sessionUpdate": "agent_thought_chunk" if thought else "agent_message_chunk",
            "content": {"type": "text", "text": text},
        }
        self._notify("session/update", {"sessionId": session_id, "update": update})

    def _emit_tool_call(self, session_id: str, frame: Dict[str, Any]) -> None:
        status = str(frame.get("status") or "")
        call_id = str(frame.get("call_id") or uuid.uuid4().hex[:8])
        name = str(frame.get("name") or "tool")
        if status == "running":
            update: Dict[str, Any] = {
                "sessionUpdate": "tool_call",
                "toolCallId": call_id,
                "title": name,
                "kind": "other",
                "status": "in_progress",
            }
        else:
            update = {
                "sessionUpdate": "tool_call_update",
                "toolCallId": call_id,
                "status": "completed" if status == "done" else "failed",
                "rawOutput": str(frame.get("result_preview") or ""),
            }
        self._notify("session/update", {"sessionId": session_id, "update": update})

    @staticmethod
    def _join_prompt(prompt: Any) -> str:
        """拼接 prompt 内容块的文本部分（其余块类型忽略）。"""
        if not isinstance(prompt, list):
            return str(prompt) if isinstance(prompt, str) else ""
        parts: List[str] = []
        for block in prompt:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text") or ""))
        return "\n".join(p for p in parts if p).strip()


# ------------------------------------------------------------------
# 就绪诊断（feishu-task-agent 启动器 traecli readiness 契约）
# ------------------------------------------------------------------

def run_doctor(daemon: Optional[DaemonClient] = None) -> int:
    """doctor --json：探测守护进程可达性，输出 checks JSON。

    退出码：0=ready（仅 info/warning），11=blocked（存在 error 项）。
    """
    client = daemon or DaemonClient(resolve_config())
    checks: List[Dict[str, str]] = [
        {
            "name": "config",
            "severity": "info",
            "message": f"daemon url: {client.config.base_url}",
        }
    ]
    try:
        asyncio.run(client.health())
        checks.append({
            "name": "daemon",
            "severity": "info",
            "message": "守护进程可达（http_api 频道健康）",
        })
        exit_code = 0
    except Exception as exc:  # noqa: BLE001 — 诊断面如实归因任意连接错误
        checks.append({
            "name": "daemon",
            "severity": "error",
            "message": f"守护进程不可达: {exc}",
            "fix": "启动 AnelfAgent 守护进程并确认 http_api 频道已启用",
        })
        exit_code = 11
    print(json.dumps({"checks": checks}, ensure_ascii=False))
    return exit_code


# ------------------------------------------------------------------
# CLI 入口
# ------------------------------------------------------------------

def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="anelf-acp",
        description=HELP_TEXT,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command")
    acp_parser = sub.add_parser("acp", help="ACP adapter subcommands")
    serve_sub = acp_parser.add_subparsers(dest="acp_command")
    # help/description 文本须保留 "acp serve" 与 "Start the ACP server" 字样
    # —— feishu-task-agent 启动器的 probe-acp 就绪探测按这两个正则判定
    serve_sub.add_parser(
        "serve",
        help="Start the ACP server",
        description="Start the ACP server (ndjson JSON-RPC over stdio)",
    )
    doctor_parser = sub.add_parser("doctor", help="Readiness diagnostics")
    doctor_parser.add_argument("--json", action="store_true", help="Output JSON checks")
    args = parser.parse_args(argv)

    if args.command == "acp" and getattr(args, "acp_command", None) == "serve":
        asyncio.run(AcpServer().run())
        return 0
    if args.command == "doctor":
        return run_doctor()
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
