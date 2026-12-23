"""组件与外部画面的有界解码、尺寸读取与文件复用，调用方负责来源和到达顺序。

模型可见已验证的静态图片和真实原图尺寸，不获得本机桌面定位能力。
Token 只在画面变化时增加图片，完全相同的数据复用路径。
缓存仅更新动态视觉源和工具回执，稳定前缀不变。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import io
import time
import uuid
from dataclasses import replace
from pathlib import Path

from core.path import ConfigPaths

from .capture import CapturedFrame, StreamFrameFile, frame_cells

PUSH_EXTS = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}
PUSH_MAX_BYTES = 20 * 1024 * 1024
_MAX_PIXELS = 40_000_000


def receive_image(encoded: str | bytes, mime_type: str, captured_at: float,
                  previous: CapturedFrame | None, *, temporary: bool = False) -> CapturedFrame:
    """HTTP 接受 base64，进程内直接传图片字节。共用解码、上限和文件复用。"""
    from PIL import Image

    if mime_type not in PUSH_EXTS:
        raise ValueError(f"不支持的图片类型: {mime_type}")
    if isinstance(encoded, bytes):
        data = encoded
    else:
        if len(encoded) > ((PUSH_MAX_BYTES + 2) // 3) * 4:
            raise OverflowError("图片超过 20MB 上限")
        try:
            data = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            raise ValueError("image_base64 不是合法的 base64") from None
    if not data or len(data) > PUSH_MAX_BYTES:
        raise OverflowError("图片为空或超过 20MB 上限")

    out_dir = Path(ConfigPaths.UPLOAD_DIR) / "vision"
    ext = PUSH_EXTS[mime_type]
    fingerprint = hashlib.sha256(data).digest()
    if previous and previous.fingerprint == fingerprint and previous.file_stamp:
        path = Path(previous.path)
        if path.parent == out_dir and path.suffix == ext and previous.file_current():
            return replace(previous, captured_at=captured_at)

    try:
        with Image.open(io.BytesIO(data), formats=[mime_type.split("/", 1)[1].upper()]) as image:
            width, height = image.size
            if width * height > _MAX_PIXELS:
                raise OverflowError("单帧超过 4000 万像素上限")
            if getattr(image, "is_animated", False):
                raise ValueError("请逐帧推送静态图像")
            cells = tuple(frame_cells(image))
    except Image.DecompressionBombError:
        raise OverflowError("推送画面像素数超限") from None
    except (OSError, SyntaxError, KeyError):
        raise ValueError("推送内容不是可解码的指定格式图片") from None
    out_dir.mkdir(parents=True, exist_ok=True)
    dest = out_dir / f"{int(time.time() * 1000)}_{uuid.uuid4().hex}{ext}"
    dest.write_bytes(data)
    stamp = CapturedFrame.stamp(dest)
    return CapturedFrame(str(dest), width, height, captured_at, cells=cells, fingerprint=fingerprint,
                         file_stamp=stamp, temporary_file=StreamFrameFile(dest, stamp) if temporary and stamp else None)
