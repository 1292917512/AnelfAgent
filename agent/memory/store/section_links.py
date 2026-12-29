"""查询当前解析器建立的小节级关联，所有关系直接来自便签原文。"""

from __future__ import annotations

import json
from typing import Any

import aiosqlite

from ..note_references import NOTE_REFERENCE_VERSION, Reference
from ..tag_query import TagQuery


async def section_neighbors(db: aiosqlite.Connection, ref: Reference, limit: int, offset: int) -> list[dict[str, Any]]:
    """标签与文件仅在同一小节建立导航；无标题的便签按行区分。"""
    if ref.kind not in ("tag", "file"):
        return []
    predicate = "a.target=?"
    params: list[str | int] = [ref.key]
    if ref.kind == "file":
        predicate = "(a.target=? OR a.target=?)" if ref.key != ref.location else "(a.target=? OR a.target GLOB ?)"
        params.append(ref.location if ref.key != ref.location else ref.key + "/*")
    other = "file" if ref.kind == "tag" else "tag"
    rows = await db.execute_fetchall(f"""SELECT b.path,MIN(b.line) AS line,b.section,b.heading,b.target,k.revision
        FROM note_links a JOIN note_links b ON b.path=a.path AND b.section=a.section
        JOIN note_link_files k ON k.path=b.path AND k.parser=?
        JOIN files f ON f.path=k.path AND f.hash=k.revision AND f.stale=0
        WHERE {predicate} AND b.target GLOB ? GROUP BY b.path,b.section,b.target
        ORDER BY b.path,b.section,line,b.target LIMIT ? OFFSET ?""",
        (NOTE_REFERENCE_VERSION, *params, "anelf-ref:" + other + "/*", limit, offset))
    return [dict(row) for row in rows]


async def tagged_sections(db: aiosqlite.Connection, query: TagQuery, excluded: tuple[str, ...],
                          limit: int) -> list[dict[str, Any]]:
    """先按索引定位正向标签，再在同一小节应用其余 AND / OR / NOT 条件。"""
    if not (query.all_of or query.any_of):
        return []
    params: list[str | int] = []

    def match(pattern: str, alias: str) -> str:
        subtree = pattern.endswith("/*")
        exact = Reference("tag", (pattern[:-2] if subtree else pattern,)).key
        params.append(exact)
        if subtree:
            params.append(exact + "%2F*")
            return f"({alias}.target=? OR {alias}.target GLOB ?)"
        return f"{alias}.target=?"

    def has(patterns: tuple[str, ...]) -> str:
        predicate = " OR ".join(match(p, "b") for p in patterns)
        return f"EXISTS(SELECT 1 FROM note_links b WHERE b.path=a.path AND b.section=a.section AND ({predicate}))"

    seeds = query.all_of[:1] or query.any_of
    clauses = ["(" + " OR ".join(match(p, "a") for p in seeds) + ")"]
    clauses.extend(has((p,)) for p in query.all_of[1:])
    if query.all_of and query.any_of:
        clauses.append(has(query.any_of))
    if query.none_of:
        clauses.append("NOT " + has(query.none_of))
    rows = await db.execute_fetchall(f"""SELECT DISTINCT a.path,a.section,a.heading,k.revision FROM note_links a
        JOIN note_link_files k ON k.path=a.path AND k.parser=? JOIN files f ON f.path=k.path AND f.hash=k.revision AND f.stale=0
        WHERE {' AND '.join(clauses)}
        AND NOT EXISTS(SELECT 1 FROM json_each(?) d WHERE instr(a.path,d.value||'/')=1)
        ORDER BY a.path,a.section LIMIT ?""", (NOTE_REFERENCE_VERSION, *params, json.dumps(excluded), limit))
    return [dict(row) for row in rows]
