"""实时环境快照的文本与媒体消息构建。

模型可见：各提供者的最新快照与媒体，已在本次消息中的画面只提示复用，具名画面标注顺序。
Token：文本预算随本轮有效输入容量和余量变化，上限 32K，最多三张新增环境图。
缓存：仍位于工具链之后、执行状态之前，不修改历史前缀。
"""


from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from math import isqrt
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from agent.context.media import build_image_blocks
from agent.llm.image_recovery import image_block_source, image_input_sources
from agent.llm.image_utils import image_attachment_source, image_reference_text
from agent.llm.types import ImageContent
from agent.messages.media import media_reference
from core.context_provider import DEFAULT_COLLECT_BUDGET, ContextProviderRegistry, ProviderBatch, VolatileClip
from core.log import log

if TYPE_CHECKING:
    from agent.llm.config import LLMClientConfig


def provider_token_budget(input_limit: int, remaining: int) -> int:
    """基于约 64K 输入可用 8K 的比例，长窗口按平方根增长，避免把空间当作填充目标。

    小窗口最多使用八分之一，临近压缩水位给通知、媒体和执行状态留下至少三分之一余量。
    """
    if input_limit <= 0:
        return DEFAULT_COLLECT_BUDGET
    target = min(input_limit // 8, isqrt(input_limit * 1000), 32_000)
    return min(target, max(0, remaining) * 2 // 3)


@dataclass
class ProviderDelivery:
    """单轮待确认的快照。回调与图片对应关系留在本地，不进入消息、快照审计或历史。"""

    pending: list[tuple[VolatileClip, dict[int, str]]] = field(default_factory=list, repr=False)

    def confirm(self, messages: Sequence[Mapping[str, Any]]) -> None:
        """按成功请求核对图片，兼容图像恢复重试时的格式切换和部分剥离。"""
        if not self.pending:
            return
        pending, self.pending = self.pending, []
        try:
            sources = image_input_sources(messages) if any(urls for _, urls in pending) else set()
            included = {m["_source"].get("provider") for m in messages if isinstance(m.get("_source"), dict)}
        except Exception as exc:
            log(f"上下文回执核对失败: {exc}", "DEBUG", tag="思维")
            return
        for clip, urls in pending:
            matched = frozenset(index for index, url in urls.items() if url in sources)
            if clip.on_presented and (matched or clip.source in included):
                try:
                    clip.on_presented(matched)
                except Exception as exc:
                    log(f"上下文回执失败 ({clip.source}): {exc}", "DEBUG", tag="思维")


async def collect_provider_messages(
    config: LLMClientConfig | None, scope: str, focus: str = "",
    existing_messages: Sequence[Mapping[str, Any]] = (),
    batch: ProviderBatch | None = None,
    delivery: ProviderDelivery | None = None,
) -> List[Dict]:
    """收集上下文提供者的当前最新快照，封装为注入消息列表。

    注入位置在工具链之后、exec_context 之前（每轮组装点调用）：
    时间/天气等实时内容逐轮新鲜，其字节变化又不打断工具链前缀缓存。
    收集失败 fail-open 为空列表（绝不影响主回复流程）。

    多模态契约（按 ContextMedia.kind 分派，物理约束见该类 docstring）：
    - clip 文本走 system 消息（与历史一致）；
    - image：视觉模型下集中组一条 user 角色多模态消息（image block 仅在
      user 角色可靠生效）；非视觉模型降级为 [media_type:image] 标签；
    - audio / video：一律降级为 [media_type:xxx][media_path:...] 标签
      并入所属 clip 的 system 文本（对话协议层不接受这两类 block；
      stable 层媒体规则已教会 AI 用对应工具处理标签）——不静默丢媒体。
    """
    if delivery is not None:
        delivery.pending.clear()
    try:
        from agent.memory.access import MEMORY_GROUPS, effective_mode

        clips, _metrics = await ContextProviderRegistry.collect(
            scope, fresh=True, focus=focus, batch=batch,
            budget=batch.token_budget if batch else DEFAULT_COLLECT_BUDGET,
            exclude_groups=MEMORY_GROUPS if effective_mode(scope) == "off" else frozenset(),
        )
        vision = bool(config is not None and getattr(config, "supports_vision", False))

        messages: List[Dict] = []
        images: List["ImageContent"] = []
        labels: dict[str, str] = {}
        presented: dict[str, str] = {}
        for clip in clips:
            ref_lines: List[str] = []
            for m in clip.media:
                source = m.data
                if m.kind == "image":
                    image = ImageContent.from_source(source, m.mime_type or "image/jpeg")
                    if vision and config is not None and (config.supports_base64_vision or image.is_url):
                        images.append(image)
                        if m.label:
                            labels.setdefault(source, m.label)
                        continue
                    source = await image_attachment_source(image)
                ref = media_reference(m.kind, source)
                if ref not in clip.text and ref not in ref_lines:
                    ref_lines.append(ref)
            text = clip.text
            if ref_lines:
                refs = " ".join(ref_lines)
                text = f"{text}\n{refs}" if text else f"[环境媒体] {refs}"
            if text:
                messages.append({
                    "role": "system",
                    "content": text,
                    "_layer": "provider",
                    "_source": {"origin": "context_provider", "provider": clip.source},
                })
        if images and config is not None:
            media_msg = await build_provider_media_message(
                images, config, existing_messages, presented=presented, labels=labels,
            )
            if media_msg is not None:
                messages.append(media_msg)
            else:
                # 全部加载/下载失败：降级为标签引用，不静默丢图
                refs = " ".join(media_reference("image", image_reference_text(i)) for i in images[:_MAX_PROVIDER_IMAGES])
                messages.append({
                    "role": "system",
                    "content": f"[环境媒体] {refs}（画面加载失败，未能直注）",
                    "_layer": "provider",
                    "_source": {"origin": "context_provider"},
                })
        if delivery is not None:
            for clip in clips:
                if clip.on_presented:
                    urls = {i: presented[m.data] for i, m in enumerate(clip.media)
                            if m.kind == "image" and m.data in presented}
                    delivery.pending.append((clip, urls))
        return messages
    except Exception as exc:
        log(f"上下文提供者收集失败: {exc}", "DEBUG", tag="思维")
        return []


_MAX_PROVIDER_IMAGES = 3

def _sample_head_middle_tail(images: List["ImageContent"], limit: int) -> List["ImageContent"]:
    """等距抽样保头/中/尾（保持时间序=相关性序，不重复）。

    limit=3 时取首/中/尾三张——一段视觉材料信息量最高的是两端与中点。
    """
    if len(images) <= limit or limit <= 1:
        return images[:max(0, limit)]
    n = len(images)
    indexes = sorted({round(i * (n - 1) / (limit - 1)) for i in range(limit)})
    return [images[i] for i in indexes]


async def build_provider_media_message(
        images: List["ImageContent"],
        config: "LLMClientConfig",
        existing_messages: Sequence[Mapping[str, Any]] = (),
        *,
        presented: dict[str, str] | None = None,
        labels: Mapping[str, str] | None = None,
) -> Optional[Dict]:
    """把 provider 快照附带的画面组一条 user 角色多模态注入消息（视觉模型）。

    视觉模型的 image block 只在 user 角色可靠生效（system 不行），故 provider
    的画面不走 system 注入块，而在此集中成一条紧随其后的 user 消息；
    图在文前（时间序=相关性序），位置在工具链之后、exec_context 之前，
    不触碰 stable/历史前缀缓存。无有效画面时返回 None（调用方不追加）。
    """
    unique = list({image.data: image for image in images}.values())
    sampled = _sample_head_middle_tail(unique, _MAX_PROVIDER_IMAGES)
    if presented is None:
        presented = {}
    blocks = await build_image_blocks(sampled, config, existing_messages, presented=presented)
    available = _MAX_PROVIDER_IMAGES - sum(block["type"] == "image_url" for block in blocks)
    if available and len(unique) > len(sampled):
        # 去重或加载失败后只补一次空位。避免为落选的网络图再串行等待一轮下载。
        tried = {image.data for image in sampled}
        spares = [image for image in unique if image.data not in tried
                  and not (image.is_url and config.supports_base64_vision)]
        if spares:
            blocks.extend(await build_image_blocks(
                _sample_head_middle_tail(spares, available), config,
                [*existing_messages, {"content": blocks}], presented=presented,
            ))
    # 补位后恢复候选顺序，图名只列实际附带的画面，不给被省略的图分配序号。
    order: dict[str, int] = {}
    names: dict[str, str] = {}
    for index, image in enumerate(unique):
        url = presented.get(image.data)
        if url:
            order.setdefault(url, index)
            if labels and image.data in labels:
                names.setdefault(url, labels[image.data])
    blocks.sort(key=lambda block: order.get(image_block_source(block) or "", len(unique)))
    urls = [url for block in blocks if (url := image_block_source(block))]
    image_count = len(urls)
    if not image_count:
        # 已有原图时只附复用或失败说明，避免把重复图片误报为加载失败。
        if existing_messages and blocks:
            return {
                "role": "system", "content": " ".join(block["text"] for block in blocks),
                "_layer": "provider", "_source": {"origin": "context_provider"},
            }
        return None
    notes: List[str] = []
    if len(unique) > len(sampled):
        notes.append(f"共 {len(unique)} 张，抽样展示 {image_count} 张")
    if names:
        notes.extend(f"图{i} {names[url]}" for i, url in enumerate(urls, 1) if url in names)
    note_text = f"（{'；'.join(notes)}）" if notes else ""
    blocks.append({
        "type": "text",
        "text": f"[系统提示] 以上 {image_count} 张图片是环境信息附带的实时画面"
                f"{note_text}，请结合上文环境信息理解。",
    })
    return {
        "role": "user",
        "content": blocks,
        "_layer": "provider",
        "_source": {"origin": "context_provider"},
    }
