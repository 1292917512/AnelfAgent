"""MCP stdio 启动清理，仅在存在进程收养语义的 POSIX 主机上运行。

由 init 收养只是候选条件。配置中的完整参数、Anelf 启动标记与进程身份
必须同时匹配。Windows 进程树由传输层的 Job Object 和 SDK 负责回收。
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Collection, Iterable, Sequence

import psutil

from core.log import log

from .config import MCPServerConfig

_POSIX = os.name == "posix"
Command = tuple[str, ...]


def stdio_command_signatures(servers: Sequence[MCPServerConfig]) -> set[Command]:
    """保留参数边界，含已停用的 stdio 服务，以便清理其历史残留。"""
    signatures: set[Command] = set()
    for srv in servers:
        if not isinstance(srv.command, str) or not srv.command or (srv.transport or "stdio") != "stdio":
            continue
        # 手写配置直接进入数据类。无效参数留给单个服务的连接流程报错。
        if isinstance(srv.args, list) and all(isinstance(arg, str) for arg in srv.args):
            signatures.add((srv.command, *srv.args))
    return signatures


def select_orphan_roots(
    procs: Iterable[psutil.Process], signatures: Collection[Command], own_pid: int,
) -> list[psutil.Process]:
    """先筛父进程，仅为候选读取命令行，精确命中后再核对启动标记。"""
    roots: list[psutil.Process] = []
    for proc in procs:
        try:
            if proc.pid <= 1 or proc.pid == own_pid or proc.ppid() != 1:
                continue
            if proc.status() == psutil.STATUS_ZOMBIE or tuple(proc.cmdline()) not in signatures:
                continue
            if proc.environ().get("ANELF_MCP_STDIO") == "1" and proc.is_running():
                roots.append(proc)
        except (psutil.Error, OSError, NotImplementedError):
            # 无权读取、进程刚刚消失或平台无法确认来源时保留该进程。
            continue
    return roots


def _terminate_trees(roots: Sequence[psutil.Process], own_pid: int) -> list[int]:
    """复用带创建时间的进程对象，所有残留进程树共用一次退出等待。"""
    swept: list[int] = []
    pending: list[psutil.Process] = []
    for root in roots:
        try:
            children = root.children(recursive=True)
            if any(child.pid == own_pid for child in children) or not root.is_running():
                continue
            root.terminate()
        except (psutil.Error, OSError):
            continue
        swept.append(root.pid)
        pending.append(root)
        for child in children:
            try:
                child.terminate()
                pending.append(child)
            except (psutil.Error, OSError) as exc:
                log(f"MCP 子进程已退出或无法终止 pid={child.pid}: {exc}", "DEBUG", tag="MCP")

    if pending:
        _, alive = psutil.wait_procs(pending, timeout=1.5)
        for proc in alive:
            try:
                proc.kill()
            except (psutil.Error, OSError) as exc:
                log(f"MCP 残留进程回收失败 pid={proc.pid}: {exc}", "DEBUG", tag="MCP")
    return swept


def sweep_orphaned_stdio_servers(signatures: Collection[Command]) -> list[int]:
    """启动前尽力清理历史残留，扫描失败不阻止新的 MCP 连接。"""
    # 宿主本身是 PID 1 时，无法用父进程号区分直属子进程和收养进程。
    own_pid = os.getpid()
    if not _POSIX or not signatures or own_pid == 1:
        return []
    try:
        roots = select_orphan_roots(psutil.process_iter(), signatures, own_pid)
        return _terminate_trees(roots, own_pid)
    except Exception as exc:
        log(f"MCP 残留进程清理失败: {exc}", "DEBUG", tag="MCP")
        return []


async def sweep_orphans_async(signatures: Collection[Command]) -> list[int]:
    """无可用清理机制或未配置 stdio 时不向线程池提交扫描。"""
    if not _POSIX or not signatures:
        return []
    return await asyncio.to_thread(sweep_orphaned_stdio_servers, signatures)
