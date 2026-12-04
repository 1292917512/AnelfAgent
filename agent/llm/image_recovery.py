"""视觉输入载荷失败时的有限、可审计恢复。

Model Experience:
- 模型看到什么：先保留原图尝试兼容的 ``image_url`` 形态；仍失败时只发送
  去除图片块的副本，并明确说明原始图片与工具回执仍在执行链中。
- token 影响：图片解析失败最多增加一次兼容载荷请求和一次文字证据请求，
  不会无限重试；文字回退只增加一条短的动态恢复说明。
- 缓存影响：所有恢复都操作本次请求副本和动态尾部，不改稳定前缀或持久化的
  原始工具回执；后续轮次仅在当前模型会话内沿用降级标记。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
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
    "[视觉输入恢复] 当前模型端点拒绝了解析图片载荷。原始图片与此前工具回执仍保留在"
    "执行记录中，但本轮不能确认模型实际看到了图片；请只依据已经返回的文字证据作答，"
    "无法确认的视觉细节必须明确说明，不得猜测。若仍需视觉信息，请显式指定 provider 调用"
    " recognize_image 走独立识别链，不要继续使用 auto 直注原图。"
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


def strip_image_inputs_for_recovery(
        messages: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """复制消息并去除图片块，保留文字内容及一条明确的恢复说明。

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
            if isinstance(part, Mapping) and part.get("type") in _IMAGE_BLOCK_TYPES:
                removed_here += 1
            else:
                kept.append(part)
        if not removed_here:
            result.append(dict(message))
            continue
        removed += removed_here
        kept.append({"type": "text", "text": _IMAGE_PLACEHOLDER})
        result.append({**message, "content": kept})

    if removed:
        result.append({
            "role": "system",
            "content": _RECOVERY_NOTE,
            "_layer": "recovery",
            "_source": {"origin": "image_transport_recovery", "removed": removed},
        })
    return result
