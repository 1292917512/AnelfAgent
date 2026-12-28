"""官方 wecom-cli 的进程边界。仅执行原生程序，使用独立授权目录，不解析或记录密钥。"""

from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from channels._shared.messaging import UnconfirmedDelivery
from channels._shared.state import channel_data_dir
from core.process import managed_process

from . import package
from .package import CliError as CliError

Data = dict[str, Any]


class PermissionDenied(CliError):
    """要求用户处理授权或企业权限的错误。"""


class DeliveryUnknown(CliError, UnconfirmedDelivery):
    """发送请求没有可靠回执。只允许查证，不能自动重发。"""


async def run(
    *args: str, timeout: float = 20, binary: Path | None = None, cwd: Path | None = None
) -> tuple[int, bytes]:
    profile = Path(channel_data_dir("wecom")).resolve() / "profile"
    profile.mkdir(mode=0o700, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("WECOM_CLI_")}
    env["WECOM_CLI_CONFIG_DIR"] = str(profile)
    try:
        async with (
            asyncio.timeout(timeout),
            managed_process(
                str(binary or await asyncio.to_thread(package.executable)),
                *args,
                env=env,
                cwd=cwd or profile,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            ) as process,
        ):
            output, _ = await process.communicate()
            return process.returncode or 0, output
    except TimeoutError:
        if args[:2] == ("message", "send"):
            raise DeliveryUnknown("企业微信发送超时，结果未知。请核对原会话，勿自动重发") from None
        raise CliError("企业微信 CLI 请求超时，请检查网络和代理") from None
    except OSError:
        raise CliError("企业微信 CLI 无法启动，请检查安装与执行权限") from None


async def version(binary: Path) -> str:
    code, raw = await run("--version", binary=binary, timeout=8)
    match = re.match(rb"wecom-cli (\d+\.\d+\.\d+)\b", raw)
    if code or not match:
        raise CliError("无法识别官方 CLI 版本，请在频道中修复安装")
    return match[1].decode()


async def inspect() -> Data:
    info: Data = {
        "installed": package.local_binary().is_file(),
        "authorized": False,
        "version": "",
        "recommended": package.VERSION,
        "supported": package.supported(),
        "source": "",
        "issue": "",
        "ready": False,
    }
    try:
        binary = await asyncio.to_thread(package.executable)
        info.update(installed=True, source="channel" if binary == package.local_binary() else "system")
        actual = await version(binary)
        info["version"] = actual
        if tuple(map(int, actual.split("."))) < (1, 2, 1):
            raise CliError("企业微信 CLI 版本过旧，请先更新")
        info["ready"] = True
        code, raw = await run("auth", "show", "--status", timeout=8)
        if code or raw.strip() not in (b"authorized", b"unauthorized"):
            raise CliError("无法确认本地授权状态，请检查 CLI 或重新扫码")
        info["authorized"] = raw.strip() == b"authorized"
    except CliError as exc:
        info["issue"] = str(exc)
    except OSError:
        info["issue"] = "无法访问企业微信 CLI 目录，请检查文件权限"
    return info


async def install() -> Data:
    """校验并试运行候选程序，成功后原子替换，不修改 CLI 的授权目录。"""
    try:
        binary = await package.download()
        dest = package.local_binary()
        dest.parent.mkdir(mode=0o700, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
            candidate = Path(tmp) / package.NAME
            await asyncio.to_thread(candidate.write_bytes, binary)
            candidate.chmod(0o700)
            if await version(candidate) != package.VERSION:
                raise CliError("企业微信 CLI 版本不匹配，未替换原程序")
            os.replace(candidate, dest)
    except OSError:
        raise CliError("无法写入企业微信 CLI，请停止频道并检查数据目录权限") from None
    return await inspect()


async def check_login() -> None:
    code, output = await run("auth", "show", "--status")
    if code or output.strip() != b"authorized":
        raise PermissionDenied("请先在企业微信个人号频道点击「扫码授权」")


async def call(*command: str, **params: Any) -> Data:
    extra = ["--json", json.dumps(params, ensure_ascii=False, separators=(",", ":"))] if params else []
    code, raw = await run(*command, *extra)
    try:
        data = json.loads(raw)
    except ValueError:
        if command == ("message", "send"):
            raise DeliveryUnknown("企业微信发送回执不可读，结果未知。请核对原会话，勿自动重发") from None
        raise CliError("企业微信 CLI 没有返回有效 JSON，请检查版本和连接") from None
    if not isinstance(data, dict):
        raise CliError("企业微信 CLI 响应结构异常")
    error = data.get("error")
    errcode = error.get("code") if isinstance(error, dict) else data.get("errcode", 0)
    if code or error is not None or errcode or data.get("success") is False:
        if errcode in (893101, 893102) and command == ("message", "send"):
            raise DeliveryUnknown("发送连接中断，结果未知。请核对原会话，勿自动重发")
        if errcode == 853006:
            raise PermissionDenied("当前企业未开放该员工消息接口（853006），扫码成功也不代表有消息权限")
        if errcode in (850002, 851008, 853004, 893201):
            raise PermissionDenied(f"企业微信授权不足或已过期（{errcode}），请检查消息权限并重新扫码")
        detail = f"（错误码 {errcode}）" if type(errcode) is int and errcode else ""
        raise CliError(f"企业微信 {' '.join(command)} 调用失败{detail}")
    return data
