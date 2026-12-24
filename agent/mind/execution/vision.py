"""会话媒体处理：视觉模型直传、非视觉模型引用与图片转存。

模型可见：入站图片归属发送者，工具图片注明调用的序号与名称，失败明确提示。
Token：每个带图工具约增加十个标记，内联编码不进入文字，当前上下文中的原图只注入一次。
缓存：入站图片保留消息归属，工具图片追加在整批回执之后，不改已有前缀。
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, Dict, List

from agent.context.media import build_image_blocks
from agent.llm.image_utils import image_attachment_source, image_reference_text, may_be_inline_image
from agent.llm.types import ImageContent
from agent.messages.media import media_path_reference, media_reference
from agent.mind.model_route import execution_client
from core.log import log
from core.tool_results import parse_tool_result_json

if TYPE_CHECKING:
    from agent.messages import Everything
    from agent.mind.mind import Mind


def _direct_image_target(messages: list[dict], anything: Everything) -> int:
    """定位显式传图的原消息；未持久化的输入在当前请求中保留自己的正文。"""
    matches = []
    for i, message in enumerate(messages):
        src = message.get("_source") or {}
        if message.get("role") != "user" or src.get("origin") != "conversation":
            continue
        if anything._conversation_row_id:
            if src.get("id") == anything._conversation_row_id:
                return i
        elif src.get("ts_ns") == anything.created_ts_ns:
            matches.append(i)
    if len(matches) == 1:
        return matches[0]
    messages.append({**anything.get_agent_dic(), "role": "user", "_source": {"origin": "reply_input"}})
    return len(messages) - 1


async def apply_vision(
        mind: Mind,
        messages: List[Dict],
        images_by_row: Mapping[int, list[ImageContent]],
        *,
        existing_messages: Sequence[Mapping] = (),
        direct: tuple[Everything, list[ImageContent]] | None = None,
) -> List[Dict]:
    """按会话行号将图片附回真实发送者，工具与上下文提供者的 user 消息不接收入站附件。"""
    if not images_by_row and not direct:
        return messages
    config = getattr(execution_client(mind.models), "config", None)
    vision = config is not None and getattr(config, "supports_vision", False)
    result = list(messages)
    direct_index = _direct_image_target(result, direct[0]) if direct else None
    for i, message in enumerate(result):
        source = message.get("_source") or {}
        row_id = source.get("id")
        images = []
        if isinstance(row_id, int) and source.get("origin") == "conversation" and message.get("role") == "user":
            images = images_by_row.get(row_id, [])
        if direct and i == direct_index:
            images = [*images, *direct[1]]
        if not images:
            continue
        content = message.get("content", "")
        if isinstance(content, str):
            for img in images:
                if len(img.data) <= len(content) and may_be_inline_image(img):
                    original = media_path_reference(img.data)
                    if original in content:
                        path = await image_attachment_source(img)
                        content = content.replace(original, media_path_reference(path))
                        continue
                if not vision and source.get("origin") == "reply_input":
                    content += "\n" + media_reference("image", await image_attachment_source(img))
        if config is not None and vision:
            blocks = await build_image_blocks(images, config, [*existing_messages, *result])
            parts = list(content) if isinstance(content, list) else []
            if isinstance(content, str) and content:
                parts.append({"type": "text", "text": content})
            content = parts + blocks
        result[i] = {**message, "content": content}
    return result


# 单个工具结果允许附带的最大图片数（防上下文膨胀）
_MAX_TOOL_RESULT_IMAGES = 6


def split_multimodal_result(output: str) -> tuple[str, list[ImageContent]]:
    """在文本预算处理前提取工具原图，内联数据不作为普通文字重复投送。"""
    if '"_multimodal"' not in output:
        return output, []
    parsed = parse_tool_result_json(output)
    if not isinstance(parsed, dict) or not parsed.get("_multimodal") or parsed.get("success") is False:
        return output, []
    references = parsed.get("images")
    if not isinstance(references, list):
        return output, []
    unique = dict.fromkeys(p for p in references if isinstance(p, str) and p)
    images = [ImageContent.from_source(p) for p in list(unique)[:_MAX_TOOL_RESULT_IMAGES]]
    parsed["images"] = [image_reference_text(image) for image in images]
    if len(unique) > len(images):
        parsed["omitted_images"] = len(unique) - len(images)
    path = parsed.get("image_path")
    if isinstance(path, str):
        parsed["image_path"] = image_reference_text(ImageContent(data=path))
    return json.dumps(parsed, ensure_ascii=False), images


async def _append_multimodal_result(
        mind: Mind,
        tool_chain: List[Dict],
        images: list[ImageContent],
        *,
        existing_messages: Sequence[Mapping] = (),
        tool_name: str = "",
        position: int = 0,
        sensitive_result: bool = False,
) -> None:
    """将工具原图或加载失败提示追加到批次尾部，已有原图只追加复用提示。"""
    if not images:
        return
    config = getattr(execution_client(mind.models), "config", None)
    if config is None or not getattr(config, "supports_vision", False):
        return

    blocks = await build_image_blocks(images, config, [*existing_messages, *tool_chain])
    if blocks:
        caption = f"本批第 {position} 项 {tool_name} 的图片。" if tool_name else "上方工具返回的图片。"
        message: dict[str, Any] = {
            "role": "user", "content": [{"type": "text", "text": caption}, *blocks],
            "_layer": "tool_chain", "_source": {"origin": "tool_media", "tool": tool_name, "position": position},
        }
        if sensitive_result:
            message["_sensitive_result"] = True
        tool_chain.append(message)
    count = sum(block["type"] == "image_url" for block in blocks)
    log(f"多模态工具结果: 注入 {count} 张候选图片", "DEBUG", tag="思维")
