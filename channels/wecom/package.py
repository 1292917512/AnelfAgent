"""企业微信官方 CLI 原生包。固定发行版本与各平台摘要，只安装频道私有的可执行文件。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import os
import platform
import shutil
import sys
import tarfile
from functools import lru_cache
from pathlib import Path

import httpx

from agent.channel import async_network_client
from channels._shared.state import channel_data_dir

VERSION = "1.3.4"
NAME = "wecom-cli.exe" if os.name == "nt" else "wecom-cli"
_LIMIT = 16 * 1024 * 1024
# 与 @wecom/cli 的 optionalDependencies 对齐。分别校验 npm 包的 SHA-512 和原生文件的 SHA-256。
_DIGESTS = {
    "win32-x64": (
        "FomGDkkDVZpKB9GZjAdMvR7491z9DMiaEzYQyDkA+3Yx6I100gJFnIJ31VZr6oMIRrZCT19GzNP+7c4DzuoPbg==",
        "10ec26b4c867945422bbc18604820f534c62814909abfd6f548beb77a628d484",
    ),
    "darwin-x64": (
        "w9TuS95c06uyqbylxNjBCtC3GvR/6Vf6WK1zvsIcif7ivUq6Gu5scssagbD6rBWwhQUJ6o2MQKufpa439mL8bg==",
        "e00057b7d36176d6dad9c21669dff1d90b3651536b65f0b0b419475712b3daa3",
    ),
    "darwin-arm64": (
        "mktTGWYWqwE5exPs/vdiYcwas77G7DPEhAmj1Hl0LqQHUp6tfwplSfJQ/TaESZvmKtoqDglrywtIQeJ0ksFsWA==",
        "469a5b0bccc3e2b5cb3aaf3a1fdbaa0b236bb2e72a0532e5fd2884a79098281b",
    ),
    "linux-x64": (
        "Mguwa8AqwTM5hqKZXBs7lwMJ7AZLCJpu+usuHdQLQV9bzF3gM9e70khKHAQCS7focgMHvT/+mW++S7JvXKdL6Q==",
        "9d976b5c717b4f67667c96cd6115e4441d7ef6ff3a8b114b53806f7070bb1d92",
    ),
    "linux-arm64": (
        "BUvkJCMiM6aImK1MGjA6TuNslfay9eg/cOrmmvg3RLAlB9xTQUfqdq9YQxFog04wEpnlZSsgNXq6bWQaIvwX9w==",
        "6275ed033c054946c00805040cb1b016a45681e1bf11cad855d24427db897f71",
    ),
}


class CliError(RuntimeError):
    """只携带可公开的错误信息，不包含原始命令、响应、授权材料或 stderr。"""


def target() -> str:
    arch = platform.machine().lower()
    arch = {"x86_64": "x64", "amd64": "x64", "aarch64": "arm64"}.get(arch, arch)
    return f"{sys.platform}-{arch}"


def supported() -> bool:
    return target() in _DIGESTS


def local_binary() -> Path:
    return Path(channel_data_dir("wecom")).resolve() / "bin" / NAME


@lru_cache(maxsize=4)
def _checksum(path: Path, _stat_key: tuple[int, ...]) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def executable() -> Path:
    local = local_binary()
    if local.is_file():
        stat = local.stat()
        key = (stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        if not supported() or _checksum(local, key) != _DIGESTS[target()][1]:
            raise CliError("本地企业微信 CLI 校验失败，请在频道中修复安装")
        return local
    found = shutil.which(NAME)
    if found:
        return Path(found).resolve()
    if os.name == "nt":
        wrapper = shutil.which("wecom-cli.cmd")
        if wrapper:
            root = Path(wrapper).resolve().parent
            for modules in (root / "node_modules", root.parent):
                for base in (modules / "@wecom/cli/node_modules", modules):
                    binary = base / "@wecom/cli-win32-x64/bin" / NAME
                    if binary.is_file():
                        return binary
    raise CliError("未安装官方 CLI，请在「企业微信个人号」频道点击安装")


def unpack(data: bytes) -> bytes:
    archive_digest, native_digest = _DIGESTS[target()]
    if hashlib.sha512(data).digest() != base64.b64decode(archive_digest):
        raise CliError("企业微信 CLI 安装包校验失败，已中止安装，请检查下载源或代理")
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        entry = archive.getmember("package/bin/" + NAME)
        if not entry.isfile() or not 0 < entry.size <= _LIMIT:
            raise CliError("企业微信 CLI 安装包缺少有效程序")
        file = archive.extractfile(entry)
        if file is None:
            raise CliError("无法读取企业微信 CLI 程序")
        with file:
            binary = file.read(_LIMIT + 1)
    if hashlib.sha256(binary).hexdigest() != native_digest:
        raise CliError("企业微信 CLI 程序校验失败，未修改已有安装")
    return binary


async def download() -> bytes:
    if not supported():
        raise CliError("官方 CLI 暂未提供适用于此操作系统或处理器的原生安装包")
    name = "cli-" + target()
    url = f"https://registry.npmjs.org/@wecom/{name}/-/{name}-{VERSION}.tgz"
    data = bytearray()
    try:
        async with asyncio.timeout(90), async_network_client(proxy_mode="system", timeout=30) as client:
            async with client.stream("GET", url, follow_redirects=False) as response:
                response.raise_for_status()
                async for chunk in response.aiter_bytes():
                    if len(data) + len(chunk) > _LIMIT:
                        raise CliError("企业微信 CLI 安装包超过大小限制")
                    data.extend(chunk)
    except (TimeoutError, httpx.HTTPError):
        raise CliError("无法下载官方 CLI，请检查到 registry.npmjs.org 的网络和代理后重试") from None
    return await asyncio.to_thread(unpack, bytes(data))
