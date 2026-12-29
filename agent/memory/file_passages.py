"""已核验文件摘录的行区间处理，输入保持原排名。

模型看到相邻摘录的共同原文一次，行号与实际片段一致。
Token 影响：只移除重复的整行，不扩大原有单条上限或调用模型。
缓存影响：只在本轮材料上合并，不更新文件索引或稳定前缀。
"""

from __future__ import annotations

from .memory_types import MemorySearchResult


def _lines(hit: MemorySearchResult) -> list[str]:
    """排除行内切片、跨文件回读及按披露范围重写过的便签。"""
    if (hit.source != "file" or not hit.file_signature or hit.start_line < 1 or hit.note_conclusion
            or hit.note_references or hit.provenance.get("file_evidence")
            or hit.start_line == hit.end_line and hit.provenance.get("truncated")):
        return []
    lines = hit.snippet.split("\n")
    return lines if len(lines) == hit.end_line - hit.start_line + 1 else []


def _window(hit: MemorySearchResult, lines: list[str], start: int) -> MemorySearchResult:
    text = "\n".join(lines)
    span = hit.snippet_span
    if span and start != hit.start_line:
        original = hit.snippet.split("\n")
        shift = (sum(len(s) + 1 for s in lines[:hit.start_line - start]) if start < hit.start_line
                 else -sum(len(s) + 1 for s in original[:start - hit.start_line]))
        span = span[0] + shift, span[1] + shift
    return hit.model_copy(update={
        "snippet": text, "start_line": start, "end_line": start + len(lines) - 1,
        "snippet_span": span if span and 0 <= span[0] < span[1] <= len(text) else None,
    })


def compact_file_passages(hits: list[MemorySearchResult]) -> list[MemorySearchResult]:
    """只处理同一快照中逐行相等的交集。合并超长时保留首条，仅从次条边缘移除已呈现行。"""
    selected: list[MemorySearchResult] = []
    positions: dict[str, list[int]] = {}
    for hit in hits:
        lines = _lines(hit)
        if not lines:
            selected.append(hit)
            continue
        previous = positions.setdefault(hit.path, [])
        for index in previous:
            head = selected[index]
            start = max(head.start_line, hit.start_line)
            end = min(head.end_line, hit.end_line)
            if (start > end or head.file_signature != hit.file_signature or head.tags != hit.tags
                    or head.sensitivity != hit.sensitivity
                    or head.provenance.get("note_section_line") != hit.provenance.get("note_section_line")):
                continue
            earlier = head.snippet.split("\n")
            shared = lines[start - hit.start_line:end - hit.start_line + 1]
            if shared != earlier[start - head.start_line:end - head.start_line + 1]:
                continue
            before = lines[:start - hit.start_line]
            after = lines[end - hit.start_line + 1:]
            joined = [*before, *earlier, *after]
            if sum(map(len, joined)) + len(joined) - 1 <= 500:
                selected[index] = _window(head, joined, head.start_line - len(before))
                break
            if before and after:
                continue
            lines = before or after
            if not lines:
                break
            hit = _window(hit, lines, hit.start_line if before else end + 1)
        else:
            previous.append(len(selected))
            selected.append(hit)
    return selected
