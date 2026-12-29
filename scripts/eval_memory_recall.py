#!/usr/bin/env python3
"""离线评测本地检索和可见摘录。默认使用随仓合成语料，无外部模型调用。

python scripts/eval_memory_recall.py [-k 5] [--auto]
python scripts/eval_memory_recall.py cases.json --db /path/to/memory.db

外部数据库使用 SQLite 在线只读快照。结果只打印用例序号、命中位置及汇总，不输出问题或原文。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import sqlite3
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field, FiniteFloat

if TYPE_CHECKING:
    from agent.memory.memory_store import MemoryStore
    from agent.memory.memory_types import MemorySearchResult
    from agent.memory.store.ranking import Candidate

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
DEFAULT_CASES = ROOT / "scripts/eval_recall_cases.json"


class Sample(BaseModel):
    key: str = Field(min_length=1)
    content: str = Field(min_length=1)
    previous: str = ""
    embedding: list[FiniteFloat] | None = Field(default=None, min_length=1)


@dataclass(frozen=True, slots=True)
class Excerpt:
    key: str
    text: str
    path: str = ""
    start: int = 0
    end: int = 0

    @classmethod
    def candidate(cls, row: Candidate) -> Excerpt:
        from agent.memory.memory_types import MemoryEntry

        item = row.item
        if isinstance(item, MemoryEntry):
            return cls(f"mem:{item.id}", item.content)
        return cls(item.id, item.snippet, item.path, item.start_line, item.end_line)


class Case(BaseModel):
    query: str = Field(min_length=1)
    relevant: list[str] = Field(default_factory=list)
    expect: list[str] = Field(default_factory=list)
    empty: bool = False
    note: str = ""
    group: str = ""
    path: str = ""
    line: int | None = Field(default=None, ge=1)
    forbid: list[str] = Field(default_factory=list)
    vector: list[FiniteFloat] | None = Field(default=None, min_length=1)

    def matches(self, item: Excerpt, targets: set[str]) -> bool:
        if self.path and self.path != item.path:
            return False
        text = item.text
        if self.line:
            if not item.start <= self.line <= item.end or item.end - item.start != text.count("\n", 0, -1):
                return False
            text = text.split("\n")[self.line - item.start]
        return item.key in targets or any(word in text for word in self.expect)


class Corpus(BaseModel):
    memories: list[Sample] = Field(default_factory=list)
    cases: list[Case] = Field(min_length=1)
    vector_space: str = ""

    def check(self, external: bool) -> None:
        if external == bool(self.memories):
            raise ValueError("合成数据应包含 memories，外部用例须单独用 --db 指定配套记忆库")
        if external and not self.vector_space and any(c.vector for c in self.cases):
            raise ValueError("外部查询向量须声明 vector_space 指纹")
        keys = {sample.key for sample in self.memories}
        if len(keys) != len(self.memories):
            raise ValueError("合成记忆 key 重复")
        for i, case in enumerate(self.cases, 1):
            if sum((bool(case.relevant), bool(case.expect), case.empty)) != 1:
                raise ValueError(f"用例 {i} 必须选择 relevant、expect 或 empty 中的一种判定")
            if any(not term.strip() for term in (*case.expect, *case.relevant, *case.forbid)):
                raise ValueError(f"用例 {i} 的目标或匹配子串不能为空")
            if keys and not keys.issuperset(case.relevant):
                raise ValueError(f"用例 {i} 引用了未知记忆")
            if (case.line and not case.path) or (case.path and case.empty):
                raise ValueError(f"用例 {i} 的行号需要文件路径和正向目标")


@dataclass(frozen=True, slots=True)
class Trial:
    group: str
    empty: bool
    count: int
    covered: bool
    rank: int
    recall: float | None
    conflict: bool
    vectors: bool
    states: tuple[str, ...]
    chars: int
    ms: float

    @property
    def passed(self) -> bool:
        if self.empty:
            return not self.count
        return bool(self.rank) and self.recall in (None, 1.) and not self.conflict


async def visible(
    store: MemoryStore, results: list[MemorySearchResult], k: int, auto: bool,
) -> tuple[list[Excerpt], int]:
    """通过产品渲染器统计材料字符数。匹配只看展示原文，避免归属和提示词误命中。"""
    from agent.memory.recall_format import format_recall_result
    from agent.memory.recall_materials import prepare_materials, render_recall_blocks, verify_sources
    from core.sanitizer import sanitize_for_context

    if auto:
        hits = await prepare_materials(store, results, "", limit=k)
        messages, _ = await render_recall_blocks(hits, None, {})
        excerpts = []
        for hit in hits:
            passage = hit.display_passage(500)
            excerpts.append(Excerpt(hit.id, sanitize_for_context(passage.text), hit.path, *hit.display_lines(passage)))
        return excerpts, sum(len(msg["content"]) for msg in messages)
    rows = [format_recall_result(hit) for hit in await verify_sources(store, results)]
    return [Excerpt(row["id"], row["content"], row.get("path", ""), row.get("start_line", 0), row.get("end_line", 0))
            for row in rows], len(json.dumps(rows, ensure_ascii=False)) if rows else 0


async def evaluate(
    store: MemoryStore, case: Case, ids: dict[str, str], k: int, auto: bool, space: str, index: int,
) -> Trial:
    from agent.memory.store.ranking import AutoRecall, SearchTrace
    from agent.vector_space import QueryVector, VectorSpace

    trace = SearchTrace()
    vector = QueryVector(case.vector, VectorSpace(space)) if case.vector and space else case.vector
    start = perf_counter()
    results = await store.search_unified(
        query=case.query, limit=k, query_vec=vector, auto_recall=AutoRecall(focus=case.query) if auto else None,
        trace=trace,
    )
    shown, chars = await visible(store, results, k, auto)
    elapsed = (perf_counter() - start) * 1000
    if vector and not trace.vector_available:
        raise ValueError(f"用例 {index} 的向量与索引空间不匹配")
    targets = {ids.get(key, key) for key in case.relevant}
    covered = any(case.matches(Excerpt.candidate(c), targets) for c in trace.candidates)
    hits = [(i, item) for i, item in enumerate(shown, 1) if case.matches(item, targets)]
    rank = hits[0][0] if hits else 0
    recall = len({item.key for _, item in hits}) / len(targets) if targets else None
    conflict = any(word in item.text for word in case.forbid for item in shown)
    states = tuple(c.signals.vector_state for c in trace.candidates)
    row = Trial(case.group, case.empty, len(shown), covered, rank, recall, conflict,
                trace.vector_available, states, chars, elapsed)
    location = " ".join(f"L{item.start}-{item.end}" for _, item in hits if item.path)
    print(f"{'PASS' if row.passed else 'MISS'} #{index} candidate={int(covered)} rank={rank} "
          f"conflict={int(conflict)} chars={chars} {location}".rstrip())
    return row


def report(rows: list[Trial], k: int) -> None:
    positive = [r for r in rows if not r.empty]
    negatives = [r for r in rows if r.empty]
    if n := len(positive):
        print(f"Candidate coverage: {sum(r.covered for r in positive)}/{n}")
        for cutoff in sorted({1, min(3, k), k}):
            hits = sum(0 < r.rank <= cutoff for r in positive)
            print(f"Hit@{cutoff}: {hits}/{n} ({hits / n:.1%})")
        print(f"MRR@{k}: {sum(1 / r.rank for r in positive if r.rank) / n:.3f}")
        recalls = [r.recall for r in positive if r.recall is not None]
        if recalls:
            print(f"Recall@{k} (macro, labeled targets): {sum(recalls) / len(recalls):.1%}")
    if negatives:
        print(f"Empty queries: {sum(not r.count for r in negatives)}/{len(negatives)}")
        print(f"Off-topic excerpts: {sum(r.count for r in negatives)}")
    print(f"Conflicts: {sum(r.conflict for r in rows)}")
    states = Counter(state for r in rows for state in r.states)
    print(f"Vector queries: {sum(r.vectors for r in rows)}/{len(rows)}  candidate states={dict(sorted(states.items()))}")
    print(f"Visible chars: {sum(r.chars for r in rows)}  P95 ms: {sorted(r.ms for r in rows)[math.ceil(.95 * len(rows)) - 1]:.2f}")


async def run(
    cases_path: Path, db_path: Path | None, top_k: int, *, auto: bool = False,
    notes_root: Path | None = None, uploads_root: Path | None = None,
) -> int:
    from agent.memory.memory_store import MemoryStore
    from agent.memory.memory_types import MemoryEntry, MemoryType
    from core.sqlite_utils import online_sqlite_backup

    if top_k < 1:
        raise ValueError("k 必须大于零")
    raw = json.loads(cases_path.read_text(encoding="utf-8"))
    corpus = Corpus.model_validate({"cases": raw} if isinstance(raw, list) else raw)
    corpus.check(db_path is not None)
    with TemporaryDirectory(prefix="anelf-recall-") as directory:
        tmp = Path(directory) / "eval.db"
        if db_path is not None:
            if not db_path.is_file():
                raise ValueError(f"记忆库不存在 {db_path}")
            await online_sqlite_backup(db_path, tmp)
        store = MemoryStore(str(tmp), notes_root=notes_root, uploads_root=uploads_root)
        try:
            store.set_cognee_projection_enabled(False)
            ids: dict[str, str] = {}
            for sample in corpus.memories:
                entry = MemoryEntry(memory_type=MemoryType.SEMANTIC, content=sample.previous or sample.content,
                                    source="eval", timestamp=1700000000., embedding=None if sample.previous else sample.embedding)
                entry.id = await store.add(entry)
                if sample.previous:
                    entry.content = sample.content
                    if not await store.update(entry, new_embedding=sample.embedding):
                        raise RuntimeError(f"无法更新合成记忆 {sample.key}")
                ids[sample.key] = f"mem:{entry.id}"

            rows = [await evaluate(store, case, ids, top_k, auto, corpus.vector_space, i)
                    for i, case in enumerate(corpus.cases, 1)]
            report(rows, top_k)
            for group in sorted({row.group for row in rows if row.group}):
                print(f"\n[{group}]")
                report([row for row in rows if row.group == group], top_k)
            return 0 if all(row.passed for row in rows) else 1
        finally:
            await store.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("cases", nargs="?", type=Path, default=DEFAULT_CASES)
    parser.add_argument("--db", type=Path, help="与外部用例集配套的记忆库")
    parser.add_argument("--notes-root", type=Path, help="外部便签原件目录")
    parser.add_argument("--uploads-root", type=Path, help="外部上传目录，原件位于其 docs 子目录")
    parser.add_argument("--auto", action="store_true", help="使用自动召回筛选和动态材料渲染")
    parser.add_argument("-k", type=int, default=5)
    args = parser.parse_args()
    try:
        return asyncio.run(run(args.cases, args.db, args.k, auto=args.auto,
                               notes_root=args.notes_root, uploads_root=args.uploads_root))
    except (OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(2, f"评测输入或数据库错误 {exc}\n")


if __name__ == "__main__":
    sys.exit(main())
