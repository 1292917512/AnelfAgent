"""视觉输入载荷失败时的有限、可审计恢复。

Model Experience:
- 模型看到什么：发送副本标出未送达的图片，保留其余图片、文字和工具回执。
- token 影响：多图解析失败且能定位损坏内容时，增加一次保留其余图片的尝试；
  格式重试和文字回退各至多一次。正常发送无增量。
- 缓存影响：仅在出错后规整请求副本，原始执行记录、工具目录与无关前缀保持完整。
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence, Set
from typing import Any

_IMAGE_BLOCK_TYPES = frozenset({"image", "image_url", "input_image"})
_IMAGE_ERROR_PATTERNS = (
    "image input",
    "image format",
    "image parse",
    "parse image",
    "invalid image",
    "unsupported image",
    "image_url",
    "input_image",
    "图片输入",
    "图片格式",
    "图片解析",
    "图像输入",
    "图像格式",
    "图像解析",
)

_RECOVERY_NOTE = (
    "[视觉输入恢复] 标为“原图暂未投送”的图片载荷被端点拒绝，原图与工具回执保留在执行记录中。"
    "请结合已投送的图片和文字证据作答，明确指出未能确认的细节。需要补看缺失图片时，"
    "可显式指定 provider 调用 recognize_image 走独立识别链。"
)
_IMAGE_PLACEHOLDER = "[原图暂未投送：当前模型端点无法解析图片载荷]"


def _content_has_image(content: Any) -> bool:
    """判断一段多模态内容是否含图片块。"""
    return isinstance(content, list) and any(
        isinstance(part, Mapping) and part.get("type") in _IMAGE_BLOCK_TYPES
        for part in content
    )


def has_image_inputs(messages: Sequence[Mapping[str, Any]]) -> bool:
    """判断消息链是否含需要供应商解析的图片块。"""
    return any(_content_has_image(message.get("content")) for message in messages)


def is_image_input_error(
        exc: BaseException,
        messages: Sequence[Mapping[str, Any]],
) -> bool:
    """判断异常是否是带图片请求的供应商图片格式/解析失败。"""
    if not has_image_inputs(messages):
        return False
    message = str(exc).lower()
    if not message:
        return False
    if any(pattern in message for pattern in _IMAGE_ERROR_PATTERNS):
        return True
    return "image" in message and ("parse" in message or "format" in message)


def alternate_image_url_format(
        messages: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]] | None:
    """复制消息并在嵌套/扁平 ``image_url`` 之间切换，无法切换则返回 None。"""
    result: list[dict[str, Any]] = []
    changed = False
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list):
            result.append(dict(message))
            continue
        parts: list[Any] = []
        message_changed = False
        for part in content:
            if not isinstance(part, Mapping) or part.get("type") != "image_url":
                parts.append(part)
                continue
            value = part.get("image_url")
            if isinstance(value, Mapping) and isinstance(value.get("url"), str):
                parts.append({**part, "image_url": value["url"]})
                message_changed = True
            elif isinstance(value, str) and value:
                parts.append({**part, "image_url": {"url": value}})
                message_changed = True
            else:
                parts.append(part)
        if message_changed:
            result.append({**message, "content": parts})
            changed = True
        else:
            result.append(dict(message))
    return result if changed else None


def image_block_source(part: Any) -> str | None:
    """提取线格式里的图片引用，扁平和嵌套 URL 指向同一个输入。"""
    if not isinstance(part, Mapping) or part.get("type") not in _IMAGE_BLOCK_TYPES:
        return None
    value = part.get("image_url") or part.get("source") or part.get("file_id")
    if isinstance(value, Mapping):
        if value.get("type") == "base64" and isinstance(value.get("data"), str):
            return f"data:{value.get('media_type', '')};base64,{value['data']}"
        value = value.get("url") or value.get("file_id")
    if isinstance(value, str):
        return value
    # 缺少引用的非法图片块也能在后续请求中定位。
    return json.dumps(part, sort_keys=True, ensure_ascii=False)


def image_input_sources(messages: Sequence[Mapping[str, Any]]) -> set[str]:
    """收集请求中可核对的图片引用，用于解析恢复和提供者投送确认。"""
    sources: set[str] = set()
    for message in messages:
        content = message.get("content")
        if isinstance(content, list):
            for part in content:
                source = image_block_source(part)
                if source is not None:
                    sources.add(source)
    return sources


def strip_image_inputs_for_recovery(
        messages: Sequence[Mapping[str, Any]],
        rejected: Set[str] | None = None,
) -> list[dict[str, Any]]:
    """以原位置的占位符替换指定图片，保留其他输入及一条恢复说明。

    这是发送副本的降级，不修改调用方持有的完整消息链，因此不会抹掉原图、
    工具回执或续跑所需的审计事实。
    """
    result: list[dict[str, Any]] = []
    removed = 0
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list):
            result.append(dict(message))
            continue
        kept: list[Any] = []
        removed_here = 0
        for part in content:
            source = image_block_source(part)
            if source is not None and (rejected is None or source in rejected):
                removed_here += 1
                kept.append({"type": "text", "text": _IMAGE_PLACEHOLDER})
            else:
                kept.append(part)
        if not removed_here:
            result.append(dict(message))
            continue
        removed += removed_here
        result.append({**message, "content": kept})

    if removed:
        result.append({
            "role": "system",
            "content": _RECOVERY_NOTE,
            "_layer": "recovery",
            "_source": {"origin": "image_transport_recovery", "removed": removed},
        })
    return result
