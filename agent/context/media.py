"""图片内容块的准备与当前上下文内去重。

模型可见：原图及加载失败提示经 user 多模态消息呈现，不生成图片描述。
Token：相同图像内容在当前上下文中只保留一份，避免重复视觉输入。
缓存：只生成待追加的内容块，不修改已有消息或稳定前缀。
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Literal

from agent.llm import image_utils
from agent.llm.config import LLMClientConfig
from agent.llm.types import ImageContent
from agent.messages.media import media_reference

_image_target: ContextVar[Literal["none", "url", "all"]] = ContextVar("tool_image_target", default="none")


@contextmanager
def tool_image_target(config: LLMClientConfig | None) -> Iterator[None]:
    """将本次工具结果接收方的图片输入能力传入工具，不向工具传递客户端或凭据。"""
    target: Literal["none", "url", "all"] = "none"
    if config is not None and config.supports_vision:
        if config.supports_base64_vision:
            target = "all"
        elif config.supports_url_vision:
            target = "url"
    token = _image_target.set(target)
    try:
        yield
    finally:
        _image_target.reset(token)


def can_present_tool_image(source: str) -> bool:
    """Base64 接收方可由上下文代为下载，纯 URL 接收方仅接受网络图片。"""
    target = _image_target.get()
    return target == "all" or (target == "url" and source.startswith(("https://", "http://")))


def _already_present(
    prepared: Sequence[ImageContent], messages: Sequence[Mapping[str, Any]],
) -> dict[str, str]:
    """仅与候选编码做全量比较，不切片或复制历史中的大型 Data URL。"""
    if not prepared or not messages:
        return {}
    candidates: dict[int, list[str]] = {}
    for image in prepared:
        candidates.setdefault(len(image.data), []).append(image.data)
    seen: dict[str, str] = {}
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "image_url":
                continue
            value = block.get("image_url")
            url = value.get("url") if isinstance(value, dict) else value
            if not isinstance(url, str):
                continue
            start = url.find(",") + 1 if url.startswith("data:image/") else 0
            for data in candidates.get(len(url) - start, ()):
                if url.endswith(data):
                    seen[data] = url
                    break
    return seen


async def build_image_blocks(
    images: list[ImageContent],
    config: LLMClientConfig,
    existing_messages: Sequence[Mapping[str, Any]] = (),
    *,
    presented: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """组装图片块。需要回执时记录原始引用到最终 URL（包括复用已有原图）的对应关系。"""
    sources = list({
        (image.data, image.mime_type): ImageContent.from_source(image.data, image.mime_type)
        for image in images
    }.values())
    duplicates = 0
    references: list[str] = []
    origins: list[str] = []
    if config.supports_base64_vision:
        options = {"prepared_sources": origins} if presented is not None else {}
        prepared, fallbacks, failed = await image_utils.ensure_base64_report(sources, **options)
    else:
        prepared = [image for image in sources if image.is_url]
        origins = [image.data for image in prepared]
        failed = []
        for image in sources:
            if not image.is_url:
                path = await image_utils.image_attachment_source(image, invalid="")
                if not path:
                    failed.append(image_utils.image_reference_text(image)[:80])
                else:
                    references.append(media_reference("image", path))
        fallbacks = []
    seen = _already_present(prepared, existing_messages)
    blocks: list[dict[str, Any]] = []
    for index, image in enumerate(prepared):
        if image.is_url and not config.supports_url_vision:
            failed.append(image.data[:80])
            fallbacks = []
            continue
        key = image.data
        if key in seen:
            duplicates += 1
        else:
            block = image.to_openai_block(flat_url=config.use_flat_image_url)
            blocks.append(block)
            value = block["image_url"]
            seen[key] = value if isinstance(value, str) else value["url"]
        if presented is not None and index < len(origins):
            presented[origins[index]] = seen[key]
    notices: list[str] = []
    if references:
        notices.append("当前对话模型只接收网络图片，以下原图未直传，需要时可用 recognize_image 查看。"
                       + " ".join(references))
    if duplicates:
        notices.append(f"{duplicates} 张相同图片已在当前上下文中，请直接查看已有原图，无需再次识别。")
    if fallbacks:
        notices.append(
            f"{len(fallbacks)} 张图片本地下载失败（{'; '.join(fallbacks)}），已按原 URL 直传给端点；"
            "若仍看不到图片，请如实说明，不要描述未看到的内容。"
        )
    if failed:
        notices.append(
            f"{len(failed)} 张图片加载失败或不符合当前模型的图片传输格式"
            f"（{'; '.join(failed)}），未包含在消息中，请如实说明。"
        )
    if notices:
        blocks.append({"type": "text", "text": "[系统提示] " + " ".join(notices)})
    return blocks
