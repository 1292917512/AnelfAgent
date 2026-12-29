"""在原生全文索引中查找、保留并定位查询证据。

模型可见：同名、近名材料并存时，完整名称有机会进入已有候选池。
Token 影响：原候选池内替换，不扩大输出预算，不调用模型。
缓存影响：分词和匹配器只在本次检索中复用，不改变稳定前缀。
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from functools import cached_property
from typing import Any

import aiosqlite

from ..passages import PassageQuery
from .identifiers import SymbolQuery, literal_phrases, symbol_matches, symbol_names


def _match(tokens: Iterable[str]) -> str:
    return " OR ".join('"' + t.replace('"', '""') + '"' for t in dict.fromkeys(tokens))


@dataclass(frozen=True)
class LexicalQuery:
    """单次检索的词面输入。分词、FTS 语句和摘录匹配器在本次各路搜索间共享。"""

    raw: str
    primary: str = ""

    @classmethod
    def prepare(cls, query: str | LexicalQuery) -> LexicalQuery:
        return cls(query) if isinstance(query, str) else query

    @cached_property
    def words(self) -> tuple[str, ...]:
        from .tokenizer import tokenize_for_query

        return tuple(tokenize_for_query(self.raw, expand=False))

    @cached_property
    def terms(self) -> tuple[str, ...]:
        from .tokenizer import expand_terms

        return tuple(expand_terms(self.raw, self.words))

    @cached_property
    def foreground(self) -> frozenset[str]:
        """连续对话的当前输入。单句与规划的改写查询保留自身的词面。"""
        if not self.primary or self.primary == self.raw:
            return frozenset()
        before, current, after = self.raw.rpartition(self.primary)
        if not current:
            return frozenset()
        focus = current.casefold()
        history = (before + " " + after).casefold()
        if not any(w.casefold() in focus for w in self.words):
            return frozenset()
        return frozenset(t for word in self.terms if (t := word.casefold()) in focus and t not in history)

    @cached_property
    def match(self) -> str | None:
        return _match((*self.terms, *literal_phrases(self.raw), *symbol_names(self.raw))) or None

    @cached_property
    def focus(self) -> PassageQuery:
        words = frozenset(word.casefold() for word in self.words)
        return PassageQuery.from_terms(self.raw, self.terms, preferred=words & self.foreground or words)

    @cached_property
    def targets(self) -> SymbolQuery:
        return SymbolQuery.from_text(self.raw, self.primary)

    async def rows(
        self, db: aiosqlite.Connection, sql: str, params: Sequence[Any], limit: int, *, column: str,
    ) -> list[aiosqlite.Row]:
        """两路沿用各自的 SQL 过滤器。仅在满池漏掉完整名称时按原权限再查一次。"""
        if not self.match or limit <= 0:
            return []
        rows = list(await db.execute_fetchall(sql, (self.match, *params, limit)))
        if len(rows) < limit or not self.targets.candidates:
            return rows

        # 已写明名称时，补查只服务于这些名称，不为问句里没匹配的普通词额外查库。
        missing = self.targets.explicit or self.targets.candidates
        replaceable: list[int] = []
        for index, row in enumerate(rows):
            words = {hit[0] for hit in symbol_matches(row[column], missing)}
            if not any(self.targets.is_symbol(word) for word in words):
                replaceable.append(index)
            missing = missing.difference(word.casefold() for word in words)
            if not missing:
                return rows

        # 每个缺失名称最多留一个位置，优先保留已找到的各个对象及更高的全文排名。
        lookup = _match(sorted(missing))
        if not replaceable or lookup.casefold() == self.match.casefold():
            return rows
        for row in await db.execute_fetchall(sql, (lookup, *params, min(8, limit))):
            found = self.targets.confirmed(row[column], missing)
            if found:
                rows[replaceable.pop()] = row
                missing = missing.difference(found)
                if not replaceable or not missing:
                    break
        return rows
