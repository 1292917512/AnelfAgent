"""工作区路径解析与媒体产物落盘 — 核心层共享工具。

路径解析经 workspace_paths_port 晚绑定端口获取
与文件工具一致的工作区解析/沙箱判定（端口未施绑时仅接受绝对路径）。
"""

from __future__ import annotations

import json
import os
from typing import Callable, List, NamedTuple

from agent.utils import media_files
from core.latebind import LateBinding
from core.network import async_network_client


class WorkspacePathFns(NamedTuple):
    """工作区路径解析函数集（entities.filesystem.paths 的端口载体）。

    agent → entities 跨层桥：媒体处理和权限匹配需与文件工具执行层完全一致的
    路径解析，经端口获取实现，不直接 import entities 内部模块。
    """

    get_root: Callable[[], str]
    resolve: Callable[[str], str]
    #: 沙箱准入判定（沙箱关闭时恒 True；缺省 True 兼容未携带判定的绑定）
    allowed: Callable[[str], bool] = lambda _p: True


#: 工作区路径解析端口（agent.runtime.wiring 以 entities 实现施绑）
workspace_paths_port: LateBinding[WorkspacePathFns] = LateBinding("workspace.paths")


def get_workspace_root() -> str:
    """工作区根目录（端口未施绑时使用核心层的同源解析）。"""
    if workspace_paths_port.bound:
        return workspace_paths_port.get().get_root()
    from core.path import workspace_root
    return workspace_root()


def resolve_workspace_path(path: str) -> str:
    """解析工具入参路径为绝对路径，越出工作区沙箱时抛 ValueError。

    沙箱开启时（含绝对路径）统一经端口判定；沙箱关闭/端口未施绑时
    绝对路径直用，相对路径基于工作区根解析。
    """
    if not path:
        return ""
    if workspace_paths_port.bound:
        fns = workspace_paths_port.get()
        resolved = fns.resolve(path)
        if not fns.allowed(resolved):
            raise ValueError(f"沙箱限制: {path} 不在工作目录内")
        return resolved
    if os.path.isabs(path):
        return os.path.normpath(path)
    raise ValueError("相对路径需要 workspace 解析（请传绝对路径）")


def to_image_value(path_or_url: str) -> str:
    """将图片输入规范化为 URL 或 data:base64；本地路径做沙箱校验并读文件转码。"""
    if path_or_url.startswith(("http://", "https://", "data:image/", "mm_file://")):
        return path_or_url
    from agent.llm.image_utils import load_image_from_path

    image = load_image_from_path(resolve_workspace_path(path_or_url), fallback_mime="image/png")
    return f"data:{image.mime_type};base64,{image.data}"


def parse_subject_reference(value: str) -> List[str]:
    """解析主体参考图片参数：支持单个路径/URL 或 JSON 字符串数组。"""
    value = value.strip()
    if not value:
        return []
    if value.startswith("["):
        try:
            items = json.loads(value)
            if isinstance(items, list):
                return [str(item) for item in items if str(item).strip()]
        except json.JSONDecodeError:
            pass
    return [value]


def _upload_dir(kind: str) -> str:
    return os.path.join(os.path.abspath(get_workspace_root()), "uploads", kind)


def save_audio(audio_bytes: bytes, fmt: str = "mp3", prefix: str = "gen", kind: str = "audio") -> str:
    """保存音频到工作区相应的媒体目录。"""
    return media_files.save_bytes(audio_bytes, _upload_dir(kind), f".{fmt}", prefix)


async def save_images(image_results: List[str], prefix: str = "gen") -> List[str]:
    """按生成顺序保存图片到工作区。"""
    return await media_files.save_images(
        image_results, _upload_dir("image"), lambda timeout: async_network_client(timeout=timeout), prefix,
    )


async def save_video(video_url: str, prefix: str = "gen") -> str:
    """将视频流式保存到工作区。"""
    return await media_files.save_video(
        video_url, _upload_dir("video"), lambda timeout: async_network_client(timeout=timeout), prefix,
    )
