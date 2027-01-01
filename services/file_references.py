"""文件引用在消息标签和工作区链接之间转换。

模型看到经沙箱解析的 file/dir 路径标签，不预读文件；每条引用仅增加路径 token。
引用随用户消息进入历史追加区，不修改 stable/summary 缓存前缀。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import TypedDict
from urllib.parse import quote, unquote

from core.path import parse_upload_url, upload_path_to_url, upload_url_for
from core.tags import etag_all, strip_functional_tags, tag_label
from services.workspace import WorkspaceError, WorkspaceService


class UploadedMedia(TypedDict):
    """已存在的上传资源在历史消息中的展示字段。"""

    media_type: str
    url: str
    caption: str


def message_uploads(text: str) -> dict[str, UploadedMedia]:
    """将消息尾部的站内附件映射到已有上传接口，不读取、转存或下载文件。"""
    uploads: dict[str, UploadedMedia] = {}
    if "[media_" not in text:
        return uploads
    lines = text.rstrip().split("\n")
    start = len(lines)
    while start and lines[start - 1].startswith(("[media_type:", "[media_file:")):
        start -= 1
    for line in lines[start:]:
        if strip_functional_tags(line).strip():
            continue
        for key, source in etag_all(line):
            if key == "media_file":
                _, _, source = source.partition(":")
            elif key != "media_path":
                continue
            parsed = parse_upload_url(source)
            if not parsed and Path(source).is_absolute() and (url := upload_path_to_url(source)):
                parsed = parse_upload_url(url)
            if not parsed or parsed[0] not in {"image", "audio", "video", "file"}:
                continue
            kind, filename = parsed
            # 上传时添加的毫秒时间戳只用于区分存储路径。
            caption = re.sub(r"^\d{13}_(?=.)", "", filename)
            uploads[source] = {"media_type": kind, "url": upload_url_for(kind, filename), "caption": caption}
    return uploads


_LINK_OR_CODE = re.compile(
    r"(?P<code>"
    r"^ {0,3}(?P<ticks>`{3,})[^\n]*\n[\s\S]*?(?:^ {0,3}(?P=ticks)`*[ \t]*(?:\n|$)|\Z)"
    r"|^ {0,3}(?P<tildes>~{3,})[^\n]*\n[\s\S]*?(?:^ {0,3}(?P=tildes)~*[ \t]*(?:\n|$)|\Z)"
    r"|(?P<inline>`+)(?!`)[\s\S]*?(?<!`)(?P=inline)(?!`))"
    r"|\[(?:\\.|[^\]\\])+\]\(\./(?P<path>[^\s()]+)\)",
    re.MULTILINE,
)


def resolve_reference_path(path: str) -> tuple[Path, bool]:
    """解析工作区引用，返回沙箱内绝对路径与目录标记。"""
    root = "project" if path.startswith("project:") else "workspace"
    if root == "project":
        path = path[len("project:"):]
    is_dir = path.startswith("dir:")
    if is_dir:
        path = path[len("dir:"):]
    if (not path or path.startswith(("/", "\\")) or re.match(r"^[a-zA-Z]:", path)
            or any(ord(char) < 32 for char in path) or ".." in path.replace("\\", "/").split("/")):
        raise ValueError("文件引用必须位于对应的工作区或项目目录内")
    try:
        resolved = Path(WorkspaceService().resolve(path.replace("\\", "/"), root))
    except WorkspaceError as exc:
        raise ValueError(exc.detail) from exc
    return resolved, is_dir or resolved.is_dir()


def expand_file_references(message: str) -> str:
    """将正文中的工作区链接转为可直接调用工具的路径标签，保留代码片段。"""
    def replace(match: re.Match[str]) -> str:
        if match["code"] is not None:
            return match[0]
        resolved, is_dir = resolve_reference_path(unquote(match["path"], errors="strict"))
        return tag_label("dir" if is_dir else "file", resolved.as_posix())

    return _LINK_OR_CODE.sub(replace, message)


def display_reference_tag(key: str, value: str) -> str:
    """将可定位的文件标签还原为链接，其余标签保留可读值。"""
    if key not in {"file", "dir"}:
        return value
    path = Path(value)
    if not path.is_absolute():
        return value
    workspace = WorkspaceService()
    for root in ("workspace", "project"):
        try:
            relative = path.resolve().relative_to(Path(workspace.resolve_root(root)).resolve())
        except (ValueError, OSError):
            continue
        prefix = "project:" if root == "project" else ""
        prefix += "dir:" if key == "dir" else ""
        target = quote(prefix + relative.as_posix(), safe="/")
        name = path.name.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")
        return f"[{name}](./{target})"
    return value
