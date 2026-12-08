"""企业微信临时素材的分片上传和限长下载。仅在解密及填充校验通过后写入工作区。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import re
from email.message import Message
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from agent.channel.media import MAX_DOWNLOAD_SIZE, get_upload_dir
from agent.channel.schemas import MessageSegment, SegmentType
from agent.channel.utils.media import safe_filename
from channels._shared.messaging import Part

from .connection import BotSocket

_MIB = 1024 * 1024
_CHUNK = 512 * 1024
_LIMITS = {"file": 20 * _MIB, "image": 10 * _MIB, "video": 10 * _MIB, "voice": 2 * _MIB}
FILE_LIMIT = _LIMITS["file"]


def media_type(part: Part) -> str:
    if part.file is None:
        raise ValueError("缺少企业微信附件")
    kind = {SegmentType.IMAGE: "image", SegmentType.VIDEO: "video", SegmentType.VOICE: "voice"}.get(part.kind, "file")
    if len(part.file.name.encode()) > 256 or not 5 <= part.file.stat().st_size <= _LIMITS[kind]:
        raise ValueError(f"企业微信 {kind} 需 5 字节至 {_LIMITS[kind] // _MIB} MiB，文件名最多 256 字节")
    return kind


def _read(path: Path, limit: int) -> tuple[bytes, str]:
    with path.open("rb") as source:
        data = source.read(limit + 1)
    if not 5 <= len(data) <= limit:
        raise ValueError("企业微信附件大小已变化，超出允许范围")
    return data, hashlib.md5(data, usedforsecurity=False).hexdigest()


async def upload(socket: BotSocket, path: Path, kind: str) -> str:
    data, digest = await asyncio.to_thread(_read, path, _LIMITS[kind])
    init = await socket.request(
        "aibot_upload_media_init",
        {
            "type": kind,
            "filename": path.name,
            "total_size": len(data),
            "total_chunks": (len(data) + _CHUNK - 1) // _CHUNK,
            "md5": digest,
        },
    )
    upload_id = init.get("upload_id")
    if not isinstance(upload_id, str) or not upload_id:
        raise ValueError("企业微信未返回上传会话 ID")
    for index, start in enumerate(range(0, len(data), _CHUNK)):
        await socket.request(
            "aibot_upload_media_chunk",
            {
                "upload_id": upload_id,
                "chunk_index": index,
                "base64_data": base64.b64encode(data[start : start + _CHUNK]).decode("ascii"),
            },
        )
    finished = await socket.request("aibot_upload_media_finish", {"upload_id": upload_id})
    media_id = finished.get("media_id")
    if not isinstance(media_id, str) or not media_id or finished.get("type", kind) != kind:
        raise ValueError("企业微信未返回匹配的临时素材 ID")
    return media_id


def _save(data: bytearray, key_text: str, name: str) -> Path:
    key = base64.b64decode(key_text + "=" * (-len(key_text) % 4), validate=True)
    decryptor = Cipher(algorithms.AES256(key), modes.CBC(key[:16])).decryptor()
    unpadder = padding.PKCS7(256).unpadder()
    plain = unpadder.update(decryptor.update(data) + decryptor.finalize()) + unpadder.finalize()
    if not 0 < len(plain) <= MAX_DOWNLOAD_SIZE:
        raise ValueError("企业微信附件为空或超过下载上限")
    folder = Path(get_upload_dir()) / "wecombot"
    folder.mkdir(exist_ok=True, parents=True)
    filename = re.sub(r'[<>:"|?*\s]', "_", safe_filename(name)).strip(".") or "file"
    target = folder / (uuid4().hex + "-" + filename.encode()[:200].decode(errors="ignore"))
    try:
        target.write_bytes(plain)
    except OSError:
        target.unlink(missing_ok=True)
        raise
    return target


async def download(client: httpx.AsyncClient, segment: MessageSegment, url: str, key: str) -> None:
    address = urlsplit(url)
    host = address.hostname or ""
    if (
        not key
        or address.scheme != "https"
        or address.username is not None
        or address.port not in (None, 443)
        or not host.endswith((".weixin.qq.com", ".myqcloud.com", ".qpic.cn"))
    ):
        raise ValueError("企业微信附件缺少密钥或来源不可信")
    data = bytearray()
    async with asyncio.timeout(30), client.stream("GET", url, follow_redirects=False) as response:
        response.raise_for_status()
        if int(response.headers.get("Content-Length", "0")) > MAX_DOWNLOAD_SIZE + 32:
            raise ValueError("企业微信附件过大")
        async for block in response.aiter_bytes(64 * 1024):
            if len(data) + len(block) > MAX_DOWNLOAD_SIZE + 32:
                raise ValueError("企业微信附件过大")
            data.extend(block)
        headers = Message()
        headers["Content-Disposition"] = response.headers.get("Content-Disposition", "")
    name = headers.get_filename() or segment.file_name
    path = await asyncio.to_thread(_save, data, key, name)
    segment.file_name = path.name.split("-", 1)[1]
    segment.file_path = str(path)
