"""判断图片的读取、解码与尺寸适配。文件路径沿用工作区权限。

模型看到：调用方选择的静态图片，原顺序和长宽比保留。
Token：图片仅进入本次原生判断；相同来源在一次调用中复用。
缓存：不写入聊天上下文、文件缓存或持久化历史。
"""
from __future__ import annotations

import asyncio
import base64
import io
from dataclasses import dataclass

import httpx
from PIL import Image, ImageOps

from agent.judgment.types import IncompatibleRequest, JudgmentError
from agent.llm.image_utils import download_image_to_base64, load_image_from_path
from agent.utils.workspace import resolve_workspace_path
from core.tool_errors import ErrorCause

MIB = 1024 * 1024


@dataclass(frozen=True)
class ImageBytes:
    data: bytes
    mime: str

    def data_url(self) -> str:
        return f"data:{self.mime};base64,{base64.b64encode(self.data).decode('ascii')}"


def _decode(source: str, encoded: str | None) -> ImageBytes:
    if encoded is None:
        if source.startswith("data:"):
            header, sep, encoded = source.partition(",")
            if not sep or not header.startswith("data:image/") or not header.endswith(";base64"):
                raise ValueError("需要图片 Base64 Data URL")
        else:
            try:
                path = resolve_workspace_path(source)
            except ValueError as exc:
                raise JudgmentError("图片路径未通过工作区校验", cause=ErrorCause.PERMISSION, retryable=False) from exc
            encoded = load_image_from_path(path).data
    if len(encoded) > ((32 * MIB + 2) // 3) * 4:
        raise ValueError("图片超过 32 MiB")
    raw = base64.b64decode(encoded, validate=True)
    with Image.open(io.BytesIO(raw)) as img:
        mime = Image.MIME.get(img.format or "")
        if not mime:
            raise ValueError("未知图片格式")
        img.verify()
    return ImageBytes(raw, mime)


def _jev_image(image: ImageBytes) -> ImageBytes:
    with Image.open(io.BytesIO(image.data)) as original:
        if getattr(original, "is_animated", False):
            raise IncompatibleRequest("Jev 只接受静态图片")
        width, height = original.size
        scale = min(1568 / max(width, height), max(1, 280 / min(width, height)))
        size = (round(width * scale), round(height * scale))
        if min(size) < 280:
            raise IncompatibleRequest("图片宽高比无法在 Jev 的 280–1568 像素范围内等比缩放")
        if (size == original.size and image.mime in {"image/png", "image/jpeg"}
                and original.getexif().get(274, 1) == 1 and not original.info.get("progressive")
                and original.mode != "CMYK" and len(image.data) <= 16 * MIB):
            original.load()
            return image
        upright = ImageOps.exif_transpose(original)
        size = (round(upright.width * scale), round(upright.height * scale))
        processed = upright.convert("RGB").resize(size, Image.Resampling.LANCZOS)
        output = io.BytesIO()
        processed.save(output, "JPEG", quality=90)
        return ImageBytes(output.getvalue(), "image/jpeg")


def is_remote(source: str) -> bool:
    if not source.lower().startswith(("http://", "https://")):
        return False
    try:
        url = httpx.URL(source)
        if not url.host or url.userinfo:
            raise ValueError
    except (ValueError, httpx.InvalidURL) as exc:
        raise JudgmentError("图片 URL 无效", cause=ErrorCause.PARAM, retryable=False) from exc
    return True


class ImageLoader:
    """每次判断独享，回退时保留已读取和适配的图片。"""

    def __init__(self) -> None:
        self._raw: dict[str, ImageBytes] = {}
        self._jev: dict[str, ImageBytes] = {}

    async def load(self, source: str, *, jev: bool = False) -> ImageBytes:
        try:
            if source not in self._raw:
                encoded = None
                if is_remote(source):
                    remote = await download_image_to_base64(source)
                    if remote is None:
                        raise IncompatibleRequest("Jev 无法取得图片 URL 的内容")
                    encoded = remote.data
                self._raw[source] = await asyncio.to_thread(_decode, source, encoded)
            if not jev:
                return self._raw[source]
            if source not in self._jev:
                self._jev[source] = await asyncio.to_thread(_jev_image, self._raw[source])
            return self._jev[source]
        except FileNotFoundError as exc:
            raise JudgmentError("找不到指定的图片文件", cause=ErrorCause.NOT_FOUND, retryable=False) from exc
        except (ValueError, OSError, SyntaxError, Image.DecompressionBombError) as exc:
            raise JudgmentError("图片不可读取、无效或超过尺寸限制", cause=ErrorCause.PARAM, retryable=False) from exc
