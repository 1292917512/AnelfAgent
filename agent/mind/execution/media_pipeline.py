"""按原始消息行装配图片与媒体工具。

模型可见：首轮与插话共用发送者自己的附件引用，视觉模型同时收到对应原图。
Token 影响：省去重复的媒体系统消息，不为附件单独发起模型请求。
缓存影响：仅处理当前新增输入，已发送的前缀不变。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING

from agent.messages.media import segment_source
from agent.mind.execution.vision import apply_vision
from core.config import get_config_bool
from core.latebind import LateBinding
from core.log import log

if TYPE_CHECKING:
    from agent.channel.schemas import MessageSegment
    from agent.llm.types import ImageContent
    from agent.messages import Everything
    from agent.mind.mind import Mind


image_index_submit_port: LateBinding[Callable[[str, str], None]] = LateBinding(
    "mind.image_index_submit",
)


def submit_segment_images(segments: Sequence[MessageSegment], scope: str) -> None:
    """图片段沿用会话归属投递给索引和人脸 worker，单个服务失败不影响回复。"""
    for segment in segments:
        if segment.type != "image" or not (source := segment_source(segment)):
            continue
        try:
            if image_index_submit_port.bound and get_config_bool("image_index_enabled", True):
                image_index_submit_port.get()(source, "inbound")
        except Exception as exc:
            log(f"图片索引投递失败: {exc}", "DEBUG")
        try:
            from agent.vision.face.worker import submit_face_image

            submit_face_image(source, "inbound", scope)
        except Exception as exc:
            log(f"人脸识别投递失败: {exc}", "DEBUG")


async def prepare_inbound_media(
    mind: Mind, messages: list[dict], *, scope: str, adapter_key: str, row_ids: frozenset[int],
    active_tools: list[dict] | None = None, existing_messages: Sequence[dict] = (),
    direct: tuple[Everything, list[ImageContent]] | None = None,
) -> tuple[list[dict], list[dict]]:
    """按本次快照刷新工具，普通文本插话复用在用的工具集。"""
    with mind.pfc.collect_attachments(scope, row_ids=row_ids) as (images, segments):
        if images or segments or direct:
            mind.tool_assembly.activate_media_tools(direct[1] if direct else images, segments)
            active_tools = None
        if active_tools is None:
            active_tools = await mind.tool_assembly.get_active_tool_schemas(adapter_key, scope=scope)
        if images or direct:
            messages = await apply_vision(
                mind, messages, images, existing_messages=existing_messages, direct=direct,
            )
        if segments:
            submit_segment_images(segments, scope)
        return active_tools, messages
