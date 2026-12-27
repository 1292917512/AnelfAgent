"""edit_file 的纯函数算法库。

包含：四级递降容错匹配（精确 → 弯引号归一 → 行尾空白 → Unicode 标点/空白归一）、
引号风格保持、逐行尾空格清理、删行特例、unified diff。
"""

from __future__ import annotations

import difflib
import re
from collections.abc import Callable, Iterator
from itertools import islice
from typing import List, Tuple

LEFT_SINGLE_CURLY_QUOTE = "‘"
RIGHT_SINGLE_CURLY_QUOTE = "’"
LEFT_DOUBLE_CURLY_QUOTE = "“"
RIGHT_DOUBLE_CURLY_QUOTE = "”"

# Unicode 归一化映射（模仿 git apply 的模糊行为）。
# 模型按看到的显示字符写 old_string，但原文可能是 NBSP/全角空格/连字符等宽字符变体。
_UNICODE_NORMALIZE_TABLE = str.maketrans({
    # 各类破折号/减号 → ASCII 连字符
    "‐": "-", "‑": "-", "‒": "-", "–": "-", "—": "-", "―": "-", "−": "-",
    # 单弯引号/低引号 → ASCII 撇号
    "‘": "'", "’": "'", "‚": "'", "‛": "'",
    # 双弯引号/低引号 → ASCII 引号
    "“": '"', "”": '"', "„": '"', "‟": '"',
    # NBSP 与各类 Unicode 空格 → ASCII 空格
    " ": " ", " ": " ", " ": " ", " ": " ", " ": " ",
    " ": " ", " ": " ", " ": " ", " ": " ", " ": " ",
    " ": " ", " ": " ", "　": " ",
})


def normalize_quotes(s: str) -> str:
    """弯引号归一为直引号（用于匹配，不用于写盘）。"""
    return (s
            .replace(LEFT_SINGLE_CURLY_QUOTE, "'")
            .replace(RIGHT_SINGLE_CURLY_QUOTE, "'")
            .replace(LEFT_DOUBLE_CURLY_QUOTE, '"')
            .replace(RIGHT_DOUBLE_CURLY_QUOTE, '"'))


def strip_trailing_whitespace(s: str) -> str:
    """逐行去除尾部空白，保留行尾符（CRLF/LF/CR）。"""
    parts = re.split(r"(\r\n|\n|\r)", s)
    out: List[str] = []
    for i, part in enumerate(parts):
        if i % 2 == 0:
            out.append(re.sub(r"\s+$", "", part))
        else:
            out.append(part)
    return "".join(out)


def _positions(content: str, needle: str) -> Iterator[tuple[int, int]]:
    """按 str.replace 的顺序定位互不重叠的匹配。"""
    cursor = 0
    while needle and (start := content.find(needle, cursor)) >= 0:
        cursor = start + len(needle)
        yield start, cursor


def _line_spans(content: str, needle: str, view: Callable[[str], str]) -> Iterator[tuple[int, int]]:
    """按完整行匹配，规范化只用于比较，返回原文区间。"""
    target = [view(line) for line in needle.split("\n")]
    lines = content.split("\n")
    last = len(target) - 1
    index = offset = 0
    while index + len(target) <= len(lines):
        if (view(lines[index]) == target[0] and (not last or view(lines[index + last]) == target[last])
                and all(view(lines[index + i]) == target[i] for i in range(1, last))):
            stop = offset + sum(len(line) + 1 for line in lines[index:index + len(target)]) - 1
            if stop > offset:
                yield offset, stop
            index += len(target)
            offset = stop + 1
        else:
            offset += len(lines[index]) + 1
            index += 1


def _matches(content: str, needle: str) -> Iterator[tuple[int, int]]:
    """仅使用首个有命中的层级，在该层级内保留所有不同写法的实际位置。"""
    if not needle:
        return
    if not needle.strip():
        yield from _positions(content, needle)
        return
    for matches in (
        _positions(content, needle),
        _quote_spans(content, needle),
        _line_spans(content, needle, str.rstrip),
        _line_spans(content, needle, lambda s: s.translate(_UNICODE_NORMALIZE_TABLE)),
    ):
        first = next(matches, None)
        if first is not None:
            yield first
            yield from matches
            return


def _quote_spans(content: str, needle: str) -> Iterator[tuple[int, int]]:
    yield from _positions(normalize_quotes(content), normalize_quotes(needle))


def find_actual_string(file_content: str, search_string: str) -> str | None:
    """按精确、引号、行尾空白、Unicode 归一的优先级返回首个非空原文片段。"""
    first = next(_matches(file_content, search_string), None)
    return file_content[first[0]:first[1]] if first is not None else None


def _is_opening_context(chars: List[str], index: int) -> bool:
    """开引号语境：行首/字符串首，或前字符为空白、开括号、破折号。"""
    if index == 0:
        return True
    prev = chars[index - 1]
    return prev in (" ", "\t", "\n", "\r", "(", "[", "{", "—", "–")


def _apply_curly_double_quotes(s: str) -> str:
    chars = list(s)
    out: List[str] = []
    for i, ch in enumerate(chars):
        if ch == '"':
            out.append(LEFT_DOUBLE_CURLY_QUOTE if _is_opening_context(chars, i)
                       else RIGHT_DOUBLE_CURLY_QUOTE)
        else:
            out.append(ch)
    return "".join(out)


def _apply_curly_single_quotes(s: str) -> str:
    chars = list(s)
    out: List[str] = []
    for i, ch in enumerate(chars):
        if ch == "'":
            prev = chars[i - 1] if i > 0 else ""
            nxt = chars[i + 1] if i < len(chars) - 1 else ""
            if prev.isalpha() and nxt.isalpha():
                # 撇号（don't/it's）→ 右单弯引号
                out.append(RIGHT_SINGLE_CURLY_QUOTE)
            else:
                out.append(LEFT_SINGLE_CURLY_QUOTE if _is_opening_context(chars, i)
                           else RIGHT_SINGLE_CURLY_QUOTE)
        else:
            out.append(ch)
    return "".join(out)


def preserve_quote_style(old_string: str, actual_old_string: str, new_string: str) -> str:
    """弯引号匹配成功时，把 new_string 的直引号还原为文件的弯引号风格。"""
    if old_string == actual_old_string:
        return new_string
    has_double = (LEFT_DOUBLE_CURLY_QUOTE in actual_old_string
                  or RIGHT_DOUBLE_CURLY_QUOTE in actual_old_string)
    has_single = (LEFT_SINGLE_CURLY_QUOTE in actual_old_string
                  or RIGHT_SINGLE_CURLY_QUOTE in actual_old_string)
    result = new_string
    if has_double:
        result = _apply_curly_double_quotes(result)
    if has_single:
        result = _apply_curly_single_quotes(result)
    return result


def _source_offset(raw: str, cursor: int, width: int) -> int:
    """将一段规范化长度映射回原文。每个 CRLF 只扫一次，独立的 CR 不折叠。"""
    end = cursor + width
    while (cr := raw.find("\r\n", cursor, end + 1)) >= 0:
        cursor = cr + 2
        end += 1
    return end


def _splice(
    content: str, raw: str, old: str, new_string: str, matches: Iterator[tuple[int, int]], *, replace_all: bool,
) -> tuple[str, int]:
    """只改写匹配区间，删除整行才连带删除换行。"""
    parts: list[str] = []
    position = cursor = matched = 0
    for start, end in matches:
        matched += 1
        if matched > 1 and not replace_all:
            return raw, matched + sum(1 for _ in matches)
        actual = content[start:end]
        if (not new_string and not actual.endswith("\n") and not actual.startswith("\n")
                and (start == 0 or content[start - 1] == "\n") and content.startswith("\n", end)):
            end += 1
        raw_start = start if raw is content else _source_offset(raw, cursor, start - position)
        parts.append(raw[cursor:raw_start])
        parts.append(preserve_quote_style(old, actual, new_string))
        cursor = end if raw is content else _source_offset(raw, raw_start, end - start)
        position = end
    if not matched:
        return raw, matched
    parts.append(raw[cursor:])
    return "".join(parts), matched


def apply_edit_to_file(original: str, old_string: str, new_string: str,
                       replace_all: bool = False) -> str:
    """对原文执行单次或全部精确替换。"""
    if not old_string:
        return original
    if new_string or "\n" not in original:
        return original.replace(old_string, new_string, -1 if replace_all else 1)
    spans = _positions(original, old_string)
    if not replace_all:
        spans = islice(spans, 1)
    return _splice(original, original, old_string, "", spans, replace_all=True)[0]


def replace_matches(
    content: str, old_string: str, new_string: str, *, raw: str, replace_all: bool,
) -> tuple[str, int]:
    """在规范化正文中定位，返回修改后的原文和匹配数。未允许多处替换时只报告数量。"""
    old = old_string
    count = count_occurrences(content, old)
    if not count and "\r\n" in old:
        # 已展示文本中可能真有独立 CR 紧接换行；精确命中优先于调用方传入的 CRLF。
        old = old.replace("\r\n", "\n")
        count = count_occurrences(content, old)
    if count > 1 and not replace_all:
        return raw, count
    if count and (raw is content or (new_string and "\n" not in old and "\r" not in old)):
        return apply_edit_to_file(raw, old, new_string, replace_all), count
    return _splice(content, raw, old, new_string, _matches(content, old), replace_all=replace_all)


def count_occurrences(content: str, needle: str) -> int:
    """统计 needle 在 content 中不重叠的出现次数。"""
    return content.count(needle) if needle else 0


def _common_chars(left: str, right: str, limit: int, *, reverse: bool = False) -> int:
    """分块跳过公共字符，只在首个不同的块内二分，不为长文件创建整段副本。"""
    size = 0
    while size < limit:
        probe = min(size + 32 * 1024, (size + limit + 1) // 2)
        if reverse:
            same = left.endswith(right[len(right) - probe:len(right) - size], 0, len(left) - size)
        else:
            same = left.startswith(right[size:probe], size)
        if same:
            size = probe
        else:
            limit = probe - 1
    return size


def first_change(left: str, right: str) -> int:
    """两份正文最先不同的字符位置。"""
    return _common_chars(left, right, min(len(left), len(right)))


def _diff_window(old: str, new: str) -> tuple[int, int, list[str], list[str]]:
    """只对不相同的完整行做一次对齐，展示上下文不参与匹配。"""
    limit = min(len(old), len(new))
    head = old.rfind("\n", 0, first_change(old, new)) + 1
    tail = _common_chars(old, new, limit - head, reverse=True)
    if tail and any(len(text) > tail and text[-tail - 1] != "\n" for text in (old, new)):
        newline = old.find("\n", len(old) - tail)
        tail = len(old) - newline - 1 if newline >= 0 else 0
    left = old[head:len(old) - tail].splitlines(keepends=True)
    right = new[head:len(new) - tail].splitlines(keepends=True)
    return head, tail, left, right


def _hunk_range(start: int, stop: int) -> str:
    """统一差异格式使用一基行号，空区间指向前一行。"""
    if start == stop:
        return f"{start},0"
    return str(start + 1) if stop == start + 1 else f"{start + 1},{stop - start}"


def _diff_rows(path: str, old: str, new: str, context: int) -> Iterator[str]:
    """按 difflib 分组输出，首尾补回对齐前略去的邻近行及原文件行号。"""
    if old == new:
        return
    head, tail, old_lines, new_lines = _diff_window(old, new)
    matcher = difflib.SequenceMatcher(None, old_lines, new_lines)
    prefix = old[:head].splitlines(keepends=True)
    offset = len(prefix)
    before = prefix[max(0, offset - context):]
    after = old[len(old) - tail:].splitlines(keepends=True)[:context]
    yield f"--- a/{path}\n"
    yield f"+++ b/{path}\n"
    for group in matcher.get_grouped_opcodes(context):
        _, old_start, _, new_start, _ = group[0]
        _, _, old_stop, _, new_stop = group[-1]
        first = before if old_start == new_start == 0 else []
        last = after if old_stop == len(old_lines) and new_stop == len(new_lines) else []
        left = _hunk_range(offset + old_start - len(first), offset + old_stop + len(last))
        right = _hunk_range(offset + new_start - len(first), offset + new_stop + len(last))
        yield f"@@ -{left} +{right} @@\n"
        for line in first:
            yield " " + line
        for tag, i, j, k, end in group:
            if tag != "insert":
                marker = " " if tag == "equal" else "-"
                for row in range(i, j):
                    yield marker + old_lines[row]
            if tag in {"insert", "replace"}:
                for row in range(k, end):
                    yield "+" + new_lines[row]
        for line in last:
            yield " " + line


def unified_diff(path: str, old_content: str, new_content: str,
                 context_lines: int = 3, max_chars: int = 4000) -> str:
    """生成有界 unified diff，供 UI 展示，不注入模型上下文。"""
    parts: list[str] = []
    used = 0
    for line in _diff_rows(path, old_content, new_content, context_lines):
        if not line.endswith("\n"):
            line += "\n\\ No newline at end of file\n"
        if used + len(line) > max_chars:
            parts.append(line[:max_chars - used] + "\n... (diff 过长已截断)")
            break
        parts.append(line)
        used += len(line)
    return "".join(parts)


def diff_stats(old_content: str, new_content: str) -> Tuple[int, int]:
    """统计与展示使用相同的差异区间。"""
    _, _, old_lines, new_lines = _diff_window(old_content, new_content)
    matcher = difflib.SequenceMatcher(None, old_lines, new_lines)
    additions = removals = 0
    for kind, i1, i2, j1, j2 in matcher.get_opcodes():
        if kind in {"insert", "replace"}:
            additions += j2 - j1
        if kind in {"delete", "replace"}:
            removals += i2 - i1
    return additions, removals
