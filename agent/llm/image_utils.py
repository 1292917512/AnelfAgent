"""图片加载、转存、压缩与格式转换。

模型可见：内联附件的正文保留可复用的路径，视觉块仍使用原图。
Token 影响：图片数据不再同时作为长文本和视觉输入。
缓存影响：相同图片使用稳定路径，仅随消息追加，不影响系统前缀。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import mimetypes
from pathlib import Path
from typing import List, Optional

from agent.llm.types import ImageContent, VideoContent
from core.file_utils import atomic_write_bytes
from core.network import async_network_client
from core.path import ConfigPaths

_MAX_LONG_EDGE = 1568
_MAX_IMAGE_KB = 1024


def _resolve_image_path(path: str) -> Path:
    """解析图片路径：相对路径优先按当前目录，其次按工作区根目录解析。"""
    p = Path(path)
    if p.is_absolute() or p.exists():
        return p
    try:
        from core.config import ConfigManager
        workspace_root = ConfigManager.get("workspace_root", "workspace")
    except Exception:
        workspace_root = "workspace"
    candidate = Path(workspace_root) / path
    if candidate.exists():
        return candidate
    return p


def _encode_media(raw: bytes | bytearray) -> str:
    return base64.b64encode(raw).decode("ascii")


def _load_visual_file(path: str | Path, label: str, limit: int) -> tuple[Path, str]:
    """读取前检查体积，读取时也不超过初始大小，避免仍在写入的文件耗尽内存。"""
    source = _resolve_image_path(str(path))
    if not source.exists():
        raise FileNotFoundError(f"{label}路径不存在: {source}")
    if not source.is_file():
        raise IsADirectoryError(f"路径不是文件: {source}")
    size = source.stat().st_size
    if size > limit:
        raise ValueError(f"{label}超过体积上限（{limit // 1024 // 1024}MB）: {source}")
    with source.open("rb") as stream:
        raw = stream.read(size + 1)
    if not raw or len(raw) != size:
        raise ValueError(f"{label}文件为空或读取期间已改变")
    return source, _encode_media(raw)


def load_image_from_path(path: str | Path, *, fallback_mime: str = "image/jpeg") -> ImageContent:
    """从文件路径加载图片并转为 base64 ImageContent（相对路径自动按工作区解析）。"""
    source, data = _load_visual_file(path, "图片", _MAX_IMAGE_DOWNLOAD_BYTES)
    mime = mimetypes.guess_type(str(source))[0] or ""
    return ImageContent(data=data, mime_type=mime if mime.startswith("image/") else fallback_mime)


def load_image_from_bytes(
    raw: bytes, mime_type: str = "image/jpeg",
) -> ImageContent:
    """从字节数据创建 ImageContent。"""
    return ImageContent(data=_encode_media(raw), mime_type=mime_type)


# 下载/读取的体积上限（防异常 URL 或超大文件一次性吃满内存；
# 压缩在读取之后，上限必须在读取之前）
_MAX_IMAGE_DOWNLOAD_BYTES = 32 * 1024 * 1024   # 图片 32MB
_MAX_VIDEO_DOWNLOAD_BYTES = 256 * 1024 * 1024  # 视频 256MB


def is_corrupt_inline_image(source: str) -> bool:
    """供应商拒绝多图请求后，离线检查常见内联图片能否通过容器校验。"""
    if not source.startswith(("data:image/png;base64,", "data:image/jpeg;base64,",
                              "data:image/webp;base64,", "data:image/gif;base64,")):
        return False
    if len(source) > (_MAX_IMAGE_DOWNLOAD_BYTES + 2) // 3 * 4 + 32:
        return False
    try:
        from PIL import Image

        raw = base64.b64decode(source.split(",", 1)[1])
        with Image.open(io.BytesIO(raw)) as image:
            image.verify()
    except (OSError, ValueError, SyntaxError, EOFError):
        return True
    except Exception as exc:
        # 解码器限制等不能证明内容损坏，交由端点处理。
        from core.log import log
        log(f"图片容器校验不可用: {type(exc).__name__}", "DEBUG", tag="媒体")
    return False


async def _download_visual(url: str, timeout: float, limit: int, label: str) -> tuple[str, str] | None:
    """按已解码的字节数限制响应，包含连接、重定向与传输的总时限。"""
    from core.log import log

    try:
        async with asyncio.timeout(timeout):
            async with async_network_client(timeout=timeout, follow_redirects=True) as client:
                async with client.stream("GET", url) as resp:
                    resp.raise_for_status()
                    size = resp.headers.get("content-length", "")
                    if size.isdecimal() and int(size) > limit:
                        raise ValueError(f"{label}超过体积上限")
                    raw = bytearray()
                    async for chunk in resp.aiter_bytes(chunk_size=64 * 1024):
                        if len(raw) + len(chunk) > limit:
                            raise ValueError(f"{label}超过体积上限")
                        raw.extend(chunk)
                    if not raw:
                        raise ValueError(f"{label}响应为空")
                    mime = resp.headers.get("content-type", "").partition(";")[0].strip().lower()
            return await asyncio.to_thread(_encode_media, raw), mime
    except Exception as exc:
        log(f"{label}下载失败 ({type(exc).__name__})", "DEBUG", tag="媒体")
        return None


async def download_image_to_base64(url: str, timeout: float = 30.0) -> Optional[ImageContent]:
    """在总时限和体积上限内流式下载图片，失败返回 None。"""
    result = await _download_visual(url, timeout, _MAX_IMAGE_DOWNLOAD_BYTES, "图片")
    if result is None:
        return None
    data, mime = result
    return ImageContent(data=data, mime_type=mime if mime.startswith("image/") else "image/jpeg")


# 常见图片格式的 base64 魔数前缀（避免把短 base64 误判为文件路径）
_IMAGE_SUFFIXES = {
    "/9j/": ".jpg", "iVBOR": ".png", "R0lGOD": ".gif", "UklGR": ".webp", "Qk2": ".bmp", "SUkq": ".tiff",
}
_BASE64_MAGIC_PREFIXES = tuple(_IMAGE_SUFFIXES)

# 常见视频扩展名（用于把视频文件从图片识别链路分流到视频识别链路）
_VIDEO_EXTENSIONS = {".mp4", ".mov", ".webm", ".mkv", ".avi", ".m4v", ".flv", ".wmv", ".3gp"}


def is_video_path(path: str) -> bool:
    """判断路径或 URL 是否指向视频文件（按扩展名/路径后缀识别）。"""
    clean = str(path).split("?", 1)[0].split("#", 1)[0]
    return Path(clean).suffix.lower() in _VIDEO_EXTENSIONS


def load_video_from_path(path: str | Path) -> VideoContent:
    """从文件路径加载视频并转为 base64 VideoContent（相对路径自动按工作区解析）。"""
    source, data = _load_visual_file(path, "视频", _MAX_VIDEO_DOWNLOAD_BYTES)
    mime = mimetypes.guess_type(str(source))[0] or ""
    return VideoContent(data=data, mime_type=mime if mime.startswith("video/") else "video/mp4")


async def download_video_to_base64(url: str, timeout: float = 120.0) -> Optional[VideoContent]:
    """按与本地视频相同的体积上限下载，避免在事件循环中编码大文件。"""
    result = await _download_visual(url, timeout, _MAX_VIDEO_DOWNLOAD_BYTES, "视频")
    if result is None:
        return None
    data, mime = result
    if not mime.startswith("video/"):
        mime = mimetypes.guess_type(url.partition("?")[0])[0] or ""
    return VideoContent(data=data, mime_type=mime if mime.startswith("video/") else "video/mp4")


def _looks_like_file_path(data: str) -> bool:
    """Detect if data string is a local file path rather than base64."""
    if data.startswith("data:"):
        return False
    if "." in data or "\\" in data or ":" in data:
        return True
    if data.startswith(_BASE64_MAGIC_PREFIXES) or "/" not in data:
        return False
    # 真实存在的路径优先（长度不设限：长路径也是路径）；
    # 不存在时按 base64 特征二次判断，
    # 避免不含魔数前缀的短 base64（小图标等）被误当路径丢弃
    try:
        if Path(data).exists():
            return True
        base64.b64decode(data, validate=True)
        return False
    except Exception:
        return True


async def ensure_base64(images: List[ImageContent]) -> List[ImageContent]:
    """确保所有图片都是 base64 格式，并自动压缩优化。

    自动处理三种来源：
    - URL → 下载并编码（失败保留原 URL，交由端点拉取）
    - 本地文件路径 → 读取并编码（失败则丢弃该图片，避免脏数据注入 LLM）
    - 已是 base64 → 直接使用

    每张图片加载后自动经过 optimize_for_vision 压缩。
    """
    prepared, _url_fallbacks, _failed = await ensure_base64_report(images)
    return prepared


# 单张图片的处理状态
PREPARED_OK = "ok"                    # 已归一为压缩后的 base64
PREPARED_URL_FALLBACK = "url_fallback"  # URL 下载失败，保留原 URL 交由端点兜底
PREPARED_FAILED = "failed"            # 本地路径加载失败，图片被丢弃


def _decode_inline_image(img: ImageContent) -> tuple[ImageContent, bytes]:
    """内联数据与 Data URL 共用格式、体积校验，返回原始编码及解码字节。"""
    data = img.data
    if data.startswith("data:"):
        header, separator, data = data.partition(",")
        if not separator or not header.startswith("data:image/") or not header.endswith(";base64"):
            raise ValueError("图片 Data URL 必须使用 data:image/<格式>;base64,<数据>")
        img = ImageContent(data=data, mime_type=header[5:-7])
    if len(data) > ((_MAX_IMAGE_DOWNLOAD_BYTES + 2) // 3) * 4:
        raise ValueError("图片超过体积上限")
    raw = base64.b64decode(data, validate=True)
    if not raw or len(raw) > _MAX_IMAGE_DOWNLOAD_BYTES:
        raise ValueError("图片为空或超过体积上限")
    return img, raw


def _persist_inline_image(image: ImageContent) -> str:
    if _looks_like_file_path(image.data):
        return image.data
    decoded, raw = _decode_inline_image(image)
    suffix = next((ext for prefix, ext in _IMAGE_SUFFIXES.items() if decoded.data.startswith(prefix)), None)
    if not suffix:
        suffix = mimetypes.guess_extension(decoded.mime_type) or ".jpg"
        if suffix not in {*_IMAGE_SUFFIXES.values(), ".avif"}:
            suffix = ".jpg"
    digest = hashlib.sha256(raw).hexdigest()[:32]
    target = Path(ConfigPaths.UPLOAD_DIR) / "image" / f"inbound_{digest}{suffix}"
    if not target.is_file() or target.stat().st_size != len(raw) or target.read_bytes() != raw:
        atomic_write_bytes(target, raw)
    return target.as_posix()


def may_be_inline_image(image: ImageContent) -> bool:
    """短图按编码特征判断，含明确路径字符的本地引用保留原路径。"""
    if image.data.startswith("data:"):
        return True
    if image.is_url or image.data.startswith(("http://", "https://")):
        return False
    data = image.data
    if "." in data or "\\" in data or ":" in data:
        return False
    return (len(data) > 500 or data.startswith(_BASE64_MAGIC_PREFIXES)
            or (len(data) >= 16 and len(data) % 4 == 0 and data.endswith("=")))


def image_reference_text(image: ImageContent) -> str:
    """工具回执与错误提示可以携带路径或地址，但不回显图片编码。"""
    return "[内联图片]" if may_be_inline_image(image) else image.data


async def image_attachment_source(image: ImageContent, *, invalid: str = "图片数据无效") -> str:
    """仅转存内联图片，重投复用文件名以维持消息判重，远程引用不触发下载。"""
    if not may_be_inline_image(image):
        return image.data
    try:
        return await asyncio.to_thread(_persist_inline_image, image)
    except ValueError as exc:
        from core.log import log
        log(f"内联图片不可用: {exc}", "WARNING", tag="媒体")
        return invalid


def _prepare_local_image(image: ImageContent) -> ImageContent:
    """文件读取、内联数据校验与压缩在同一工作线程内完成。"""
    if _looks_like_file_path(image.data):
        return optimize_for_vision(load_image_from_path(image.data))
    decoded, raw = _decode_inline_image(image)
    return _optimize_decoded(decoded, raw)


async def _prepare_one(img: ImageContent) -> tuple[ImageContent | None, str]:
    """处理单张图片，加载失败不影响同一条消息的其他图片。"""
    from core.log import log

    if img.is_url and not img.data.startswith("data:"):
        converted = await download_image_to_base64(img.data)
        if converted is None:
            log(f"图片下载失败，保留原 URL 兜底 ({img.data[:80]})", "DEBUG", tag="媒体")
            return img, PREPARED_URL_FALLBACK
        return await asyncio.to_thread(optimize_for_vision, converted), PREPARED_OK
    try:
        return await asyncio.to_thread(_prepare_local_image, img), PREPARED_OK
    except Exception as exc:
        log(f"图片加载失败: {str(exc)[:160]}", "WARNING", tag="媒体")
        return None, PREPARED_FAILED


async def ensure_base64_report(
    images: List[ImageContent],
    *,
    prepared_sources: list[str] | None = None,
) -> "tuple[List[ImageContent], List[str], List[str]]":
    """ensure_base64 的状态报告版：并行处理，返回 (成功图片, URL 回退列表, 失败列表)。

    URL 回退与彻底失败分开报告：回退图片仍注入上下文（端点可能抓得到），
    但调用方应告知 Agent 该图未经本地验证——端点同样抓不到时模型看到的
    是坏图，不知情会产生幻觉描述。
    需要核对投送时，prepared_sources 随成功图片按相同顺序追加转换前的引用。
    """
    results = await asyncio.gather(*(_prepare_one(img) for img in images))
    prepared: List[ImageContent] = []
    url_fallbacks: List[str] = []
    failed: List[str] = []
    for img, (loaded, status) in zip(images, results, strict=True):
        if status in (PREPARED_OK, PREPARED_URL_FALLBACK) and loaded is not None:
            prepared.append(loaded)
            if prepared_sources is not None:
                prepared_sources.append(img.data)
            if status == PREPARED_URL_FALLBACK:
                url_fallbacks.append(img.data[:80])
        else:
            failed.append(image_reference_text(img)[:80])
    return prepared, url_fallbacks, failed


def optimize_for_vision(
    image: ImageContent,
    *,
    max_long_edge: int = _MAX_LONG_EDGE,
    max_kb: int = _MAX_IMAGE_KB,
) -> ImageContent:
    """对发送给 LLM 的图片进行分辨率和体积优化。

    策略：先限制分辨率（效果最显著），再递减 JPEG 质量（保底）。
    1568px 长边是主流视觉模型的最佳分辨率上限（Claude 官方推荐值，
    OpenAI 在此分辨率下 tile 数合理，MiniMax 在支持范围内）。

    Args:
        max_long_edge: 最长边像素上限，超过则等比缩放
        max_kb: 体积上限（KB），超过则降低 JPEG 质量
    """
    if image.is_url or image.mime_type == "image/gif":
        return image

    try:
        raw = base64.b64decode(image.data)
    except Exception:
        return image
    return _optimize_decoded(image, raw, max_long_edge, max_kb)


def _optimize_decoded(
    image: ImageContent, raw: bytes, max_long_edge: int = _MAX_LONG_EDGE, max_kb: int = _MAX_IMAGE_KB,
) -> ImageContent:
    """已校验的内联图片复用解码结果。"""
    if image.mime_type == "image/gif":
        return image
    try:
        from PIL import Image as PILImage
    except ImportError:
        return image

    try:
        img: "PILImage.Image" = PILImage.open(io.BytesIO(raw))
        # PIL 是惰性解码：截断文件/DecompressionBomb 等错误在 size/resize/save
        # 才抛出，整个处理段都必须在 try 内——单张坏图不能炸穿整条回复链
        src_format = (img.format or "").upper()
        # 动图（GIF/动态PNG/动态WEBP）不重编码，保持原样
        if getattr(img, "is_animated", False) and src_format in ("GIF", "PNG", "WEBP"):
            return image

        w, h = img.size
        original_bytes = len(raw)
        max_bytes = max_kb * 1024
        needs_resize = max(w, h) > max_long_edge
        needs_compress = original_bytes > max_bytes
        # 视觉 API 不支持的容器格式（如 QQ 图片常见的 MPO）统一取首帧重编码为 JPEG
        needs_reencode = src_format not in ("JPEG", "PNG", "GIF", "WEBP")

        if not needs_resize and not needs_compress and not needs_reencode:
            return image

        if needs_resize:
            scale = max_long_edge / max(w, h)
            img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), PILImage.Resampling.LANCZOS)

        if img.mode in ("RGBA", "P", "LA"):
            img = img.convert("RGB")

        compressed = b""
        for quality in (85, 70, 55, 40):
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=quality, optimize=True)
            compressed = buf.getvalue()
            if len(compressed) <= max_bytes:
                break
    except Exception as exc:
        from core.log import log as _log
        _log(f"图片优化失败，按原样使用: {exc}", "DEBUG", tag="媒体")
        return image

    from core.log import log as _log
    _log(
        f"图片优化: {src_format} {w}x{h} ({original_bytes // 1024}KB) → "
        f"JPEG {img.size[0]}x{img.size[1]} ({len(compressed) // 1024}KB)",
        "DEBUG", tag="媒体",
    )
    return ImageContent(data=base64.b64encode(compressed).decode("utf-8"), mime_type="image/jpeg")


def build_multimodal_content(
    text: str,
    images: List[ImageContent],
    *,
    flat_url: bool = False,
) -> list[dict]:
    """将已准备的图片和文本序列化为多模态 content 数组，不执行 I/O 或压缩。

    Args:
        flat_url: 为 True 时使用 Ollama 兼容的扁平 image_url 格式。
    """
    parts: list[dict] = []
    if text:
        parts.append({"type": "text", "text": text})
    for img in images:
        parts.append(img.to_openai_block(flat_url=flat_url))
    return parts
