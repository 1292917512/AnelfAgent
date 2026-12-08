"""WebUI 扫码授权。二维码和授权进程只在用户请求时创建，账号凭证由官方 CLI 管理。"""

from __future__ import annotations

import asyncio
import base64
import json
import tempfile
import uuid
from pathlib import Path

from agent.channel import get_channel_manager
from agent.channel.channel_types import ChannelStatus
from agent.channel.qr_login import QR_CONFIRMED, QR_ERROR, QR_TIMEOUT, QR_WAIT
from core.lifecycle import Lifecycle
from core.log import log

from . import cli


def _error_code(output: bytes) -> int | None:
    """官方 CLI 在进度文字和扫码链接后打印 JSON，只提取末尾错误对象的数字码。"""
    try:
        data = json.loads(output[output.rfind(b"\n{") + 1 :])
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    error = data.get("error")
    code = error.get("code") if isinstance(error, dict) else data.get("errcode")
    return code if type(code) is int else None


def _failure(exit_code: int, code: int | None, displayed: bool) -> str:
    if not exit_code:
        return "企业微信 CLI 已退出，但未生成有效二维码，请检查 CLI 版本和服务端临时目录权限"
    stage = "扫码授权" if displayed else "获取二维码"
    if code in (893003, 893006):
        hint = "请检查频道授权目录的写入权限" if displayed else "请检查服务端临时目录的写入权限"
    elif code in (893101, 893102, 893106):
        hint = "请检查服务端访问 work.weixin.qq.com 的网络和代理"
    elif code in (893002, 893004):
        hint = "请在频道中更新官方 CLI"
    else:
        hint = "请重新获取二维码" if displayed else "请检查官方 CLI 和服务端网络"
    detail = f"错误码 {code}" if code is not None else f"CLI 退出码 {exit_code}"
    return f"企业微信{stage}失败（{detail}），{hint}"


async def _scan_once(ready: asyncio.Future[str]) -> tuple[int, int | None]:
    # CLI 只允许输出到工作目录或其固定临时目录，系统 TMPDIR 可能在两者之外。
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
                    file.name,
                    cwd=file.parent,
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
                await asyncio.wait({process}, timeout=0.15)
        exit_code, output = process.result()
        return exit_code, _error_code(output) if exit_code else None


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
        sid = self._sid = uuid.uuid4().hex
        self._status, self._error = QR_WAIT, ""
        ready: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self._task = asyncio.create_task(self._authorize(ready), name="wecom-qr-login")
        try:
            qr = await asyncio.wait_for(ready, timeout=25)
            return {"session_id": sid, "qr_png": qr}
        except TimeoutError:
            await self.close(sid)
            raise cli.CliError("企业微信二维码获取超时，请检查服务端网络和临时目录权限") from None
        except BaseException:
            await self.close(sid)
            raise

    async def _authorize(self, ready: asyncio.Future[str]) -> None:
        try:
            exit_code, code = await _scan_once(ready)
            if code == 893101 and not ready.done():
                # 只重试取码前的连接失败，展示后重开进程会让用户手里的二维码失效。
                await asyncio.sleep(0.4)
                exit_code, code = await _scan_once(ready)
            if code == 893202 and ready.done():
                self._status = QR_TIMEOUT
                self._error = "企业微信二维码已过期，请重新获取（893202）"
                return
            if exit_code or not ready.done():
                raise cli.CliError(_failure(exit_code, code, ready.done()))
            await cli.check_login()
            self._status = QR_CONFIRMED
        except Exception as exc:
            error = exc.exceptions[0] if isinstance(exc, ExceptionGroup) else exc
            self._status = QR_ERROR
            if isinstance(error, cli.CliError):
                self._error = str(error)
            elif isinstance(error, OSError):
                self._error = "无法读写企业微信二维码，请检查服务端临时目录权限"
            else:
                self._error = "企业微信扫码授权失败" if ready.done() else "企业微信获取二维码失败"
            log(self._error, "WARNING", tag="通道")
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
