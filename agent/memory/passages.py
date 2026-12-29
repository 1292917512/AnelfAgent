"""按当前问题从记忆与规划材料中选择原文。

模型看到匹配位置附近的原文。调用方指定字符预算，选段不调用模型。
该查询只在动态材料的渲染期间使用，不写入缓存前缀。
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from itertools import chain

from core.sanitizer import sanitize_for_context, truncate_middle
from core.tags import strip_functional_tags, strip_message_meta_tags
from core.text_passage import TextPassage, matching_span, passage_around

from .store.identifiers import SymbolQuery, literal_tokens


@dataclass(frozen=True, slots=True)
class PassageQuery:
    """排名与摘录使用同一组完整查询词和相同匹配边界。"""

    pattern: re.Pattern[str] | None
    identifiers: frozenset[str] = frozenset()
    symbols: SymbolQuery = SymbolQuery(frozenset(), frozenset())
    preferred: frozenset[str] = frozenset()

    @classmethod
    def from_text(cls, text: str) -> PassageQuery:
        clean = strip_functional_tags(strip_message_meta_tags(text)).strip()
        if not clean:
            return cls(None)
        import jieba

        focus = truncate_middle(clean, 1000, marker=" ")
        words = {
            word for word in jieba.cut(focus)
            if (len(word) > 1 or word == focus) and any(char.isalnum() for char in word)
        }
        return cls.from_terms(focus, words)

    @classmethod
    def from_terms(cls, focus: str, words: Iterable[str], *, preferred: frozenset[str] = frozenset()) -> PassageQuery:
        """复用检索阶段的分词，同时识别完整编号与代码名称。"""
        anchors = {match[0].casefold() for match in literal_tokens(focus)}
        symbols = SymbolQuery.from_text(focus)
        ascii_words: list[str] = []
        patterns: list[str] = []
        for word in sorted(words, key=lambda word: (-len(word), word)):
            if word:
                (ascii_words if word.isascii() else patterns).append(re.escape(word))
        if ascii_words:
            alternatives = "|".join(ascii_words)
            patterns.append(rf"(?a:(?<![a-z0-9])(?:{alternatives})(?![a-z0-9]))")
        return cls(
            re.compile("|".join(patterns), re.IGNORECASE) if patterns else None,
            frozenset(anchors) | symbols.explicit, symbols, preferred,
        )

    def evidence_span(self, text: str, *, limit: int) -> tuple[int, int] | None:
        """先定位完整编号和日期，再按查询词覆盖选取上下文。"""
        return self.anchor_span(text, limit=limit) or matching_span(
            self._matches(text), max_chars=limit, preferred=self.preferred,
        )

    def _anchors(self, text: str) -> frozenset[str]:
        if self.symbols.candidates == self.symbols.explicit:
            return self.identifiers
        return self.identifiers | self.symbols.confirmed(text)

    def anchor_span(self, text: str, *, limit: int) -> tuple[int, int] | None:
        """只在完整对象出现时固定摘录位置，留给更短的输出预算复用。"""
        identifiers = self._anchors(text)
        if not identifiers:
            return None
        matches = literal_tokens(text, wanted=identifiers)
        if not (first := next(matches, None)):
            return None
        if not (second := next(matches, None)):
            return first.span()
        terms = self._evidence_terms(text, chain((first, second), matches), limit)
        return matching_span(terms, max_chars=limit, preferred=identifiers)

    def _evidence_terms(
        self, text: str, anchors: Iterator[re.Match[str]], limit: int,
    ) -> Iterator[re.Match[str]]:
        """只搜索能与编号同窗的词。邻近窗口合并，完整编号内部不再分词。"""
        if self.pattern is None:
            yield from anchors
            return
        start = 0
        for anchor in anchors:
            if not start or anchor.start() - start > 2 * limit:
                if start:
                    yield from self.pattern.finditer(text, start, start + limit)
                start = max(0, anchor.start() - limit)
            yield from self.pattern.finditer(text, start, anchor.start())
            yield anchor
            start = anchor.end()
        yield from self.pattern.finditer(text, start, start + limit)

    def _matches(self, text: str) -> Iterator[re.Match[str]]:
        return self.pattern.finditer(text) if self.pattern else iter(())

    def score(self, text: str) -> int:
        return len({match[0].casefold() for match in self._matches(text)})

    def excerpt(self, text: str, limit: int) -> str:
        clean = sanitize_for_context(text, max_chars=len(text))
        return self.select(clean, limit=limit).text

    def select(self, text: str, *, limit: int = 500) -> TextPassage:
        """以同一匹配边界选原文，留给便签和文件定位真实行号。"""
        span = self.evidence_span(text, limit=limit) if len(text) > limit else None
        return passage_around(text, *(span or (0, 0)), max_chars=limit)

    def priority(self, text: str) -> tuple[int, int]:
        """小节先比较完整对象覆盖，再比较普通词覆盖。"""
        hits = literal_tokens(text, wanted=self._anchors(text))
        return len({m[0].casefold() for m in hits}), self.score(text)
