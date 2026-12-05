"""为要求 HTTPS 内容 URL 的消息平台临时托管已经选定发送的附件。"""

import asyncio
import mimetypes
import re
import secrets
import shutil
import time
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from channels._shared.state import channel_data_dir
from core.http_endpoints import self_authenticated

_TTL = 86400


def _dir(channel: str) -> Path:
    return Path(channel_data_dir(channel)) / "outgoing-media"


def _copy(channel: str, src: Path, suffix: str) -> str:
    folder = _dir(channel)
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.iterdir():
        try:
            if old.is_file() and time.time() - old.stat().st_mtime > _TTL:
                old.unlink(missing_ok=True)
        except FileNotFoundError:
            continue
    ext = suffix.lower() if re.fullmatch(r"\.[a-zA-Z0-9]{1,10}", suffix) else ".bin"
    name = secrets.token_hex(32) + ext
    dest = folder / name
    try:
        shutil.copyfile(src, dest)
    except OSError:
        dest.unlink(missing_ok=True)
        raise
    return name


async def publish(channel: str, base: str, src: Path, suffix: str = "") -> str:
    addr = urlsplit(base)
    if addr.scheme != "https" or not addr.hostname or addr.username or addr.password or addr.query or addr.fragment:
        raise ValueError("发送本地媒体需要设置频道的公开 HTTPS 地址")
    return base.rstrip("/") + "/media/" + await asyncio.to_thread(_copy, channel, src, suffix or src.suffix)


def mount_media(router: APIRouter, channel: str) -> None:
    @router.get("/media/{key}")
    @self_authenticated
    async def media(key: str) -> FileResponse:
        if not re.fullmatch(r"[0-9a-f]{64}\.[a-z0-9]{1,10}", key):
            raise HTTPException(404)
        path = _dir(channel) / key
        try:
            if time.time() - path.stat().st_mtime > _TTL:
                raise FileNotFoundError
        except FileNotFoundError as exc:
            raise HTTPException(404) from exc
        return FileResponse(
            path,
            media_type=mimetypes.guess_type(key)[0] or "application/octet-stream",
            headers={
                "Cache-Control": "private, max-age=300",
                "X-Content-Type-Options": "nosniff",
                "Content-Disposition": "attachment",
                "Content-Security-Policy": "sandbox",
            },
        )
