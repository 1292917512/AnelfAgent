"""沿用统一分段规则，有段数限制的平台在发送前一次性检查。"""

from __future__ import annotations

from agent.channel.utils.formatter import chunk_text


def split_text(text: str, max_length: int, *, max_chunks: int | None = None) -> list[str]:
    """禁止通过截断正文伪造整条成功。"""
    if not text.strip():
        raise ValueError("发送内容为空")
    chunks = chunk_text(text, max_length)
    if max_chunks is not None and len(chunks) > max_chunks:
        raise ValueError(f"本次需要 {len(chunks)} 段，超过 {max_chunks} 段上限，尚未发送。请精简或分次提交。")
    return chunks
