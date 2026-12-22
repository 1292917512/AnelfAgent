"""会话媒体处理：视觉模型直传、非视觉模型引用与图片转存。

模型可见：入站图片和工具图片共用原图加载，失败明确提示，不另起识图调用。
Token：工具内联图片与文字分离；当前上下文中的相同原图不重复注入。
缓存：入站图片保留消息归属，工具图片追加在整批回执之后，不改已有前缀。
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Dict, List

from agent.context.media import build_image_blocks
from agent.llm.types import ImageContent
from agent.messages.media import media_path_reference
from core.log import log
from core.tool_results import parse_tool_result_json

if TYPE_CHECKING:
    from agent.messages import Everything
    from agent.mind.mind import Mind


# 内联 base64 图片数据的长度上限：超过则转存为文件路径（防上下文膨胀）
_MAX_INLINE_IMAGE_DATA = 500


def save_base64_image(b64_data: str, mime_type: str = "image/jpeg") -> str:
    """将 base64 图片数据保存为文件，返回路径。"""
    import base64
    import time as _time

    from core.path import ConfigPaths

    ext = "jpg" if "jpeg" in mime_type else mime_type.split("/")[-1] if "/" in mime_type else "jpg"
    upload_dir = os.path.join(str(ConfigPaths.UPLOAD_DIR), "image")
    os.makedirs(upload_dir, exist_ok=True)
    fname = f"vision_{int(_time.time() * 1000)}_{uuid.uuid4().hex[:6]}.{ext}"
    fpath = os.path.join(upload_dir, fname)
    with open(fpath, "wb") as f:
        f.write(base64.b64decode(b64_data))
    return fpath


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
    config = getattr(mind.models.llm, "config", None)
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
        if config is not None and getattr(config, "supports_vision", False):
            blocks = await build_image_blocks(images, config, [*existing_messages, *result])
            parts = list(content) if isinstance(content, list) else []
            if isinstance(content, str) and content:
                parts.append({"type": "text", "text": content})
            result[i] = {**message, "content": parts + blocks}
        elif isinstance(content, str):
            for img in images:
                if not img.is_url and len(img.data) > _MAX_INLINE_IMAGE_DATA:
                    original = media_path_reference(img.data)
                    if original in content:
                        path = await asyncio.to_thread(save_base64_image, img.data, img.mime_type)
                        content = content.replace(original, media_path_reference(path))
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
    images = [ImageContent(data=p, is_url=p.startswith(("http://", "https://")))
              for p in references if isinstance(p, str) and p][:_MAX_TOOL_RESULT_IMAGES]
    parsed["images"] = ["[内联图片]" if image.data.startswith("data:") else image.data for image in images]
    if isinstance(parsed.get("image_path"), str) and parsed["image_path"].startswith("data:"):
        parsed["image_path"] = "[内联图片]"
    return json.dumps(parsed, ensure_ascii=False), images


async def _append_multimodal_result(
        mind: Mind,
        tool_chain: List[Dict],
        images: list[ImageContent],
        *,
        existing_messages: Sequence[Mapping] = (),
) -> None:
    """将工具原图或加载失败提示追加到批次尾部，已有原图只追加复用提示。"""
    if not images:
        return
    config = getattr(mind.models.llm, "config", None)
    if config is None or not getattr(config, "supports_vision", False):
        return

    blocks = await build_image_blocks(images, config, [*existing_messages, *tool_chain])
    if blocks:
        tool_chain.append({
            "role": "user", "content": [{"type": "text", "text": "上方工具返回的图片，请结合调用要求查看。"}, *blocks],
            "_layer": "tool_chain", "_source": {"origin": "tool_media"},
        })
    count = sum(block["type"] == "image_url" for block in blocks)
    log(f"多模态工具结果: 注入 {count} 张候选图片", "DEBUG", tag="思维")
