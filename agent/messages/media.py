"""持久化媒体消息与入站附件引用。

模型可见：入站附件、可用状态、原生分组和可选的下载提示跟随发送者原文，出站媒体由工具回执提供引用。
Token 影响：地址只在附件引用中给出一次，远程附件按需增加一条简短提示和来源标签。
缓存影响：随原消息追加，重读历史时保持一致，不修改稳定前缀。
"""

from __future__ import annotations

import math
import os
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, Field

from core.tags import tag_label

if TYPE_CHECKING:
    from agent.channel.schemas import MessageSegment


class MediaMessage(BaseModel):
    """单次媒体投递的展示信息；cid 用于归并实时消息与持久化历史。"""

    cid: str = Field(min_length=1)
    media_type: Literal["image", "voice", "audio", "video", "file"]
    url: str = Field(min_length=1)
    caption: str = ""


def media_path_reference(source: str) -> str:
    """路径采用正斜杠，保留 URL 和图像数据原文。"""
    if "\\" in source and not source.startswith(("http://", "https://", "data:")):
        source = Path(source).as_posix()
    return tag_label("media_path", source)


def media_reference(kind: str, source: str) -> str:
    return tag_label("media_type", kind) + media_path_reference(source)


def segment_source(segment: MessageSegment) -> str:
    """平台缓存不可读时优先使用远程地址，文件 ID 由原平台处理。"""
    if segment.file_path and os.path.isfile(segment.file_path):
        return segment.file_path
    return segment.url


def segment_reference(segment: MessageSegment, adapter: str) -> str:
    """把工具的参数名和本附件字段对应起来，不拼接可执行的参数值。"""
    kind = segment.type.value
    source = segment_source(segment) if segment.url or segment.file_id else segment.file_path
    if segment.transient_url and source == segment.url and segment.file_id and segment.download_tool:
        source = ""
    if not source and not segment.file_id:
        return ""
    line = media_reference(kind, source or "未下载")
    if segment.file_id:
        line += tag_label("media_file_id", segment.file_id)
    if segment.media_group_id:
        line += tag_label("media_group", segment.media_group_id)
    if segment.download_status:
        line += tag_label("media_status", segment.download_status)
    if segment.duration > 0 and math.isfinite(segment.duration):
        line += tag_label("media_duration", f"{segment.duration:g}s")
    hints = []
    if source.startswith(("http://", "https://")):
        if kind in ("voice", "audio"):
            hints.append("voice_to_text(audio_source=media_path)，需留存时加 ingest=true")
        hints.append("web_download(url=media_path)")
    elif not source and segment.file_id and segment.download_status != "too_large":
        tool = segment.download_tool or ("qq_download_file" if adapter == "qq" else "")
        if tool and segment.transient_url:
            hints.append(f"{tool}，使用原会话、原消息 ID 和 media_file_id")
        elif tool:
            hints.append(f"{tool}(file_id=media_file_id)")
    if (not source or hints) and segment.file_name:
        hints.insert(0, segment.file_name)
    if r"\[" in line or r"\]" in line:
        hints.append("传参时去掉方括号前的转义反斜杠")
    if hints:
        line += tag_label("media_hint", " · ".join(hints))
    return line
