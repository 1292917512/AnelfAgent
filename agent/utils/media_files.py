"""模型客户端与工作区共用的媒体落盘，调用方提供目标目录和带网络策略的客户端。

模型可见：使用唯一文件名返回已完整保存的原图、音频或视频，部分失败时保留成功项。
Token：仅返回文件路径和失败序号，避免把原始编码写入诊断。
缓存：只影响工具结果，稳定前缀不变。
"""

from __future__ import annotations

import asyncio
import base64
import os
import time
import uuid
from collections.abc import Callable, Sequence
from contextlib import AsyncExitStack
from pathlib import Path

import httpx

from core.file_utils import atomic_binary_writer, atomic_write_bytes
from core.log import log

ClientFactory = Callable[[float], httpx.AsyncClient]


class ImageSaveError(RuntimeError):
    """远端已生成，部分或全部结果未能保存。"""

    def __init__(self, saved: list[str], failed: list[int]) -> None:
        super().__init__("部分图片未能保存" if saved else "图片未能保存")
        self.saved = saved
        self.failed = failed


def _target(directory: str, prefix: str, suffix: str) -> Path:
    name = f"{prefix}_{time.time_ns()}_{uuid.uuid4().hex[:12]}{suffix}"
    if "/" in name or "\\" in name:
        raise ValueError("媒体文件名不能包含路径分隔符")
    return Path(directory) / name


def _reference(path: Path) -> str:
    try:
        return Path(os.path.relpath(path)).as_posix()
    except ValueError:
        # Windows 允许将工作区迁到另一个盘符。
        return path.absolute().as_posix()


def save_bytes(data: bytes, directory: str, suffix: str, prefix: str = "gen") -> str:
    """发布完整的二进制产物，避免并发请求使用同一文件名。"""
    if not data:
        raise ValueError("媒体内容为空")
    target = _target(directory, prefix, suffix)
    atomic_write_bytes(target, data)
    return _reference(target)


def _image_suffix(mime: str) -> str:
    return ".webp" if "webp" in mime else ".png" if "png" in mime else ".jpg"


def _save_inline_image(source: str, directory: str, prefix: str) -> str:
    header, data = source.split(",", 1)
    return save_bytes(base64.b64decode(data, validate=True), directory, _image_suffix(header), prefix)


async def _download(client: httpx.AsyncClient, url: str, directory: str, prefix: str, *, video: bool) -> str:
    async with client.stream("GET", url, follow_redirects=True) as response:
        response.raise_for_status()
        suffix = ".mp4" if video else _image_suffix(response.headers.get("content-type", "image/png"))
        target = _target(directory, prefix, suffix)
        with atomic_binary_writer(target) as file:
            async for chunk in response.aiter_bytes(chunk_size=256 * 1024):
                await asyncio.to_thread(file.write, chunk)
            if not file.tell():
                raise ValueError("媒体响应为空")
    return _reference(target)


async def save_images(
    results: Sequence[str], directory: str, client_factory: ClientFactory, prefix: str = "gen",
) -> list[str]:
    """按返回顺序保存，远程图片共享一个连接池，内联图片无需网络客户端。"""
    saved: list[str] = []
    failed: list[int] = []
    async with AsyncExitStack() as stack:
        client: httpx.AsyncClient | None = None
        for index, source in enumerate(results, 1):
            try:
                if source.startswith("data:image/"):
                    path = await asyncio.to_thread(_save_inline_image, source, directory, prefix)
                else:
                    if client is None:
                        client = await stack.enter_async_context(client_factory(60.0))
                    async with asyncio.timeout(60.0):
                        path = await _download(client, source, directory, prefix, video=False)
                saved.append(path)
            except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError) as exc:
                failed.append(index)
                log(f"第 {index} 张图片保存失败 ({type(exc).__name__})", "WARNING", tag="媒体")
    if failed:
        raise ImageSaveError(saved, failed)
    return saved


async def save_video(url: str, directory: str, client_factory: ClientFactory, prefix: str = "gen") -> str:
    """视频响应分块落盘，中断或取消时由原子写入器撤销未完成文件。"""
    async with asyncio.timeout(300.0), client_factory(300.0) as client:
        return await _download(client, url, directory, prefix, video=True)
