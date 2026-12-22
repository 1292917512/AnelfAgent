"""在现有分词索引上识别编号和月日，不把孤立数字当成完整编号。

模型可见：自动召回按当前问题区分同类编号，保留跨会话旁证与主动检索。
Token 影响：减少相似编号造成的干扰，不增加召回限额或模型调用。
缓存影响：只影响动态检索材料，不改稳定前缀。
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Iterator
from enum import Enum, auto
from typing import NamedTuple

_DIGIT = re.compile("[0-9]")
_SERIAL = re.compile(r"[0-9]{5}")
_PADDED = re.compile(r"[a-z]+0[0-9]")
_SERIES = re.compile(r"[a-z]+[-_#]")
FULL_DATE = r"(\d{4})(?:-(\d{2})-(\d{2})|年(\d{1,2})月(\d{1,2})日)"
_LITERAL = re.compile(
    r"(?<![a-z0-9_#-])(?:"
    rf"(?P<day>{FULL_DATE}|[0-9]{{1,2}}月[0-9]{{1,2}}[日号])"
    r"|(?P<ordinal>(?<!月)[0-9]{1,4}号)"
    r"|(?P<number>(?<![.,:/+])[0-9]{5,18})(?![.,][0-9]|\s*[年月日号元万亿人%％])"
    r"|[a-z]{1,16}(?P<sep>[-_#])?[0-9]{1,18}[a-z]?)"
    r"(?![a-z0-9_#-]|\.[0-9])", re.ASCII | re.IGNORECASE,
)
_LABEL = re.compile(r"([一-鿿]{2}|[a-zA-Z]{3,})\s*$")
_SPLIT = re.compile(r"[-_#]|(?=[年月日号])|(?<=[年月])")


def literal_tokens(text: str, *, wanted: frozenset[str] | None = None) -> Iterator[re.Match[str]]:
    """按原文位置匹配完整编号或日期，避免小编号命中长编号前缀。"""
    if wanted is not None:
        if not wanted:
            return
        # 长原文先定位已知字面值，只在命中位置核验完整编号的边界。
        pattern = "|".join(re.escape(word) for word in sorted(wanted, key=len, reverse=True))
        for hit in re.finditer(pattern, text, re.ASCII | re.IGNORECASE):
            match = _LITERAL.match(text, hit.start())
            if match and match.end() == hit.end():
                yield match
    elif _DIGIT.search(text):
        yield from _LITERAL.finditer(text)


def literal_phrases(text: str) -> Iterator[str]:
    """只补充分词后会拆开的短语，如 R-1 对应相邻的 R 和 1。"""
    for match in literal_tokens(text):
        if match["sep"] or match["day"] or match["ordinal"]:
            yield _SPLIT.sub(" ", match[0])


class _Subject(NamedTuple):
    separator: str
    label: str

    def distinguishes(self, codes: set[str], wanted: set[str]) -> bool:
        """短型号可能是相邻版本。缺少本号时，要求长流水号或可区分的前导零。"""
        if len(codes) < 2:
            return False
        if self.separator or not codes.isdisjoint(wanted) or any(_SERIAL.search(code) for code in codes):
            return True
        padded = sum(bool(_PADDED.match(code)) for code in codes)
        return 0 < padded < len(codes)


def _subject(text: str, match: re.Match[str]) -> _Subject | None:
    """同一格式还须有共同的紧邻称谓，如「工单 Z-1」或「1号机房」。"""
    if match["ordinal"]:
        label = text[match.end():match.end() + 2]
        return _Subject("号", label) if re.fullmatch("[一-鿿]{2}", label) else None
    prefix = _LABEL.search(text[max(0, match.start() - 24):match.start()])
    if not prefix:
        return None
    separator = "number" if match["number"] else match["sep"] or ""
    return _Subject(separator, prefix[1].lower())


class LiteralMatch(Enum):
    EXACT = auto()
    ALTERNATIVE = auto()
    COMPETING_CODE = auto()
    NUMBER_OVERLAP = auto()


def _extract(text: str) -> tuple[dict[str, _Subject | None], set[tuple[int, ...]]]:
    codes: dict[str, _Subject | None] = {}
    days: set[tuple[int, ...]] = set()
    for match in _LITERAL.finditer(text):
        if match["day"]:
            days.add(tuple(map(int, re.findall("[0-9]+", match[0]))))
        else:
            code = match[0].lower()
            if not codes.get(code):
                codes[code] = _subject(text, match)
    return codes, days


def _digits(code: str) -> str:
    return "".join(filter(str.isdigit, code))


def _share_day(wanted: set[tuple[int, ...]], found: set[tuple[int, ...]]) -> bool:
    """未给年份时可按月日匹配；两边都有年份时必须同年。"""
    return not wanted.isdisjoint(found) or any(
        day[-2:] in wanted for day in found
    ) or any(day[-2:] in found for day in wanted)


def literal_matches(query: str, focus: str, contents: Iterable[str]) -> dict[str, LiteralMatch]:
    """只比较焦点与本路查询共有的编号。单一候选和同一编号的多份副本仍可作旁证。"""
    if not _DIGIT.search(focus):
        return {}
    wanted, dates = _extract(focus)
    if focus != query:
        active, days = _extract(query)
        wanted = {code: subject for code, subject in wanted.items() if code in active}
        dates &= days
    if not wanted and not dates:
        return {}

    subjects = set(wanted.values())
    target = next(iter(wanted)) if len(wanted) == 1 else ""
    number = _digits(target)
    series = _SERIES.match(target)
    alternatives: set[str] = set()
    overlaps: set[str] = set()
    matches: dict[str, LiteralMatch] = {}
    groups: dict[_Subject, list[tuple[str, str]]] = defaultdict(list)
    for body in dict.fromkeys(contents):
        if not _DIGIT.search(body):
            continue
        codes, days = _extract(body)
        if dates and days and not _share_day(dates, days):
            matches[body] = LiteralMatch.ALTERNATIVE
        elif not wanted.keys().isdisjoint(codes) or (not wanted and dates and days):
            matches[body] = LiteralMatch.EXACT
        elif series and any(code.startswith(series[0]) for code in codes):
            alternatives.add(body)
        for code, subject in codes.items():
            if subject and subject in subjects:
                groups[subject].append((code, body))
            elif subject and number and _digits(code) == number:
                overlaps.add(body)

    # 无共同称谓的同系列编号也可能是版本。仅在本号确实命中时降权，不排除旁证。
    if alternatives and LiteralMatch.EXACT in matches.values():
        for body in alternatives:
            matches[body] = LiteralMatch.ALTERNATIVE
    targets = set(wanted)
    for subject, group in groups.items():
        if not subject.distinguishes({code for code, _ in group}, targets):
            continue
        for code, body in group:
            if code not in wanted and matches.get(body) is not LiteralMatch.EXACT:
                matches[body] = LiteralMatch.COMPETING_CODE
    # 目标系列已经有明确对照但缺少本号，不同系列的数字相同仍需上下文支持。
    if overlaps and LiteralMatch.COMPETING_CODE in matches.values() and LiteralMatch.EXACT not in matches.values():
        for body in overlaps:
            matches.setdefault(body, LiteralMatch.NUMBER_OVERLAP)
    return matches
