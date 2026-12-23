"""本机交互式 Shell 传输层。POSIX 使用系统 PTY，Windows 使用 ConPTY。

模型可见：同一终端内保留前台程序、目录和环境，仅返回新增的终端文本。
Token：控制字符由公共输出层消除，空读没有历史回放。
缓存：只通过终端回执和文件操作态势暴露，不改稳定前缀。
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys

import psutil

from core.async_helper import finish_owned
from core.log import log
from core.shell_env import Shell, resolve_shell, shell_environment
from entities._terminal import Target, Transport

_COLUMNS, _ROWS = 120, 36


def _argv(shell: Shell) -> list[str]:
    if shell.name == "cmd":
        return [shell.executable, "/d"]
    if shell.name in {"powershell", "pwsh"}:
        return [shell.executable, "-NoProfile", "-NoLogo"]
    args = {"bash": ["--noprofile", "--norc"], "zsh": ["-f"]}.get(shell.name, [])
    return [shell.executable, *args, "-i"]


if sys.platform == "win32":
    import importlib

    from core.windows_process import WindowsProcessJob

    class _WindowsTerminal:
        def __init__(self, argv: list[str], cwd: str, env: dict[str, str]) -> None:
            winpty = importlib.import_module("winpty")
            self._pty = winpty.PTY(_COLUMNS, _ROWS, backend=winpty.Backend.ConPTY)
            block = "\0".join(f"{k}={v}" for k, v in sorted(env.items())) + "\0"
            if not self._pty.spawn(argv[0], cmdline=" " + subprocess.list2cmdline(argv[1:]), cwd=cwd, env=block):
                raise RuntimeError("无法创建 ConPTY")
            self.pid = int(self._pty.pid)
            try:
                self._job = WindowsProcessJob(self.pid)
            except OSError:
                if self._pty.isalive():
                    psutil.Process(self.pid).kill()
                raise
            self._written = asyncio.Event()
            self.returncode: int | None = None

        def cwd(self) -> str:
            return psutil.Process(self.pid).cwd()

        async def read(self) -> str:
            delay = .01
            exited_at: float | None = None
            loop = asyncio.get_running_loop()
            while True:
                try:
                    text = self._pty.read(blocking=False)
                    if text:
                        return str(text)
                except Exception:
                    if self._pty.isalive():
                        raise
                if not self._pty.isalive():
                    # Shell 退出时 ConPTY 仍可在传输最后的输出。只在读线程到达 EOF 后交还句柄。
                    if self._pty.iseof():
                        self.returncode = self._pty.get_exitstatus()
                        return ""
                    if exited_at is None:
                        exited_at = loop.time()
                    elif loop.time() - exited_at >= 2:
                        raise TimeoutError("终端已退出，未能确认输出结束")
                    delay = .01
                self._written.clear()
                try:
                    async with asyncio.timeout(delay):
                        await self._written.wait()
                    delay = .01
                except TimeoutError:
                    delay = min(.3, delay * 2)

        async def write(self, text: str) -> None:
            try:
                count = await asyncio.to_thread(self._pty.write, text)
                if count != len(text.encode("utf-8")):
                    raise OSError("终端只接收了部分输入")
            finally:
                self._written.set()

        async def close(self) -> None:
            self._job.close()
            try:
                if self.returncode is None:
                    async with asyncio.timeout(2):
                        while await self.read():
                            await asyncio.sleep(0)
            except Exception as exc:
                log(f"ConPTY 未正常结束，取消剩余读写: {exc}", "DEBUG")
                try:
                    self._pty.cancel_io()
                except Exception as cancelled:
                    log(f"ConPTY 读写已结束: {cancelled}", "DEBUG")
            finally:
                self._pty = None

else:
    import codecs
    import errno
    import pty
    import termios

    # 子进程独占会话后再取得控制终端；多线程宿主的 fork 窗口内不能运行 Python 回调。
    _ATTACH = (
        "import fcntl,os,sys,termios;"
        "fcntl.ioctl(0,termios.TIOCSCTTY,0);"
        "os.execv(sys.argv[1],sys.argv[1:])"
    )

    class _PosixTerminal:
        def __init__(self, argv: list[str], cwd: str, env: dict[str, str]) -> None:
            self._fd, slave = pty.openpty()
            try:
                termios.tcsetwinsize(slave, (_ROWS, _COLUMNS))
                os.set_blocking(self._fd, False)
                self._proc = subprocess.Popen(
                    [sys.executable, "-I", "-S", "-c", _ATTACH, *argv], cwd=cwd, env=env,
                    stdin=slave, stdout=slave, stderr=slave, start_new_session=True,
                )
            except BaseException:
                os.close(self._fd)
                raise
            finally:
                os.close(slave)
            self.pid = self._proc.pid
            self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            self.returncode: int | None = None

        def cwd(self) -> str:
            return psutil.Process(self.pid).cwd()

        async def _ready(self, *, writing: bool) -> None:
            loop = asyncio.get_running_loop()
            add = loop.add_writer if writing else loop.add_reader
            remove = loop.remove_writer if writing else loop.remove_reader
            signal = asyncio.Event()
            add(self._fd, signal.set)
            try:
                await signal.wait()
            finally:
                remove(self._fd)

        async def read(self) -> str:
            while self.returncode is None:
                try:
                    data = os.read(self._fd, 32768)
                except BlockingIOError:
                    await self._ready(writing=False)
                    continue
                except OSError as exc:
                    if exc.errno != errno.EIO:
                        raise
                    data = b""
                if not data:
                    self.returncode = await asyncio.to_thread(self._proc.wait, 1)
                    return self._decoder.decode(b"", final=True)
                if text := self._decoder.decode(data):
                    return text
            return ""

        async def write(self, text: str) -> None:
            pending = memoryview(text.encode("utf-8"))
            while pending:
                try:
                    written = os.write(self._fd, pending)
                    if not written:
                        raise BrokenPipeError
                    pending = pending[written:]
                except BlockingIOError:
                    await self._ready(writing=True)

        def _reap(self) -> None:
            # 交互 Shell 的前台作业可以另建进程组，先取进程身份再挂断终端。
            children: list[psutil.Process] = []
            try:
                if self._proc.poll() is None:
                    children = psutil.Process(self.pid).children(recursive=True)
            except psutil.Error as exc:
                log(f"终端作业已退出或不可读取: {exc}", "DEBUG")
            finally:
                os.close(self._fd)
            for child in reversed(children):
                try:
                    if os.getsid(child.pid) == self.pid:
                        child.kill()
                except (OSError, psutil.Error):
                    continue
            if self._proc.poll() is None:
                self._proc.kill()
            self._proc.wait(timeout=3)

        async def close(self) -> None:
            await asyncio.to_thread(self._reap)


async def open_local_terminal(target: Target) -> Transport:
    """启动不加载用户配置的交互 Shell。启动期间被取消时也要接回已经创建的子进程。"""
    argv = _argv(resolve_shell(target.name, interactive=True))
    env = shell_environment({"TERM": "dumb", "HISTFILE": os.devnull})
    env.pop("ENV", None)
    env.pop("BASH_ENV", None)

    def create() -> Transport:
        if sys.platform == "win32":
            return _WindowsTerminal(argv, target.cwd, env)
        else:
            return _PosixTerminal(argv, target.cwd, env)

    task = asyncio.create_task(asyncio.to_thread(create))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        async def reclaim() -> None:
            transport = await task
            await transport.close()
        await finish_owned(asyncio.create_task(reclaim()))
        raise
