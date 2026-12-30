"""视觉输入的能力适配与传输失败恢复。

Model Experience:
- 模型看到什么：发送副本标出未送达的图片，保留其余图片、文字和工具回执。
- token 影响：不兼容的历史图片转为短提示，不额外请求模型。多图解析失败且能定位损坏内容时，
  增加一次保留其余图片的尝试。格式重试和文字回退各至多一次。
- 缓存影响：只规整本次请求副本，原始执行记录、工具目录与无关前缀保持完整。
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence, Set
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from agent.llm.config import LLMClientConfig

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


def _map_images(
    messages: Sequence[Mapping[str, Any]],
    replace: Callable[[Mapping[str, Any]], dict[str, Any] | None],
) -> tuple[list[dict[str, Any]], int]:
    """仅复制改动的图片所在消息。未改动的工具回执依赖原对象进行预算裁剪和送达确认。"""
    result: list[dict[str, Any]] = []
    changed = 0
    for message in messages:
        content = message.get("content")
        parts: list[Any] | None = None
        if isinstance(content, list):
            for index, part in enumerate(content):
                if not isinstance(part, Mapping) or part.get("type") not in _IMAGE_BLOCK_TYPES:
                    continue
                replacement = replace(part)
                if replacement is not None:
                    if parts is None:
                        parts = content.copy()
                    parts[index] = replacement
                    changed += 1
        if parts is not None:
            result.append({**message, "content": parts})
        else:
            result.append(message if isinstance(message, dict) else dict(message))
    return result, changed


def _alternate_url(part: Mapping[str, Any]) -> dict[str, Any] | None:
    if part.get("type") != "image_url":
        return None
    value = part.get("image_url")
    if isinstance(value, Mapping) and isinstance(value.get("url"), str):
        return {**part, "image_url": value["url"]}
    if isinstance(value, str) and value:
        return {**part, "image_url": {"url": value}}
    return None


def alternate_image_url_format(
        messages: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]] | None:
    """在嵌套和扁平图片 URL 之间切换，无法切换时返回 None。"""
    result, changed = _map_images(messages, _alternate_url)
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


def images_for_model(
    messages: list[dict[str, Any]], config: LLMClientConfig | None,
) -> list[dict[str, Any]]:
    """按当前对话模型的能力装配历史图片，保留执行链以便切回。"""
    if config is None or not has_image_inputs(messages):
        return messages
    inline = config.supports_vision and config.supports_base64_vision
    remote = config.supports_vision and config.supports_url_vision
    flat = config.supports_vision and config.use_flat_image_url

    def adapt(part: Mapping[str, Any]) -> dict[str, Any] | None:
        # 只读 URL，不为类型判断拼接整幅 base64 图片。
        value = part.get("image_url") or part.get("source")
        url = value.get("url") if isinstance(value, Mapping) else value
        is_remote = isinstance(url, str) and url[:8].lower().startswith(("http://", "https://"))
        if not (remote if is_remote else inline):
            return {"type": "text", "text": "原图未发送，当前对话模型不支持此图片格式。"}
        if flat != isinstance(part.get("image_url"), str):
            return _alternate_url(part)
        return None

    result, changed = _map_images(messages, adapt)
    return result if changed else messages


def strip_image_inputs_for_recovery(
        messages: Sequence[Mapping[str, Any]],
        rejected: Set[str] | None = None,
) -> list[dict[str, Any]]:
    """端点拒绝图片时，只替换被拒绝的图片并附一条恢复说明。"""
    def omit(part: Mapping[str, Any]) -> dict[str, Any] | None:
        if rejected is None or image_block_source(part) in rejected:
            return {"type": "text", "text": _IMAGE_PLACEHOLDER}
        return None

    result, removed = _map_images(messages, omit)

    if removed:
        result.append({
            "role": "system",
            "content": _RECOVERY_NOTE,
            "_layer": "recovery",
            "_source": {"origin": "image_transport_recovery", "removed": removed},
        })
    return result
