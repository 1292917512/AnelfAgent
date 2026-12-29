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
from core.windows_process import CREATE_SUSPENDED, WindowsProcessJob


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


class ProcessGroup:
    """独立进程组的关闭句柄。管道和退出确认由持有进程的调用方负责。"""

    @staticmethod
    def prepare(options: dict[str, Any]) -> None:
        """启动和接管成对使用，工作负载运行前必须完成进程树归属。"""
        isolation = isolation_options()
        if "creationflags" in isolation:
            isolation["creationflags"] |= options.get("creationflags", 0) | CREATE_SUSPENDED
        options.update(isolation)

    def __init__(self, pid: int, *, resume: bool = True) -> None:
        self._pid = pid
        self._job = WindowsProcessJob(pid, resume=resume) if os.name == "nt" else None
        self._closed = False

    def close(self) -> None:
        """即使组长已退出，也回收其余成员。关闭成功后不再对旧组号发信号。"""
        if self._closed:
            return
        if self._job is not None:
            self._job.close()
        elif sys.platform != "win32":
            try:
                signal_process_group(self._pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        self._closed = True


class OwnedProcess:
    """非交互子进程的唯一所有者。前后台共用，等待线程和取消线程可同时收尾。"""

    def __init__(self, command: str | list[str], **kwargs: Any) -> None:
        self._lock = threading.Lock()
        self._closed = False
        ProcessGroup.prepare(kwargs)
        self.proc: subprocess.Popen[bytes] = subprocess.Popen(
            command, shell=isinstance(command, str), stdin=subprocess.DEVNULL, **kwargs,
        )
        try:
            self._group = ProcessGroup(self.proc.pid)
        except Exception:
            if self.proc.poll() is None:
                self.proc.kill()
            self.proc.wait()
            raise

    def close(self) -> None:
        """关闭已拥有的完整进程组，包括父 Shell 先于子进程退出的情况。"""
        with self._lock:
            if self._closed:
                return
            self._group.close()
            self.proc.wait(timeout=5)
            self._closed = True


async def terminate_process_tree(proc: asyncio.subprocess.Process, job: WindowsProcessJob | ProcessGroup | None = None) -> None:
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


async def spawn_owned_process(
    *command: str, shell: bool = False, **kwargs: Any,
) -> tuple[asyncio.subprocess.Process, ProcessGroup]:
    """创建独立进程树并保护启动期取消。自管管道的调用方接管进程与组句柄的回收。"""
    ProcessGroup.prepare(kwargs)
    if shell and len(command) != 1:
        raise ValueError("Shell 执行需要一条完整命令")

    async def claim(proc: asyncio.subprocess.Process, *, resume: bool) -> ProcessGroup:
        try:
            return ProcessGroup(proc.pid, resume=resume)
        except Exception:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            await finish_owned(asyncio.create_task(proc.wait()))
            raise

    # 屏蔽取消只为取回子进程句柄。调用方接管成功后才允许挂起的子进程开始工作。
    creation = asyncio.create_task(
        asyncio.create_subprocess_shell(command[0], **kwargs) if shell
        else asyncio.create_subprocess_exec(*command, **kwargs)
    )
    try:
        proc = await asyncio.shield(creation)
    except asyncio.CancelledError:
        async def reclaim_creation() -> None:
            child = await creation
            group = await claim(child, resume=False)
            await terminate_process_tree(child, group)

        await finish_owned(asyncio.create_task(reclaim_creation()))
        raise
    return proc, await claim(proc, resume=True)


@asynccontextmanager
async def managed_process(*command: str, shell: bool = False, **kwargs: Any) -> AsyncIterator[asyncio.subprocess.Process]:
    """独立进程组与隐藏窗口；创建、运行或读取被取消时均完成资源回收。"""
    proc, group = await spawn_owned_process(*command, shell=shell, **kwargs)
    try:
        yield proc
    finally:
        await finish_owned(asyncio.create_task(terminate_process_tree(proc, group)))
