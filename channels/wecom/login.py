"""WebUI 扫码授权。二维码和授权进程只在用户请求时创建，账号凭证由官方 CLI 管理。"""

from __future__ import annotations

import asyncio
import base64
import tempfile
import uuid
from pathlib import Path

from agent.channel import get_channel_manager
from agent.channel.channel_types import ChannelStatus
from agent.channel.qr_login import QR_CONFIRMED, QR_ERROR, QR_TIMEOUT, QR_WAIT
from core.lifecycle import Lifecycle

from . import cli


class Login:
    """同一授权目录只允许一个扫码进程，取消、超时和热卸载都回收子进程。"""

    def __init__(self) -> None:
        self._task: asyncio.Task[None] | None = None
        self.installing = False
        self._sid = ""
        self._status = QR_WAIT
        self._error = ""

    @property
    def busy(self) -> bool:
        return self.installing or (self._task is not None and not self._task.done())

    def _require_idle(self) -> None:
        channel = get_channel_manager().get("wecom")
        if channel and channel.status not in (ChannelStatus.STOPPED, ChannelStatus.ERROR):
            raise cli.CliError("请先停止企业微信个人号频道，再安装或更换授权")
        if self.busy:
            raise cli.CliError("正在安装或扫码授权，请等待当前操作完成")

    async def install(self) -> cli.Data:
        self._require_idle()
        self.installing = True
        try:
            return await cli.install()
        finally:
            self.installing = False

    async def start(self) -> dict[str, str]:
        self._require_idle()
        Lifecycle.register("channel.wecom.qr_login", self, cleanup=self.close)
        self._sid = uuid.uuid4().hex
        self._status, self._error = QR_WAIT, ""
        ready: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self._task = asyncio.create_task(self._authorize(ready), name="wecom-qr-login")
        try:
            qr = await asyncio.wait_for(ready, timeout=25)
            return {"session_id": self._sid, "qr_png": qr}
        except TimeoutError:
            await self.close()
            raise cli.CliError("企业微信二维码获取超时，请检查网络后重试") from None
        except BaseException:
            await self.close()
            raise

    async def _authorize(self, ready: asyncio.Future[str]) -> None:
        try:
            with tempfile.TemporaryDirectory(prefix="wecom-qr-") as tmp:
                file = Path(tmp) / "login.png"
                async with asyncio.TaskGroup() as group:
                    process = group.create_task(
                        cli.run(
                            "auth",
                            "init",
                            "--noninteractive",
                            "--no-browser",
                            "--output-qrcode",
                            str(file),
                            timeout=320,
                        )
                    )
                    while not process.done():
                        try:
                            data = file.read_bytes()
                        except (FileNotFoundError, PermissionError):
                            data = b""
                        if data.startswith(b"\x89PNG\r\n\x1a\n") and data.endswith(b"IEND\xaeB\x60\x82"):
                            if not ready.done():
                                ready.set_result("data:image/png;base64," + base64.b64encode(data).decode("ascii"))
                            break
                        await asyncio.sleep(0.15)
                code, _ = process.result()
                if code or not ready.done():
                    raise cli.CliError("企业微信扫码未完成或二维码已过期，请重试")
                await cli.check_login()
                self._status = QR_CONFIRMED
        except Exception as exc:
            error = exc.exceptions[0] if isinstance(exc, ExceptionGroup) else exc
            self._status = QR_ERROR
            self._error = str(error) if isinstance(error, cli.CliError) else "企业微信扫码授权失败"
            if not ready.done():
                ready.set_exception(cli.CliError(self._error))
        finally:
            if not ready.done():
                ready.cancel()

    def status(self, sid: str) -> dict[str, str]:
        if not sid or sid != self._sid:
            return {"status": QR_TIMEOUT}
        return {"status": self._status, "error": self._error}

    async def close(self, sid: str = "") -> None:
        if sid and sid != self._sid:
            return
        self._sid = ""
        task = self._task
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            if self._task is task:
                self._task = None


login = Login()
