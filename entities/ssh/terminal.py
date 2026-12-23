"""在现有 SSH 连接上单独开交互通道，不共享一次性命令的目录或标准输入。

模型可见：远端登录 Shell 的增量输出与退出或失联状态。不会自动重放任何输入。
Token：终端共用有界未读缓冲，连接信息只在活动期出现。
缓存：会话状态进入 SSH 操作动态区，工具响应不触碰稳定前缀。
"""

from __future__ import annotations

import asyncio

import asyncssh

from core.config import get_config_int
from core.log import log


class RemoteTerminal:
    def __init__(self, process: asyncssh.SSHClientProcess[str]) -> None:
        self._process = process

    @classmethod
    async def open(cls, conn: asyncssh.SSHClientConnection) -> RemoteTerminal:
        process: asyncssh.SSHClientProcess[str] = asyncssh.SSHClientProcess()
        attached = False

        def attach() -> asyncssh.SSHClientProcess[str]:
            nonlocal attached
            attached = True
            return process

        try:
            async with asyncio.timeout(get_config_int("ssh_connect_timeout", 15)):
                await conn.create_session(
                    attach, request_pty=True, term_type="dumb", term_size=(120, 36),
                    encoding="utf-8", errors="replace",
                )
                await process.redirect_stderr(asyncssh.STDOUT)
                return cls(process)
        except BaseException:
            if attached:
                process.close()
            raise

    def cwd(self) -> str:
        # 不对交互程序额外写入 pwd，目录仅由程序自己的输出确认。
        return ""

    @property
    def returncode(self) -> int | None:
        return self._process.returncode

    async def read(self) -> str:
        text = await self._process.stdout.read(32768)
        if not text:
            await self._process.wait_closed()
        return text

    async def write(self, text: str) -> None:
        self._process.stdin.write(text)
        await self._process.stdin.drain()

    async def close(self) -> None:
        self._process.close()
        try:
            async with asyncio.timeout(3):
                await self._process.wait_closed()
        except (TimeoutError, asyncssh.Error, OSError) as exc:
            log(f"SSH 终端未确认关闭: {type(exc).__name__}", "DEBUG", tag="SSH")
