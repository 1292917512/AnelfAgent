"""SSH 连接管理器 — 连接池、会话复用、状态广播。

基于 asyncssh 的结构化执行：
- connect() 双重检查锁建连（per-name Lock），keepalive 死链检测
- 建连前 TCP 快速探测：端口不通/域名错误/防火墙丢弃秒级失败并精确归因，
  不可达主机不再等满 SSH 握手超时
- connection_lost 回调置状态并广播（前端 SSE 实时刷新）
- execute() 两阶段执行：通道打开失败（命令未开始，典型为池内失效连接，
  含打开超时的静默死链）自动重连重试一次；命令执行中断开则抛
  SshCommandInterrupted 交调用方决策
- upload/download 走 SFTP

状态变更经模块级订阅者队列广播，router.py 的 SSE 端点消费。

模型可见：连接快照以 auto_connect 标记启动恢复意愿。工具结果保留退出状态、诊断输出首尾、登录身份及本会话的目录跟踪事实。
Token 影响：每个连接快照增加一个布尔字段，约数个 token，失败时附有界摘要与核查指引。
缓存影响：仅工具结果与既有动态态势更新，不修改稳定前缀，无额外远端探测。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import socket
import stat
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, cast
from weakref import WeakValueDictionary

import asyncssh

from core.config import ConfigManager, expand_env_refs, get_config_bool, get_config_int
from core.log import log
from entities._command import exit_receipt
from entities._sdk import (
    ErrorCause,
    NetworkRoute,
    ProxyMode,
    ToolCancelled,
    open_proxy_socket,
    resolve_socket_route,
    tool_error,
)
from entities._terminal import Target
from entities._working_dirs import WorkingDirectories

from .key_store import KeyStorageError
from .output import OutputWindow, drain_output
from .store import SshConfigStore, get_ssh_store
from .terminal import RemoteTerminal

# 连接状态常量
STATUS_DISCONNECTED = "disconnected"
STATUS_CONNECTING = "connecting"
STATUS_CONNECTED = "connected"
STATUS_ERROR = "error"

# 工具结果输出截断上限（字符数）
_OUTPUT_LIMIT = 8000
# 默认命令超时（秒），可被实体配置 ssh_default_timeout 覆盖
_FALLBACK_CMD_TIMEOUT = 60.0
# 会话打开阶段（命令未开始）可安全重试的异常：断线类 + 打开超时（死链）
_SESSION_OPEN_EXCS = (asyncssh.ConnectionLost, asyncssh.DisconnectError, asyncio.TimeoutError)

# 远程工作目录捕获标记（内嵌 stdout，提取后剥离，不展示给调用方）
_PWD_MARKER_BEGIN = "__ANELF_PWD_BEGIN__"
_PWD_MARKER_END = "__ANELF_PWD_END__"

# sshd 登录目录缺失横幅：远端登录用户无 home 时每条命令的 stderr 开头
# 重复出现，掩盖真实错误归因——剥离并记为连接的 home_missing 状态
_CHDIR_BANNER_RE = re.compile(r"^Could not chdir to home directory (\S+): [^\n]*\n?")


def compose_exec_command(command: str, work_dir: str, track_pwd: bool) -> str:
    """组装远端执行命令：可选 cd 前缀 + POSIX pwd 捕获尾块（保留原退出码）。

    cd 与捕获尾块同处一个 brace 组：cd 失败时整组不执行、无捕获标记
    （调用方据此清空失效目录，cd 错误原样暴露），远端 shell 以原命令
    退出码结束。未启用跟踪且未指定目录时，原样传递命令。
    """
    directory = work_dir.strip()
    if not track_pwd:
        return f"cd {shlex.quote(directory)} && {{\n{command}\n}}" if directory else command
    capture = (
        "__anelf_ec=$?\n"
        f'printf "\\n{_PWD_MARKER_BEGIN}%s{_PWD_MARKER_END}\\n" "$PWD"\n'
        "exit $__anelf_ec"
    )
    if directory:
        return f"cd {shlex.quote(directory)} && {{\n{command}\n{capture}\n}}"
    return f"{command}\n{capture}"


def extract_captured_pwd(stdout: str) -> Tuple[Optional[str], str]:
    """从 stdout 提取并剥离 pwd 捕获标记（取最后一次出现），返回 (目录, 清洗后 stdout)。

    无标记（非 POSIX 远端 / 命令提前 exit / cd 失败）返回 (None, 原文)。
    """
    begin = stdout.rfind(_PWD_MARKER_BEGIN)
    if begin < 0:
        return None, stdout
    end = stdout.find(_PWD_MARKER_END, begin)
    if end < 0:
        return None, stdout
    path = stdout[begin + len(_PWD_MARKER_BEGIN):end].strip()
    remainder = stdout[end + len(_PWD_MARKER_END):].lstrip("\n")
    cleaned = stdout[:begin].rstrip("\n")
    if remainder:
        cleaned = cleaned + ("\n" if cleaned else "") + remainder
    return (path or None), cleaned


# SSE 订阅者队列（router.py 注册），广播失败仅告警不中断
_subscribers: List[asyncio.Queue] = []


async def _probe_tcp(host: str, port: int) -> None:
    """建连前的快速 TCP 可达性探测。

    端口不通、域名解析失败、防火墙丢弃等在探测超时（ssh_probe_timeout，
    0 表示禁用）内快速失败并给出可读归因，不可达主机不再等满 SSH 握手
    超时。探测连接随即关闭，正式连接仍由 asyncssh 独立建立。
    """
    timeout = get_config_int("ssh_probe_timeout", 5)
    if timeout <= 0:
        return
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=timeout,
        )
    except asyncio.TimeoutError:
        raise ConnectionError(
            f"TCP 探测超时: {host}:{port} 无响应，主机不可达或端口被防火墙丢弃"
        ) from None
    except ConnectionRefusedError:
        raise ConnectionError(f"TCP 连接被拒绝: {host}:{port} 端口未开放") from None
    except socket.gaierror as exc:
        raise ConnectionError(f"域名解析失败: {host} ({exc})") from exc
    except OSError as exc:
        raise ConnectionError(f"TCP 连接失败: {host}:{port} ({exc})") from exc
    writer.close()
    try:
        await writer.wait_closed()
    except Exception:
        log("TCP 探测连接关闭异常（已忽略）", "DEBUG", tag="SSH")


class SshCommandInterrupted(Exception):
    """命令提交或执行期间 SSH 连接断开，执行结果未知。

    与会话建立阶段的失败不同，这类中断无法安全地自动重试——目标可能
    正在关机/重启（重连注定失败白等 connect 超时），且重跑整条命令会
    放大副作用与耗时。重试与否的决策交还调用方（AI/Web）。
    """

    def __init__(self, connection: str, reason: str, elapsed_ms: int, *,
                 stdout: str = "", stderr: str = "", truncated: bool = False) -> None:
        self.connection = connection
        self.reason = reason
        self.elapsed_ms = elapsed_ms
        self.stdout = stdout
        self.stderr = stderr
        self.truncated = truncated
        super().__init__(
            f"连接 {connection} 在命令执行中（已运行 {elapsed_ms // 1000}s）断开: {reason}"
        )


def subscribe_status() -> asyncio.Queue:
    """注册状态变更订阅者队列（SSE 端点调用）。"""
    queue: asyncio.Queue = asyncio.Queue(maxsize=128)
    _subscribers.append(queue)
    return queue


def unsubscribe_status(queue: asyncio.Queue) -> None:
    """注销状态变更订阅者队列。"""
    if queue in _subscribers:
        _subscribers.remove(queue)


class ManagedConnection:
    """单个 SSH 连接的生命周期状态。"""

    def __init__(self, name: str) -> None:
        self.name = name
        self.conn: Optional[asyncssh.SSHClientConnection] = None
        self.routes: dict[tuple[str | None, ...], asyncssh.SSHClientConnection] = {}
        self.proxy_mode: ProxyMode = "direct"
        self.status: str = STATUS_DISCONNECTED
        self.last_error: str = ""
        self.connected_at: int = 0
        self.last_used_at: int = 0
        self.directories = WorkingDirectories()
        # 远端登录目录缺失路径（sshd chdir 横幅检出；空 = 正常或未知）
        self.home_missing: str = ""

    def snapshot(self, profile: Optional[Dict[str, Any]] = None, is_default: bool = False,
                 *, scope: str | None = None) -> Dict[str, Any]:
        """生成状态快照（供 API / 上下文注入，不含凭据）。"""
        return {
            "name": self.name,
            "host": profile.get("host", "") if profile else "",
            "port": profile.get("port", 22) if profile else 22,
            "username": profile.get("username", "") if profile else "",
            "description": profile.get("description", "") if profile else "",
            "status": self.status,
            "auto_connect": bool(profile and profile.get("auto_connect") is True),
            "proxy_mode": self.proxy_mode,
            "last_error": self.last_error,
            "connected_at": self.connected_at,
            "last_used_at": self.last_used_at,
            "is_default": is_default,
            "work_dir": self.directories.current(scope).path if get_config_bool("ssh_work_dir_tracking", True) else "",
            "home_missing": self.home_missing,
        }


def _broadcast_status(manager: "SshConnectionManager", name: str, event: str) -> None:
    """向所有订阅者推送状态变更事件。"""
    snapshot = manager.get_snapshot(name, scope="_global")
    if snapshot is None:
        return
    payload = {"event": event, "name": name, "connection": snapshot}
    for queue in list(_subscribers):
        try:
            queue.put_nowait(payload)
        except asyncio.QueueFull:
            log("SSH 状态订阅队列已满，丢弃事件", "DEBUG", tag="SSH")


class _ClientHandler(asyncssh.SSHClient):
    """连接事件处理器：connection_lost 时置状态并广播。"""

    def __init__(self, manager: "SshConnectionManager", name: str) -> None:
        self._manager = manager
        self._name = name
        self._conn: asyncssh.SSHClientConnection | None = None

    def connection_made(self, conn: asyncssh.SSHClientConnection) -> None:
        self._conn = conn

    def connection_lost(self, exc: Optional[Exception]) -> None:
        managed = self._manager._connections.get(self._name)
        if managed is None:
            return
        managed.routes = {key: conn for key, conn in managed.routes.items() if conn is not self._conn}
        if managed.conn is not self._conn:
            return
        if exc is None:
            managed.status = STATUS_DISCONNECTED
            managed.last_error = ""
        else:
            managed.status = STATUS_ERROR
            managed.last_error = str(exc)[:200]
            log(f"SSH 连接异常断开: {self._name} - {exc}", "WARNING", tag="SSH")
        managed.conn = None
        _broadcast_status(self._manager, self._name, "status")


class SshConnectionManager:
    """SSH 连接池管理器（进程内单例，经 get_ssh_manager() 获取）。"""

    def __init__(self, store: Optional[SshConfigStore] = None) -> None:
        self._store = store or get_ssh_store()
        self._connections: Dict[str, ManagedConnection] = {}
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._restoring: dict[str, asyncio.Task[None]] = {}

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------

    def _get_lock(self, name: str) -> asyncio.Lock:
        lock = self._locks.get(name)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[name] = lock
        return lock

    def _managed(self, name: str) -> ManagedConnection:
        managed = self._connections.get(name)
        if managed is None:
            managed = ManagedConnection(name)
            self._connections[name] = managed
        return managed

    def get_snapshot(self, name: str, *, scope: str | None = None) -> Optional[Dict[str, Any]]:
        """返回指定连接的状态快照（含配置元信息，不含凭据）。"""
        profile = self._store.get(name)
        if profile is None and name not in self._connections:
            return None
        managed = self._managed(name)
        return managed.snapshot(profile, is_default=(self._store.get_default_name() == name), scope=scope)

    def list_statuses(self, *, scope: str | None = None) -> List[Dict[str, Any]]:
        """返回所有已配置连接的状态快照列表。"""
        default_name = self._store.get_default_name()
        results: List[Dict[str, Any]] = []
        for profile in self._store.list_profiles():
            name = str(profile["name"])
            managed = self._managed(name)
            results.append(managed.snapshot(profile, is_default=(name == default_name), scope=scope))
        return results

    def resolve_name(self, name: str) -> str:
        """解析目标连接名：空则用默认连接，无配置抛 ValueError（对外公开）。"""
        return self._resolve_name(name)

    def _resolve_name(self, name: str) -> str:
        """解析目标连接名：空则用默认连接，无配置抛 ValueError。"""
        target = name.strip() if name else self._store.get_default_name()
        if not target:
            raise ValueError("未配置任何 SSH 连接，请先通过 ssh_add 或 Web 面板添加")
        return target

    # ------------------------------------------------------------------
    # 连接生命周期
    # ------------------------------------------------------------------

    def start(self) -> None:
        """后台恢复上次开启的连接，限制同时握手数，不阻塞其他组件启动。"""
        slots = asyncio.Semaphore(4)
        for profile in self._store.list_profiles():
            name = profile["name"]
            if profile.get("auto_connect") is True and name not in self._restoring:
                self._restoring[name] = asyncio.create_task(self._restore(name, slots), name=f"ssh.restore.{name}")

    async def _restore(self, name: str, slots: asyncio.Semaphore) -> None:
        """按当前网络策略恢复一条连接，单个主机离线不影响其他连接。"""
        try:
            async with slots:
                await self.connect(name)
        except Exception as exc:
            log(f"SSH 启动恢复失败: {name} - {exc}", "WARNING", tag="SSH")
        finally:
            self._restoring.pop(name, None)

    async def _cancel_restore(self, *names: str) -> None:
        """取消正在等待或握手的启动任务，避免主动断开后连接重新上线。"""
        tasks = [task for name in names if (task := self._restoring.pop(name, None))]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def connect(self, name: str, proxy_mode: ProxyMode | None = None) -> Dict[str, Any]:
        """建立连接（已连接则直接返回），返回状态快照。"""
        requested = proxy_mode if proxy_mode is not None else str(ConfigManager.get("ssh_proxy_mode", "direct"))
        if requested not in {"direct", "system", "proxy"}:
            raise ValueError("SSH proxy_mode 须为 direct、system 或 proxy")
        mode: ProxyMode = "proxy" if requested == "proxy" else "system" if requested == "system" else "direct"
        async with self._get_lock(name):
            profile = self._store.get(name)
            if profile is None:
                raise ValueError(f"连接不存在: {name}")
            route = resolve_socket_route(str(profile["host"]), int(profile.get("port", 22)), mode)
            managed = self._managed(name)
            if cached := managed.routes.get(route.proxies):
                managed.last_error = ""
                managed.conn, managed.proxy_mode = cached, mode
                managed.status = STATUS_CONNECTED
                return managed.snapshot(profile, self._store.get_default_name() == name)

            managed.status = STATUS_CONNECTING
            managed.last_error = ""
            _broadcast_status(self, name, "status")
            try:
                conn = await self._create_connection(profile, route)
                if profile.get("auto_connect") is not True:
                    try:
                        await self._store.set_auto_connect(name, True)
                    except (Exception, asyncio.CancelledError):
                        conn.close()
                        await conn.wait_closed()
                        raise
                    profile["auto_connect"] = True
            except asyncio.CancelledError:
                managed.status = STATUS_CONNECTED if managed.conn is not None else STATUS_DISCONNECTED
                _broadcast_status(self, name, "status")
                raise
            except Exception as exc:
                managed.status = STATUS_ERROR
                managed.last_error = str(exc)[:200]
                _broadcast_status(self, name, "status")
                log(f"SSH 连接失败: {name}@{profile.get('host')} - {exc}", "WARNING", tag="SSH")
                # 按语义保留异常类型：认证失败（重试无意义）与本地文件缺失
                # 不与网络失败混为一谈，调用方按 cause 精确决策
                if isinstance(exc, asyncssh.PermissionDenied):
                    raise PermissionError(f"SSH 认证失败: {exc}") from exc
                if isinstance(exc, (FileNotFoundError, KeyStorageError, ValueError)):
                    raise
                detail = str(exc).strip() or type(exc).__name__
                raise ConnectionError(f"连接 {name} 失败: {detail}") from exc

            managed.conn = conn
            managed.routes[route.proxies] = conn
            managed.proxy_mode = mode
            managed.status = STATUS_CONNECTED
            managed.connected_at = int(time.time() * 1000)
            managed.last_used_at = managed.connected_at
            managed.home_missing = ""
            _broadcast_status(self, name, "status")
            log(f"SSH 已连接: {name} ({profile.get('username')}@{profile.get('host')}:{profile.get('port')})", tag="SSH")
            return managed.snapshot(profile, self._store.get_default_name() == name)

    async def _create_connection(self, profile: Dict[str, Any], route: NetworkRoute) -> asyncssh.SSHClientConnection:
        """按显式路由建立 SSH 连接，直连先探测 TCP，代理先建立隧道。"""
        key_ref = str(profile.get("key_ref") or "")
        passphrase = str(profile.get("passphrase") or "")
        key_path = str(profile.get("key_path", "")).strip()
        key_path = os.path.expanduser(key_path) if key_path else ""
        if key_path and not os.path.exists(key_path):
            raise FileNotFoundError(f"私钥文件不存在: {key_path}")

        host = str(profile["host"])
        port = int(profile.get("port", 22))

        keepalive = get_config_int("ssh_keepalive_interval", 30)

        kwargs: Dict[str, Any] = {
            "config": None, "proxy_command": None, "tunnel": None,
            "username": profile.get("username", ""),
            "keepalive_interval": keepalive,
            "keepalive_count_max": 3,
            "encoding": "utf-8",
            "errors": "replace",
            "client_factory": lambda: _ClientHandler(self, str(profile["name"])),
        }
        # 默认信任所有主机（known_hosts=None，适合内网/自管服务器）；
        # 开启校验时不传该参数，走 asyncssh 默认行为（读取 ~/.ssh/known_hosts）
        if not get_config_bool("ssh_verify_host_key", False):
            kwargs["known_hosts"] = None
        if key_ref:
            kwargs["client_keys"] = [await self._store.load_private_key(key_ref)]
        elif key_path:
            kwargs["client_keys"] = [key_path]
            if phrase := expand_env_refs(passphrase):
                kwargs["passphrase"] = phrase
        elif password := expand_env_refs(profile.get("password", "")):
            kwargs["password"] = password

        connect_timeout = get_config_int("ssh_connect_timeout", 15)
        for index, proxy in enumerate(route.proxies):
            sock = None
            try:
                budget = min(connect_timeout, route.connect_timeout) if index + 1 < len(route.proxies) else connect_timeout
                async with asyncio.timeout(budget):
                    if proxy:
                        sock = await open_proxy_socket(host, port, proxy, timeout=budget)
                    else:
                        await _probe_tcp(host, port)
                    connection = await asyncssh.connect(host, port, sock=sock, **kwargs)
                    sock = None
                    return connection
            except (OSError, asyncio.TimeoutError) as exc:
                if index + 1 == len(route.proxies):
                    if isinstance(exc, asyncio.TimeoutError):
                        raise ConnectionError(f"SSH 建连或握手超时: {host}:{port} 超过 {budget:g}s") from None
                    raise
            finally:
                if sock is not None:
                    sock.close()
        raise ConnectionError(f"无法连接 SSH 目标 {host}:{port}")

    async def disconnect(self, name: str) -> None:
        """主动断开同时取消以后启动时的恢复，即使当前主机已离线。"""
        await self._cancel_restore(name)
        async with self._get_lock(name):
            try:
                await self._store.set_auto_connect(name, False)
            finally:
                await self._close_connection(name)

    async def _close_connection(self, name: str) -> None:
        """仅释放连接池中的会话，不改动启动设置。"""
        managed = self._connections.get(name)
        if managed is None:
            return
        # 显式断开同时使在途回执失效，包括底层连接已经自行关闭的情形。
        managed.directories.clear()
        if managed.conn is None and not managed.routes:
            managed.status = STATUS_DISCONNECTED
            managed.last_error = ""
            _broadcast_status(self, name, "status")
            return
        connections = set(managed.routes.values())
        if managed.conn is not None:
            connections.add(managed.conn)
        managed.conn = None
        managed.routes.clear()
        managed.status = STATUS_DISCONNECTED
        managed.last_error = ""
        try:
            for conn in connections:
                conn.close()
            await asyncio.gather(*(conn.wait_closed() for conn in connections))
        except Exception as exc:
            log(f"SSH 关闭连接异常（已忽略）: {name} - {exc}", "DEBUG", tag="SSH")
        _broadcast_status(self, name, "status")
        log(f"SSH 已断开: {name}", tag="SSH")

    async def close_all(self) -> None:
        """停机时先回收启动任务，再关闭连接，保留下一次启动的恢复设置。"""
        await self._cancel_restore(*self._restoring)
        for name in list(self._connections):
            await self._close_connection(name)

    # ------------------------------------------------------------------
    # 命令执行与文件传输
    # ------------------------------------------------------------------

    async def _ensure_connected(self, name: str, proxy_mode: ProxyMode | None = None) -> asyncssh.SSHClientConnection:
        """获取活跃连接，未连接则建连。"""
        await self.connect(name, proxy_mode)
        managed = self._managed(name)
        assert managed.conn is not None
        return managed.conn

    async def open_terminal(self, target: Target) -> RemoteTerminal:
        """复用连接路由，仅在显式打开时建立 PTY，断线不接管其他通道。"""
        conn = await self._ensure_connected(target.name, target.route)
        return await RemoteTerminal.open(conn)

    async def _open_process(
        self, conn: asyncssh.SSHClientConnection, command: str, target: str,
    ) -> asyncssh.SSHClientProcess[bytes]:
        """只在执行请求尚不可能发出时允许上层重试。

        AsyncSSH 在通道确认后、发送 exec 请求前调用 session_factory。
        create_process 返回时已经等过远端确认，无法据它的异常判断是否已执行。
        """
        started = time.monotonic()
        pending: asyncssh.SSHClientProcess[bytes] | None = None

        def factory() -> asyncssh.SSHClientProcess[bytes]:
            nonlocal pending
            pending = asyncssh.SSHClientProcess()
            return pending

        try:
            async with asyncio.timeout(get_config_int("ssh_connect_timeout", 15)):
                channel, session = await conn.create_session(factory, command, request_pty=False, encoding=None)
                channel.write_eof()
                # create_session 返回的 session 就是 factory 创建的实例。
                return cast(asyncssh.SSHClientProcess[bytes], session)
        except asyncio.CancelledError:
            if pending is not None:
                pending.close()
                raise ToolCancelled(tool_error(
                    "已停止等待 SSH 执行确认，远端命令可能已提交", cause=ErrorCause.USER_CANCEL,
                    retryable=False, outcome="unknown", cancelled=True, connection=target,
                )) from None
            raise
        except _SESSION_OPEN_EXCS as exc:
            if pending is None:
                raise
            pending.close()
            raise SshCommandInterrupted(target, "远端执行确认中断，命令可能已提交",
                                        int((time.monotonic() - started) * 1000)) from exc

    async def execute(
        self,
        command: str,
        name: str = "",
        timeout: float = 0,
        work_dir: str = "",
        proxy_mode: ProxyMode | None = None,
        raw: bool = False,
        expected: tuple[int, ...] = (),
    ) -> Dict[str, Any]:
        """在指定（或默认）连接上执行命令，返回结构化结果。

        两阶段语义决定断线时的处理：
        - 通道打开失败：命令尚未开始（典型为连接池内的失效连接），
          重置状态、重建连接后完整重试一次；
        - 执行中断开：命令已被中途掐断、结果不可知，抛
          SshCommandInterrupted 立即返回，不重试。

        结果包含退出码、输出、登录身份、请求目录与已确认目录。预期范围外的
        退出码附错误摘要，不推断命令整体是否回滚或用户是否有 sudo 权限。

        Raises:
            SshCommandInterrupted: 命令执行中连接断开（含对端关机/网络中断）。
        """
        if raw and work_dir.strip():
            raise ValueError("原样执行不能同时指定 work_dir，请用远端 shell 语法在命令中选择目录")
        target = self._resolve_name(name)
        conn = await self._ensure_connected(target, proxy_mode)
        managed = self._managed(target)
        profile = self._store.get(target) or {}
        route_mode = managed.proxy_mode
        effective_timeout = timeout or get_config_int("ssh_default_timeout", int(_FALLBACK_CMD_TIMEOUT))
        # 远程工作目录跟踪（ssh_work_dir_tracking，POSIX pwd 捕获）：
        # 显式 work_dir 优先，其次上次捕获的持久目录，cd 因此对后续命令生效
        track_pwd = not raw and get_config_bool("ssh_work_dir_tracking", True)
        if not track_pwd and not raw:
            managed.directories.clear()
        cursor = managed.directories.begin() if track_pwd else None
        effective_dir = work_dir.strip() or (cursor.path if cursor else "")
        full_command = compose_exec_command(command, effective_dir, track_pwd)

        def _mark_disconnected() -> None:
            managed = self._managed(target)
            managed.routes = {key: item for key, item in managed.routes.items() if item is not conn}
            if managed.conn is conn:
                managed.conn = None
                managed.status = STATUS_DISCONNECTED
            _broadcast_status(self, target, "status")

        # 只重试一次尚未建立通道的死连接，执行确认丢失由调用方核实。
        for attempt in range(2):
            try:
                process = await self._open_process(conn, full_command, target)
                break
            except SshCommandInterrupted as exc:
                if not isinstance(exc.__cause__, TimeoutError):
                    _mark_disconnected()
                raise
            except _SESSION_OPEN_EXCS as exc:
                if isinstance(exc, TimeoutError):
                    conn.close()
                _mark_disconnected()
                if attempt:
                    detail = str(exc).strip() or type(exc).__name__
                    raise ConnectionError(f"重连后仍无法建立会话: {detail}") from exc
                log(f"SSH 通道打开失败，重连后重试: {target} - {exc}", "DEBUG", tag="SSH")
                conn = await self._ensure_connected(target, proxy_mode)

        # 阶段二：等待命令完成。此阶段断线 = 命令被中途掐断，立即上抛。
        started = time.monotonic()
        out, err = OutputWindow(_OUTPUT_LIMIT), OutputWindow(_OUTPUT_LIMIT // 2)
        timed_out = False
        cancelled = False
        try:
            async with asyncio.timeout(effective_timeout):
                await drain_output(process, out, err)
        except asyncio.CancelledError:
            process.close()
            cancelled = True
        except TimeoutError:
            # 关闭通道不能证明远端进程已停止。保留进度，禁止自动重放。
            process.close()
            timed_out = True
        except (asyncssh.ConnectionLost, asyncssh.DisconnectError) as exc:
            _mark_disconnected()
            partial = out.decode()
            if track_pwd:
                _, partial = extract_captured_pwd(partial)
            stdout, out_cut = out.preview(partial)
            stderr, err_cut = err.preview(err.decode())
            raise SshCommandInterrupted(
                connection=target,
                reason=str(exc),
                elapsed_ms=int((time.monotonic() - started) * 1000),
                stdout=stdout, stderr=stderr, truncated=out_cut or err_cut,
            ) from exc
        except Exception:
            process.close()
            raise

        current = managed.conn is conn
        if current:
            managed.last_used_at = int(time.time() * 1000)
        stdout = out.decode()
        stderr = err.decode()
        exit_code = None if timed_out or cancelled else process.returncode
        banner = _CHDIR_BANNER_RE.match(stderr)
        if banner:
            if current:
                managed.home_missing = banner.group(1)
            stderr = stderr[banner.end():]
        elif current and managed.home_missing and exit_code is not None:
            # 每条命令都是新会话：横幅消失即登录目录已修复
            managed.home_missing = ""
        confirmed_dir = ""
        if track_pwd:
            # 先提取捕获标记再截断（标记在 stdout 尾部，截断会误切）
            captured, stdout = extract_captured_pwd(stdout)
            if exit_code is not None:
                confirmed_dir = captured or ""
                # 切换网络路由时原连接可能仍在池中，按本次派发归属核验。
                if cursor and (current or conn in managed.routes.values()):
                    managed.directories.confirm(cursor, confirmed_dir)
        stdout, out_cut = out.preview(stdout)
        stderr, err_cut = err.preview(stderr)
        payload: dict[str, Any] = {
            "exit_code": exit_code,
            "stdout": stdout,
            "stderr": stderr,
            "connection": target,
            "truncated": out_cut or err_cut,
            "work_dir": confirmed_dir,
            "requested_work_dir": effective_dir,
            "work_dir_tracking": track_pwd,
            "login_user": profile.get("username", ""),
            "host": profile.get("host", ""),
            "proxy_mode": route_mode,
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        }
        if exit_code is None:
            message, cause = "SSH 通道关闭，未收到退出状态", ErrorCause.NETWORK
            if timed_out:
                message, cause = f"SSH 命令超过 {effective_timeout:g} 秒", ErrorCause.TIMEOUT
            elif cancelled:
                message, cause = "已停止等待 SSH 命令，远端结果未确认", ErrorCause.USER_CANCEL
            failure = tool_error(
                message, cause=cause, ok=False, cancelled=cancelled or None,
                outcome="unknown", retryable=False, timed_out=timed_out,
                hint="输出可能不完整，远端命令可能仍在执行或已部分生效。先核对目标状态，再决定是否继续。",
                **payload,
            )
            if cancelled:
                raise ToolCancelled(failure)
            return json.loads(failure)
        payload = exit_receipt(payload, exit_code, expected)
        if not payload["ok"]:
            payload["hint"] = ("SSH 已收到远端退出状态，命令可能部分生效。"
                               "结合 stdout/stderr 核对失败步骤和目标状态，再决定是否修正或重试。")
        return payload

    async def run_capture(self, name: str, command: str, timeout: float = 15.0) -> Optional[str]:
        """在已建连的连接上运行辅助采集命令，返回 stdout（未连接/失败返回 None，静默）。

        供态势注入的远程文档读取等旁路采集使用：不自动建连、不改状态、
        不占用主执行路径的断线重试语义。
        """
        managed = self._connections.get(name)
        if managed is None or managed.status != STATUS_CONNECTED or managed.conn is None:
            return None
        try:
            async with asyncio.timeout(timeout):
                process = await self._open_process(managed.conn, command, name)
                out = OutputWindow(65536)
                try:
                    await drain_output(process, out, OutputWindow(1024))
                finally:
                    process.close()
                text, truncated = out.preview(out.decode())
                # 文档依赖完整的边界标记，禁止将不相邻的片段拼成一份文档。
                return text if not truncated and process.returncode == 0 else None
        except Exception as exc:
            log(f"SSH 辅助采集命令失败（已忽略）: {name} - {exc}", "DEBUG", tag="SSH")
            return None

    async def upload(self, local_path: str, remote_path: str, name: str = "", proxy_mode: ProxyMode | None = None) -> Dict[str, Any]:
        """经 SFTP 上传本地文件到远程。"""
        target = self._resolve_name(name)
        if not os.path.isfile(local_path):
            raise FileNotFoundError(f"本地文件不存在: {local_path}")
        conn = await self._ensure_connected(target, proxy_mode)
        sftp = await conn.start_sftp_client()
        try:
            await sftp.put(local_path, remote_path)
        finally:
            sftp.exit()
        self._managed(target).last_used_at = int(time.time() * 1000)
        size = os.path.getsize(local_path)
        log(f"SSH 上传完成: {local_path} → {target}:{remote_path} ({size} bytes)", tag="SSH")
        return {"ok": True, "connection": target, "local_path": local_path,
                "remote_path": remote_path, "size": size}

    async def download(self, remote_path: str, local_path: str, name: str = "", proxy_mode: ProxyMode | None = None) -> Dict[str, Any]:
        """在目标卷暂存 SFTP 下载，完整读取后才替换原文件。"""
        target = self._resolve_name(name)
        if not local_path or not remote_path:
            raise ValueError("需要指定远程文件路径和本地保存路径")
        dest = Path(local_path).resolve()
        if dest.is_dir():
            filename = Path(remote_path).name
            if not filename or filename == "..":
                raise ValueError("下载到目录时需指定远程文件名")
            dest = dest / filename
            local_path = str(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        conn = await self._ensure_connected(target, proxy_mode)
        with tempfile.TemporaryDirectory(prefix=".sftp-", dir=dest.parent) as staging:
            pending = Path(staging) / "data"
            sftp = await conn.start_sftp_client()
            try:
                # 禁用稀疏复制，让 AsyncSSH 校验实际读取字节数与远端声明相符。
                await sftp.get(remote_path, str(pending), sparse=False)
            finally:
                sftp.exit()
            size = pending.stat().st_size
            if dest.exists():
                pending.chmod(stat.S_IMODE(dest.stat().st_mode))
            pending.replace(dest)
        self._managed(target).last_used_at = int(time.time() * 1000)
        log(f"SSH 下载完成: {target}:{remote_path} → {local_path} ({size} bytes)", tag="SSH")
        return {"ok": True, "connection": target, "remote_path": remote_path,
                "local_path": local_path, "size": size}

    # ------------------------------------------------------------------
    # 配置变更（委托 store，清理关联连接状态）
    # ------------------------------------------------------------------

    async def save_profile(self, fields: dict[str, Any], *, update_name: str = "") -> dict[str, Any]:
        """仅指定 update_name 才编辑，变更目标或凭据后使各路由的旧会话失效。"""
        name = update_name or str(fields["name"]).strip()
        async with self._get_lock(name):
            existing = self._store.get(name)
            if update_name and existing is None:
                raise KeyError(name)
            profile = await self._store.save(fields, rename_from=update_name)
            if name != profile["name"]:
                await self.forget(name)
            elif existing and any(
                existing.get(key, "") != profile.get(key, "")
                for key in ("host", "port", "username", "password", "key_path", "key_ref", "passphrase")
            ):
                await self._cancel_restore(name)
                await self._close_connection(name)
            return profile

    async def forget(self, name: str) -> None:
        """断开连接并移出连接池（不改动 store 配置，供重命名等场景）。"""
        await self._cancel_restore(name)
        await self._close_connection(name)
        self._connections.pop(name, None)

    async def remove_profile(self, name: str) -> bool:
        """删除连接配置并关闭对应连接。"""
        async with self._get_lock(name):
            if not await self._store.delete(name):
                return False
            await self.forget(name)
            return True


_manager_instance: Optional[SshConnectionManager] = None


def get_ssh_manager() -> SshConnectionManager:
    """获取 SshConnectionManager 单例。"""
    global _manager_instance
    if _manager_instance is None:
        _manager_instance = SshConnectionManager()
    return _manager_instance
