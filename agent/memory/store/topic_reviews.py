"""专题复核跟随原件版本与结论，便签行号仅用于跳转和本次修订的豁免。"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Sequence

import aiosqlite

from ..note_references import NoteCitation

ReviewKey = tuple[str, int, str]
ClaimLookup = ReviewKey | tuple[str, int, str, str]


def review_signature(path: str, line: int, target: str, revision: str, reason: str, version: str) -> str:
    identity = (path, str(line), target, revision, reason, version)
    return hashlib.sha256("\0".join(identity).encode()).hexdigest()


async def pending_claims(db: aiosqlite.Connection, path: str) -> list[aiosqlite.Row]:
    return list(await db.execute_fetchall("""SELECT n.target,n.source_version,n.claim_key,c.mid,c.version,n.review_through
        FROM note_links n LEFT JOIN note_reference_issues i USING(path,line,target)
        LEFT JOIN note_review_sources c USING(signature)
        WHERE n.path=? AND (n.review_through IS NOT NULL OR c.mid IS NOT NULL)
        ORDER BY c.mid DESC""", (path,)))


async def relocate_claims(db: aiosqlite.Connection, path: str, revision: str,
                          links: list[NoteCitation], pending: list[aiosqlite.Row]) -> None:
    """在同一索引事务中把未决依据带到新位置。旧索引缺少结论指纹时保守保留提示。"""
    if not pending:
        return
    candidates: dict[tuple[str, int, str | None], list[aiosqlite.Row]] = defaultdict(list)
    for row in pending:
        candidates[row["target"], row["source_version"], row["claim_key"]].append(row)
    pins: dict[int, set[str]] = defaultdict(set)
    for link in links:
        if link.source_version:
            pins[link.line].add(link.target)
    for link in links:
        if not link.source_version or not link.claim_key:
            continue
        key = (link.target, link.source_version)
        matches = candidates.get((*key, link.claim_key)) or candidates.get((*key, None))
        if not matches:
            continue
        prior = next((r for r in matches if r["mid"] and f"mem:{r['mid']}" not in pins[link.line]), matches[0])
        mid, version = prior["mid"], prior["version"]
        if mid and f"mem:{mid}" not in pins[link.line]:
            signature = review_signature(path, link.line, link.target, revision, "new_topic_evidence",
                                         f"{link.source_version}/{mid}@{version}")
            await db.execute("INSERT INTO note_reference_issues VALUES(?,?,?,?,?)",
                             (path, link.line, link.target, "new_topic_evidence", signature))
            await db.execute("INSERT INTO note_review_sources VALUES(?,?,?)", (signature, mid, version))
        through = prior["review_through"] or mid
        if through is not None:
            await db.execute("UPDATE note_links SET review_through=? WHERE path=? AND line=? AND target=?",
                             (through, path, link.line, link.target))


async def topic_reviews(db: aiosqlite.Connection, keys: Sequence[ClaimLookup]) -> dict[ReviewKey, int]:
    """按原件和结论查待复核项，已索引导航可直接按行查。每次重验公开版本和豁免。"""
    if not keys:
        return {}
    rows = await db.execute_fetchall("""WITH wanted(path,line,target,claim) AS (
        SELECT json_extract(value,'$[0]'),json_extract(value,'$[1]'),json_extract(value,'$[2]'),
               json_extract(value,'$[3]') FROM json_each(?))
        SELECT k.path,k.line,k.target,c.mid FROM wanted k JOIN note_links n ON n.path=k.path AND n.target=k.target
        AND (k.claim IS NULL OR n.claim_key IS NULL OR n.claim_key=k.claim)
        AND (n.line=k.line OR (k.claim IS NOT NULL AND NOT EXISTS(
            SELECT 1 FROM note_links exact WHERE exact.path=k.path AND exact.line=k.line AND exact.target=k.target
            AND (exact.claim_key=k.claim OR exact.claim_key IS NULL))))
        JOIN note_reference_issues i ON i.path=n.path AND i.line=n.line AND i.target=n.target
        JOIN note_review_sources c ON c.signature=i.signature
        JOIN public_topic_facts a ON a.id=CAST(substr(n.target,5) AS INTEGER) AND a.version=n.source_version
        JOIN public_topic_facts b ON b.id=c.mid AND b.version=c.version
        WHERE NOT EXISTS(SELECT 1 FROM graph_curation_exemptions x WHERE x.kind='note_reference'
            AND x.signature=i.signature AND x.active=1 AND n.line=k.line)
        ORDER BY n.line=k.line,c.mid""", (json.dumps(keys),))
    return {(r[0], r[1], r[2]): r[3] for r in rows}
