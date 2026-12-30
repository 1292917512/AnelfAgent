"""利用已有索引和候选原文区分编号、版本、月日和相近名称。

模型可见：自动召回按当前问题区分同类编号和近名条目，版本相邻的材料仍可比较。
Token 影响：减少混淆材料，不增加召回限额或模型调用。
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
_NAME_ROW = re.compile(r"([一-鿿]{2})([一-鿿]{4})")
FULL_DATE = r"(\d{4})(?:-(\d{2})-(\d{2})|年(\d{1,2})月(\d{1,2})日)"
_LITERAL = re.compile(
    r"(?<![a-z0-9_#-])(?:"
    rf"(?P<day>{FULL_DATE}|[0-9]{{1,2}}月[0-9]{{1,2}}[日号])"
    r"|(?P<ordinal>(?<!月)[0-9]{1,4}号)"
    r"|(?P<number>(?<![.,:/+])[0-9]{5,18})(?![.,][0-9]|\s*[年月日号元万亿人%％])"
    r"|(?P<version>v[0-9]{1,6}(?:\.[0-9]{1,6}){1,3})"
    r"|[a-z]{1,16}(?P<sep>[-_#])?[0-9]{1,18}[a-z]?)"
    r"(?![a-z0-9_#-]|\.[0-9])", re.ASCII | re.IGNORECASE,
)
_LABEL = re.compile(r"([一-鿿]{2}|[a-zA-Z]{3,})\s*$")
_SPLIT = re.compile(r"[-_#]|(?=[年月日号])|(?<=[年月])")


_SYMBOL = re.compile(r"(?<![a-zA-Z0-9_])[a-zA-Z_][a-zA-Z0-9_]{2,127}(?![a-zA-Z0-9_])")
_WORD_BREAK = re.compile(r"[a-z][A-Z]|[A-Z]{2}[a-z]|_[a-zA-Z]")


def symbol_names(text: str) -> tuple[str, ...]:
    """提取有明确单词边界的代码名称，保留原始拼写用于检索。"""
    return tuple(dict.fromkeys(
        name for name in _SYMBOL.findall(text) if _WORD_BREAK.search(name)
    ))


def _whole_symbols(text: str, names: frozenset[str]) -> Iterator[re.Match[str]]:
    for match in _SYMBOL.finditer(text):
        if match[0].casefold() in names:
            yield match


def symbol_matches(text: str, names: frozenset[str]) -> Iterator[re.Match[str]]:
    """只匹配完整名称，避免把前后缀相近的方法或配置项当成同一个对象。"""
    if not names:
        return
    folded = text.casefold()
    if any(name in folded for name in names):
        yield from _whole_symbols(text, names)


class SymbolQuery(NamedTuple):
    """显式名称直接按完整词核对，大小写丢失的词必须由原文中的代码拼写佐证。"""

    explicit: frozenset[str]
    candidates: frozenset[str]

    @classmethod
    def from_text(cls, query: str, focus: str = "") -> SymbolQuery:
        explicit, candidates = set(), set()
        for token in _SYMBOL.findall(focus or query):
            if _WORD_BREAK.search(token):
                explicit.add(token.casefold())
            elif len(token) >= 5 and token.isalpha():
                candidates.add(token.casefold())
        names = frozenset(explicit | candidates)
        if names and focus and query != focus:
            names = frozenset(hit[0].casefold() for hit in symbol_matches(query, names))
        return cls(names.intersection(explicit), names)

    def is_symbol(self, word: str) -> bool:
        return word.casefold() in self.explicit or _WORD_BREAK.search(word) is not None

    def confirmed(self, text: str, needed: frozenset[str] | None = None) -> frozenset[str]:
        """只认独立词。普通英文单词即使与问题重合，也不作为代码名称。"""
        return frozenset(
            hit[0].casefold() for hit in symbol_matches(text, self.candidates if needed is None else needed)
            if self.is_symbol(hit[0])
        )

    def compare(self, contents: Iterable[str]) -> tuple[dict[str, float], frozenset[str]]:
        """区分完整命中和仅嵌在更长名称中的片段。只有本批原文确认过的名称才可用作对照。"""
        if not self.candidates:
            return {}, frozenset()
        hits: dict[str, frozenset[str]] = {}
        fragments: dict[str, set[str]] = {}
        for body in dict.fromkeys(contents):
            folded = body.casefold()
            contained = {term for term in self.candidates if term in folded}
            if not contained:
                continue
            whole = {hit[0] for hit in _whole_symbols(body, self.candidates)}
            if found := frozenset(word.casefold() for word in whole if self.is_symbol(word)):
                hits[body] = found
            elif partial := contained.difference(word.casefold() for word in whole):
                fragments[body] = partial
        if not hits:
            return {}, frozenset()
        confirmed = set().union(*hits.values())
        count = len(self.explicit | confirmed)
        coverage = {body: len(found) / count for body, found in hits.items()}
        variants = frozenset(body for body, terms in fragments.items() if not terms.isdisjoint(confirmed))
        return coverage, variants


def symbol_coverage(query: str, focus: str, contents: Iterable[str]) -> dict[str, float]:
    """只按明确或有原文佐证的名称计算覆盖率。"""
    coverage, _ = SymbolQuery.from_text(query, focus).compare(contents)
    return coverage


def literal_tokens(text: str, *, wanted: frozenset[str] | None = None) -> Iterator[re.Match[str]]:
    """扫描编号和日期，定向查找时也允许已知代码标识，均核验左右边界。"""
    if wanted is not None:
        if not wanted:
            return
        # 长原文先定位已知字面值，只在命中位置核验完整编号的边界。
        pattern = "|".join(re.escape(word) for word in sorted(wanted, key=len, reverse=True))
        for hit in re.finditer(pattern, text, re.ASCII | re.IGNORECASE):
            match = _LITERAL.match(text, hit.start()) or _SYMBOL.match(text, hit.start())
            if match and match.end() == hit.end():
                yield match
    elif _DIGIT.search(text):
        yield from _LITERAL.finditer(text)


def exact_targets(text: str) -> frozenset[str]:
    """短独立检索词、编号及明确名称可核对全文原件，普通问句保留语义检索。"""
    text = text.strip()
    if _SYMBOL.fullmatch(text) and len(text) >= 5:
        return frozenset((text.casefold(),))
    names = {name.casefold() for name in symbol_names(text)}
    names.update(match[0].casefold() for match in literal_tokens(text))
    return frozenset(names)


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
    if match["version"]:
        return None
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
    CONFLICT = auto()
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
    version = "." in target
    number = "" if version else _digits(target)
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
        elif (series and any(code.startswith(series[0]) for code in codes)) or (
            version and any("." in code for code in codes)
        ):
            alternatives.add(body)
        for code, subject in codes.items():
            if subject and subject in subjects:
                groups[subject].append((code, body))
            elif subject and number and _digits(code) == number:
                overlaps.add(body)

    # 有精确命中时降低相邻版本的词面贡献，仍保留对比证据。
    if alternatives and LiteralMatch.EXACT in matches.values():
        for body in alternatives:
            matches[body] = LiteralMatch.ALTERNATIVE
    targets = set(wanted)
    for subject, group in groups.items():
        if not subject.distinguishes({code for code, _ in group}, targets):
            continue
        for code, body in group:
            if code not in wanted and matches.get(body) is not LiteralMatch.EXACT:
                matches[body] = LiteralMatch.CONFLICT
    # 同一系列已有明确对照但缺少本号，补查称谓与编号之间夹有量词的记录。
    if target and LiteralMatch.CONFLICT in matches.values() and LiteralMatch.EXACT not in matches.values():
        if series and (subject := wanted[target]):
            nearby = re.compile(re.escape(subject.label) + r"[一-鿿]{0,2}\s*" + re.escape(series[0]), re.IGNORECASE)
            for body in alternatives:
                if nearby.search(body):
                    matches[body] = LiteralMatch.CONFLICT
        for body in overlaps:
            matches.setdefault(body, LiteralMatch.NUMBER_OVERLAP)
    return matches


def conflicting_names(query: str, focus: str, contents: Iterable[str]) -> Iterator[str]:
    """重复名录中两字各自命中不同名称，不能拼出新主体。多目标、通用问法和孤例保留。"""
    if len(focus) < 4:
        return
    groups: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for body in contents:
        row = _NAME_ROW.match(body)
        if row and row[2][:2] in focus:
            groups[row[2]].append((row[1], body))
    for header, group in groups.items():
        if len(group) < 3:
            continue
        label = header[:2]
        pos = focus.find(label)
        if pos < 2 or focus.count(label) != 1:
            continue
        target = focus[pos - 2:pos]
        names = {name for name, _ in group}
        if len(names) < 3 or target + label not in query:
            continue
        if any(name in focus or name in query for name in names):
            continue
        if any(name[0] == target[0] for name in names) and any(name[1] == target[1] for name in names):
            for _, body in group:
                if target not in body:
                    yield body
