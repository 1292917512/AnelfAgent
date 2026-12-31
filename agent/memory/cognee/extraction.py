"""图谱抽取的输入预算与局部截断恢复。原文、文档 ID 和原子发布边界均由 SDK 保持。

模型看到什么：同一模型按原文分块抽取，明确截断时仅将该块按自然边界拆为两段。
token 影响：为节点和关系 JSON 留出展开空间。正常短文不增加调用，拆分不递归。
缓存影响：沿用同一系统提示词和 Schema。仅本次抽取的正文变化，不触碰主对话。
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from .errors import OutputLimitError
from .graph_validation import join_graphs

if TYPE_CHECKING:
    from .graph_validation import KnowledgeGraph


def chunk_budget(chat: dict[str, Any], ceiling: int) -> int:
    """沿用 SDK 半窗口上限，为显式思考和结构化输出预留空间，向量输入限制仍由 SDK 取小值。"""
    limit = min(ceiling, chat["llm_max_completion_tokens"])
    args = chat.get("llm_args") or {}
    thinking = args.get("thinking", (args.get("extra_body") or {}).get("thinking"))
    reserved = thinking.get("budget_tokens", 0) if isinstance(thinking, dict) else 0
    # 节点和边重复标识符及描述，按四倍展开估算。极低预算仍遵守 SDK 半窗口，避免病态碎片。
    return max(1, min(limit // 2, max(256, (limit - reserved) // 4)))


def _split(text: str) -> tuple[str, str] | None:
    """优先在中部段落边界拆分，不裁字、不复制重叠段，不把短片段或连续标识符盲拆。"""
    margin = max(256, len(text) // 3)
    if len(text) < margin * 2:
        return None
    for pattern in (r"\n+", r"[。！？；]|(?<=[.!?;])\s+", r"\s+"):
        boundaries = (m.end() for m in re.finditer(pattern, text) if margin <= m.end() <= len(text) - margin)
        cut = min(boundaries, key=lambda pos: abs(pos * 2 - len(text)), default=0)
        if cut and text[:cut].strip() and text[cut:].strip():
            return text[:cut], text[cut:]
    return None


async def extract_graph(text: str, generate: Callable[[str], Awaitable[KnowledgeGraph]]) -> KnowledgeGraph:
    """只恢复明确的长度截断。任一子段失败都阻止本组发布，不保留半张图。"""
    try:
        return await generate(text)
    except OutputLimitError:
        parts = _split(text)
        if parts is None:
            raise
    first = await generate(parts[0])
    second = await generate(parts[1])
    return join_graphs(first, second)
