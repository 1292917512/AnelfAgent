"""异步子进程资源边界：调用方决定预算与输出策略，退出前回收拥有的进程树。"""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from core.async_helper import finish_owned
from core.windows_process import WindowsProcessJob


def isolation_options() -> dict[str, Any]:
    """在启动前建立独立进程组，Windows 使用隐藏窗口和后续 Job 归属。"""
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {"start_new_session": True}


def _only_zombies(pgid: int) -> bool:
    """仅在已确认该组存在且每个成员都结束时成立，无法核对时保留原错误。"""
    import psutil

    getpgid = getattr(os, "getpgid", None)
    if getpgid is None:
        return False
    try:
        # 组长的 PID 已知。退出后 getpgid 可能先返回 ESRCH，而进程表仍保留僵尸记录。
        if psutil.Process(pgid).status() != psutil.STATUS_ZOMBIE:
            return False
        for pid in psutil.pids():
            try:
                if pid <= 0 or pid == pgid or getpgid(pid) != pgid:
                    continue
                if psutil.Process(pid).status() != psutil.STATUS_ZOMBIE:
                    return False
            except (ProcessLookupError, psutil.NoSuchProcess):
                continue
    except (OSError, psutil.Error):
        return False
    return True


def signal_process_group(pgid: int, sig: int) -> None:
    """向独立 POSIX 进程组发信号。仅剩僵尸进程的组在部分系统上返回 EPERM。"""
    killpg = getattr(os, "killpg", None)
    if killpg is None or pgid <= 1:
        raise ValueError("需要独立的 POSIX 进程组")
    try:
        killpg(pgid, sig)
    except PermissionError:
        if not _only_zombies(pgid):
            raise


class OwnedProcess:
    """非交互子进程的唯一所有者。前后台共用，等待线程和取消线程可同时收尾。"""

    def __init__(self, command: str | list[str], **kwargs: Any) -> None:
        self._lock = threading.Lock()
        self._closed = False
        self._job: WindowsProcessJob | None = None
        self.proc: subprocess.Popen[bytes] = subprocess.Popen(
            command, shell=isinstance(command, str), stdin=subprocess.DEVNULL,
            **isolation_options(), **kwargs,
        )
        if os.name == "nt" and self.proc.poll() is None:
            try:
                self._job = WindowsProcessJob(self.proc.pid)
            except OSError:
                # 极短的命令可能在 Job 绑定前已经退出。
                if self.proc.poll() is None:
                    self.proc.kill()
                    self.proc.wait()
                    raise

    def close(self) -> None:
        """关闭已拥有的完整进程组，包括父 Shell 先于子进程退出的情况。"""
        with self._lock:
            if self._closed:
                return
            if self._job is not None:
                self._job.close()
            elif sys.platform != "win32":
                try:
                    signal_process_group(self.proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            self.proc.wait(timeout=5)
            self._closed = True


async def terminate_process_tree(proc: asyncio.subprocess.Process, job: WindowsProcessJob | None = None) -> None:
    """回收由独立进程组创建的子进程，等待退出后再释放流和产物。"""
    try:
        if job is not None:
            job.close()
        elif sys.platform == "win32" and proc.returncode is None:
            killer = await asyncio.create_subprocess_exec(
                "taskkill", "/F", "/T", "/PID", str(proc.pid),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            try:
                await asyncio.wait_for(killer.wait(), 5)
            except TimeoutError:
                killer.kill()
                await killer.wait()
            if proc.returncode is None:
                proc.kill()
        elif sys.platform != "win32":
            signal_process_group(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        if proc.returncode is None:
            proc.kill()
    async def discard(stream: asyncio.StreamReader | None) -> None:
        if stream is not None:
            while await stream.read(65536):
                pass

    await asyncio.gather(proc.wait(), discard(proc.stdout), discard(proc.stderr))


@asynccontextmanager
async def managed_process(*command: str, shell: bool = False, **kwargs: Any) -> AsyncIterator[asyncio.subprocess.Process]:
    """独立进程组与隐藏窗口；创建、运行或读取被取消时均完成资源回收。"""
    for option, value in isolation_options().items():
        kwargs[option] = kwargs.get(option, 0) | value if option == "creationflags" else value
    if shell and len(command) != 1:
        raise ValueError("Shell 执行需要一条完整命令")

    async def create() -> tuple[asyncio.subprocess.Process, WindowsProcessJob | None]:
        proc = (await asyncio.create_subprocess_shell(command[0], **kwargs) if shell
                else await asyncio.create_subprocess_exec(*command, **kwargs))
        try:
            job = WindowsProcessJob(proc.pid) if os.name == "nt" and proc.returncode is None else None
        except OSError:
            await terminate_process_tree(proc)
            raise
        return proc, job

    creation = asyncio.create_task(create())
    try:
        proc, job = await asyncio.shield(creation)
    except asyncio.CancelledError:
        async def reclaim_creation() -> None:
            child, child_job = await creation
            await terminate_process_tree(child, child_job)

        await finish_owned(asyncio.create_task(reclaim_creation()))
        raise
    try:
        yield proc
    finally:
        await finish_owned(asyncio.create_task(terminate_process_tree(proc, job)))
