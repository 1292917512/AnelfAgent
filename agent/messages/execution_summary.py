"""执行摘要的文本协议，供会话、工作回溯与展示层共用。

模型可见：会话历史只携带最近的操作和回溯入口。
Token 影响：完整摘要限制为约 16K 字符，历史最多保留五条。
缓存影响：只写会话尾部，不触碰稳定前缀。
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

EXECUTION_HEADER = "[已执行操作摘要]"
_HISTORY_TAIL = 5
_BODY_LIMIT = 16_000
_COUNT = re.compile(r"共执行\s*(\d+)\s*次")
_NUMBER = re.compile(r"^#\d+\s+")


def _count(header: str, fallback: int) -> int:
    match = _COUNT.search(header)
    return int(match[1]) if match else fallback


def _take_half(lines: Iterable[str]) -> list[str]:
    remaining = _BODY_LIMIT // 2
    taken = []
    for line in lines:
        remaining -= len(line) + 1
        if remaining < 0:
            break
        taken.append(line)
    return taken


def format_execution_summary(entries: list[tuple[str, str]]) -> str:
    """把配对的调用和回执各写成一条记录，头部计数始终按原始操作数。"""
    lines = []
    for number, (call, result) in enumerate(entries, 1):
        signature = " ".join(call.splitlines()).replace(") → ", ")→ ")
        preview = " ".join(result.splitlines())
        lines.append(f"  #{number} {signature} → {preview}")
    if sum(len(line) + 1 for line in lines) > _BODY_LIMIT:
        head = _take_half(lines)
        tail = _take_half(reversed(lines))
        omitted = len(lines) - len(head) - len(tail)
        lines = [*head, f"  …（中间 {omitted} 条已省略）…", *reversed(tail)]
    return f"{EXECUTION_HEADER} 本轮共执行 {len(entries)} 次工具\n" + "\n".join(lines)


def compact_summary_for_history(summary: str) -> str:
    """只裁剪入库历史；完整摘要可能本身已省略中间部分。"""
    lines = summary.splitlines()
    if len(lines) <= _HISTORY_TAIL + 1:
        return summary
    omitted = _count(lines[0], len(lines) - 1) - _HISTORY_TAIL
    return "\n".join([
        f"{lines[0]}（此处仅列最近 {_HISTORY_TAIL} 条，"
        f"此前 {omitted} 条已省略，完整清单可调用 get_execution_log 查看）：",
        *lines[-_HISTORY_TAIL:],
    ])


def parse_execution_summary(content: str) -> dict[str, Any] | None:
    """从调用右括号处分隔回执，允许参数和结果内包含箭头。"""
    text = (content or "").strip()
    if not text.startswith(EXECUTION_HEADER):
        return None
    header, *lines = text.splitlines()
    entries = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        call, result = stripped, ""
        if match := _NUMBER.match(stripped):
            body = stripped[match.end():]
            signature, separator, result = body.partition(") → ")
            if separator:
                call = signature + ")"
            else:
                call, _, result = body.partition("→")
        entries.append({"call": call.strip(), "result": result.strip()})
    return {"count": _count(header, len(entries)), "entries": entries}
