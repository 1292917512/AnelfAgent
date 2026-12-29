"""原生记忆与便签的引用索引，按源修订维护，不复制领域正文。"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

import aiosqlite

from ..memory_types import GOAL_SOURCE, MemoryEntry, MemoryType
from ..note_references import NOTE_REFERENCE_VERSION, NoteCitation, Reference
from ._shared import MEM_COLUMNS_NO_EMB, row_to_entry
from .section_links import section_neighbors
from .topic_reviews import ClaimLookup, ReviewKey, pending_claims, relocate_claims, topic_reviews
from .topic_scope import backfill_scopes, init_topic_scope, scoped_successors

if TYPE_CHECKING:
    from .connection import MemoryConnectionManager


async def init_reference_index(db: aiosqlite.Connection) -> None:
    await db.execute(f"""CREATE VIEW IF NOT EXISTS public_topic_facts AS SELECT id,version FROM memories
        WHERE type IN ('{MemoryType.SEMANTIC.value}','{MemoryType.EPISODIC.value}') AND importance>0 AND source!='{GOAL_SOURCE}'
        AND json_valid(metadata_json) AND coalesce(json_extract(metadata_json,'$.sensitivity'),'normal')='normal'
        AND json_extract(metadata_json,'$.merged_into') IS NULL""")
    await db.execute("CREATE TABLE IF NOT EXISTS note_link_files(path TEXT PRIMARY KEY, revision TEXT NOT NULL)")
    await db.execute("""CREATE TABLE IF NOT EXISTS note_links(
        path TEXT NOT NULL,line INTEGER NOT NULL,section INTEGER NOT NULL,heading TEXT NOT NULL,target TEXT NOT NULL,
        PRIMARY KEY(path,line,target))""")
    await db.execute("CREATE INDEX IF NOT EXISTS idx_note_section ON note_links(path,section,target)")
    await db.execute("CREATE INDEX IF NOT EXISTS idx_note_target ON note_links(target,path,line)")
    await init_topic_scope(db)
    await db.execute("""CREATE TABLE IF NOT EXISTS note_reference_issues(
        path TEXT NOT NULL,line INTEGER NOT NULL,target TEXT NOT NULL,reason TEXT NOT NULL,signature TEXT NOT NULL,
        PRIMARY KEY(path,line,target))""")
    await db.execute("""CREATE TABLE IF NOT EXISTS note_review_sources(
        signature TEXT PRIMARY KEY,mid INTEGER NOT NULL,version INTEGER NOT NULL)""")
    for event in ("DELETE", "UPDATE OF signature"):
        await db.execute(f"""CREATE TRIGGER IF NOT EXISTS review_source_{event.split()[0]} AFTER {event} ON note_reference_issues
            BEGIN DELETE FROM note_review_sources WHERE signature=OLD.signature; END""")
    await db.execute("""CREATE TRIGGER IF NOT EXISTS note_reference_issue_deleted AFTER DELETE ON note_links BEGIN
        DELETE FROM note_reference_issues WHERE path=OLD.path AND line=OLD.line AND target=OLD.target; END""")
    await db.execute("""CREATE TRIGGER IF NOT EXISTS note_links_deleted AFTER DELETE ON files BEGIN
        DELETE FROM note_links WHERE path=OLD.path; DELETE FROM note_link_files WHERE path=OLD.path; END""")
    await db.execute("""CREATE TABLE IF NOT EXISTS memory_links(
        source INTEGER NOT NULL,target INTEGER NOT NULL,kind TEXT NOT NULL,PRIMARY KEY(source,target,kind))""")
    await db.execute("CREATE INDEX IF NOT EXISTS idx_memory_link_target ON memory_links(target,kind,source)")
    # 同一视图用于新写入与旧卷的分批索引，只展开 JSON 中明确存在的引用。
    obj = "CASE WHEN json_valid(m.metadata_json) THEN m.metadata_json ELSE '{}' END"
    await db.execute(f"""CREATE VIEW IF NOT EXISTS explicit_memory_links AS
        SELECT m.id AS source,l.value AS target,'link' AS kind
        FROM memories m JOIN json_each({obj},'$.linked_to') l
        WHERE json_type({obj},'$.linked_to')='array' AND l.type='integer' AND l.value>0 AND l.value!=m.id
        UNION ALL SELECT m.id, CAST(json_extract({obj},'$.merged_into') AS INTEGER),'redirect' FROM memories m
        WHERE CAST(json_extract({obj},'$.merged_into') AS INTEGER)>0""")
    for event, name, condition in (("INSERT", "insert", ""), ("UPDATE OF metadata_json", "update",
                                                              "WHEN OLD.metadata_json IS NOT NEW.metadata_json")):
        await db.execute(f"""CREATE TRIGGER IF NOT EXISTS memory_links_{name} AFTER {event} ON memories {condition}
            BEGIN DELETE FROM memory_links WHERE source=NEW.id;
            INSERT OR IGNORE INTO memory_links SELECT source,target,kind FROM explicit_memory_links WHERE source=NEW.id;
            END""")
    await db.execute("""CREATE TRIGGER IF NOT EXISTS memory_links_delete AFTER DELETE ON memories
        BEGIN DELETE FROM memory_links WHERE source=OLD.id; END""")
    await db.execute("INSERT OR IGNORE INTO schema_meta(key,value) VALUES('memory_link_cursor','0')")


async def replace_note_links(db: aiosqlite.Connection, path: str, revision: str, links: list[NoteCitation]) -> None:
    pending = await pending_claims(db, path) if any(link.source_version for link in links) else []
    await db.execute("DELETE FROM note_links WHERE path=?", (path,))
    if links:
        await db.executemany("INSERT INTO note_links(path,line,section,heading,target,source_version,claim_key) VALUES(?,?,?,?,?,?,?)",
                             [(path, l.line, l.section, l.heading, l.target, l.source_version, l.claim_key) for l in links])
    await relocate_claims(db, path, revision, links, pending)
    await db.execute("INSERT OR REPLACE INTO note_link_files(path,revision,parser) VALUES(?,?,?)",
                     (path, revision, NOTE_REFERENCE_VERSION))


class ReferenceIndex:
    def __init__(self, conn: MemoryConnectionManager) -> None:
        self._conn = conn

    async def public_fact_versions(self, ids: set[int]) -> dict[int, int]:
        """共享专题只采信仍在原编号上的公开事实或事件。只取版本，不加载正文或向量。"""
        db = await self._conn.get_db()
        rows = await db.execute_fetchall("SELECT id,version FROM public_topic_facts WHERE id IN (SELECT value FROM json_each(?))",
                                        (json.dumps(sorted(ids)),))
        return {row[0]: row[1] for row in rows}

    async def public_facts(self, ids: set[int]) -> dict[int, MemoryEntry]:
        """用同一 SQLite 快照读取本批专题原件，省去按条解析重定向和向量。"""
        db = await self._conn.get_db()
        rows = await db.execute_fetchall(f"SELECT {MEM_COLUMNS_NO_EMB} FROM memories WHERE id IN ("
            "SELECT id FROM public_topic_facts WHERE id IN (SELECT value FROM json_each(?)))",
            (json.dumps(sorted(ids)),))
        return {row["id"]: row_to_entry(row, with_embedding=False) for row in rows}

    @asynccontextmanager
    async def guard_fact_versions(self, pins: dict[int, int]) -> AsyncIterator[None]:
        """只在提交便签的短窗口锁住所见原件，外部进程的更新同样遵守 SQLite 写锁。"""
        db = await self._conn.get_db()
        async with self._conn.tx(db):
            await db.execute("BEGIN IMMEDIATE")
            if await self.public_fact_versions(set(pins)) != pins:
                raise ValueError("依据版本已变或不属于可引用的公开事实、事件，请重新查阅原件")
            yield

    async def backfill(self, limit: int = 256) -> None:
        """一次心跳最多补一个主键窗口，和新写入使用同一原子索引。"""
        db = await self._conn.get_db()
        async with self._conn.tx(db):
            rows = list(await (await db.execute("""SELECT id FROM memories WHERE id>(
                SELECT CAST(value AS INTEGER) FROM schema_meta WHERE key='memory_link_cursor'
            ) ORDER BY id LIMIT ?""", (limit,))).fetchall())
            if rows:
                last = rows[-1][0]
                await db.execute("INSERT OR IGNORE INTO memory_links SELECT * FROM explicit_memory_links "
                                 "WHERE source BETWEEN ? AND ?", (rows[0][0], last))
                await db.execute("UPDATE schema_meta SET value=? WHERE key='memory_link_cursor'", (str(last),))

    async def sync_topic_scopes(self, pinned: set[int], limit: int = 256) -> None:
        db = await self._conn.get_db()
        async with self._conn.tx(db):
            await backfill_scopes(db, pinned, limit)

    async def topic_successors(self, mid: int, limit: int = 4, *, through: int | None = None) -> list[int]:
        return await scoped_successors(await self._conn.get_db(), mid, limit, through)

    async def reindex_note(self, path: str, revision: str, links: list[NoteCitation]) -> None:
        db = await self._conn.get_db()
        async with self._conn.tx(db):
            row = await (await db.execute("SELECT hash FROM files WHERE path=?", (path,))).fetchone()
            if row and row[0] == revision:
                await replace_note_links(db, path, revision, links)

    async def review_batch(self, limit: int) -> list[dict[str, Any]]:
        """依 rowid 轮转一小批引用。后插入的引用、已检查的目标均会重新经过。"""
        db = await self._conn.get_db()
        cursor = await (await db.execute("SELECT value FROM schema_meta WHERE key='note_review_cursor'")).fetchone()
        sql = """SELECT n.rowid AS cursor,n.path,n.line,n.target,n.source_version,n.review_through,f.revision,
                 (SELECT json_group_array(p.target) FROM note_links p WHERE p.path=n.path AND p.line=n.line
                  AND p.source_version>0) AS line_pins FROM note_links n
                 JOIN note_link_files f USING(path) WHERE f.parser=? AND n.rowid>? ORDER BY n.rowid LIMIT ?"""
        rows = await (await db.execute(sql, (NOTE_REFERENCE_VERSION, int(cursor[0]) if cursor else 0, limit))).fetchall()
        if not rows and cursor:
            rows = await (await db.execute(sql, (NOTE_REFERENCE_VERSION, 0, limit))).fetchall()
        return [dict(row) for row in rows]

    async def finish_review(self, batch: list[tuple[dict[str, Any], str | None, str]]) -> None:
        if not batch:
            return
        db = await self._conn.get_db()
        async with self._conn.tx(db):
            for row, reason, signature in batch:
                if reason is None:
                    continue
                key = (row["path"], row["line"], row["target"])
                current = await (await db.execute("""SELECT 1 FROM note_links n JOIN note_link_files f USING(path)
                    WHERE n.path=? AND line=? AND target=? AND revision=?""", (*key, row["revision"]))).fetchone()
                if not current:
                    continue
                if row.get("next_through") != row.get("review_through"):
                    await db.execute("UPDATE note_links SET review_through=? WHERE path=? AND line=? AND target=?",
                                     (row.get("next_through"), *key))
                if reason:
                    await db.execute("""INSERT INTO note_reference_issues VALUES(?,?,?,?,?)
                        ON CONFLICT(path,line,target) DO UPDATE SET reason=excluded.reason,signature=excluded.signature
                        WHERE signature!=excluded.signature""", (*key, reason, signature))
                    if "candidate_id" in row:
                        await db.execute("INSERT OR IGNORE INTO note_review_sources VALUES(?,?,?)",
                                         (signature, row["candidate_id"], row["candidate_version"]))
                else:
                    await db.execute("DELETE FROM note_reference_issues WHERE path=? AND line=? AND target=?", key)
            await db.execute("INSERT OR REPLACE INTO schema_meta(key,value) VALUES('note_review_cursor',?)",
                             (str(batch[-1][0]["cursor"]),))

    async def issues(self, signatures: set[str] | None = None) -> list[dict[str, Any]]:
        db = await self._conn.get_db()
        rows = await (await db.execute("""SELECT i.path,i.line,n.heading,i.target,i.reason,f.revision,
            i.signature AS exempt_signature FROM note_reference_issues i JOIN note_links n USING(path,line,target)
            JOIN note_link_files f USING(path) WHERE f.parser=? AND NOT EXISTS(SELECT 1 FROM graph_curation_exemptions x
                WHERE x.active=1 AND x.kind='note_reference' AND x.signature=i.signature)
            AND (? IS NULL OR i.signature IN (SELECT value FROM json_each(?))) ORDER BY i.path,i.line,i.target LIMIT 10""",
            (NOTE_REFERENCE_VERSION, None if signatures is None else 1, json.dumps(sorted(signatures or ()))))).fetchall()
        issues = [dict(row) for row in rows]
        reviews = await self.topic_reviews([(i["path"], i["line"], i["target"]) for i in issues if i["reason"] == "new_topic_evidence"])
        for issue in issues:
            if candidate := reviews.get((issue["path"], issue["line"], issue["target"])):
                issue["review_reference"] = f"mem:{candidate}"
        return [issue for issue in issues if issue["reason"] != "new_topic_evidence" or "review_reference" in issue]

    async def review_exemptions(self, signatures: list[str]) -> set[str]:
        db = await self._conn.get_db()
        rows = await db.execute_fetchall("""SELECT signature FROM graph_curation_exemptions WHERE kind='note_reference'
            AND active=1 AND signature IN (SELECT value FROM json_each(?))""", (json.dumps(signatures),))
        return {r[0] for r in rows}

    async def topic_reviews(self, keys: Sequence[ClaimLookup]) -> dict[ReviewKey, int]:
        return await topic_reviews(await self._conn.get_db(), keys) if keys else {}

    async def has_routes(self, ids: list[int]) -> bool:
        if not ids:
            return False
        db = await self._conn.get_db()
        keys = json.dumps(ids)
        row = await (await db.execute("""WITH seeds(id) AS (SELECT value FROM json_each(?))
            SELECT EXISTS(SELECT 1 FROM memory_links WHERE source IN seeds OR target IN seeds)
                OR EXISTS(SELECT 1 FROM graph_edges WHERE source_memory_id IN seeds AND archived=0)
                OR EXISTS(SELECT 1 FROM note_links WHERE target IN (SELECT 'mem:'||id FROM seeds))""", (keys,))).fetchone()
        return bool(row and row[0])

    async def origins(self, ids: list[int]) -> list[int]:
        """按原生合并链可解析的深度反查旧编号，去环与重复。"""
        if not ids:
            return []
        db = await self._conn.get_db()
        rows = await (await db.execute("""
            WITH RECURSIVE refs(id,depth) AS (
                SELECT value,0 FROM json_each(?) UNION
                SELECT l.source,r.depth+1 FROM refs r JOIN memory_links l ON l.target=r.id AND l.kind='redirect'
                WHERE r.depth<2
            ) SELECT DISTINCT id FROM refs ORDER BY depth,id LIMIT 64
        """, (json.dumps(ids),))).fetchall()
        return [r[0] for r in rows]

    async def tag_members(self, tag: str, scope_tags: set[str], limit: int, offset: int) -> list[int]:
        db = await self._conn.get_db()
        rows = await (await db.execute("""WITH scope(value) AS (SELECT value FROM json_each(?))
            SELECT id FROM memories WHERE importance>0 AND json_extract(metadata_json,'$.merged_into') IS NULL
            AND EXISTS(SELECT 1 FROM json_each(tags_json) WHERE value=?)
            AND (COALESCE(json_extract(metadata_json,'$.sensitivity'),'normal')='normal'
                 OR (json_extract(metadata_json,'$.sensitivity') IN ('private','secret') AND EXISTS(
                    SELECT 1 FROM json_each(tags_json) t WHERE t.value IN scope AND
                      (t.value GLOB 'user:*' OR NOT EXISTS(SELECT 1 FROM json_each(tags_json) u WHERE u.value GLOB 'user:*')))))
            ORDER BY id DESC LIMIT ? OFFSET ?""", (json.dumps(sorted(scope_tags)), tag, limit, offset))).fetchall()
        return [row[0] for row in rows]

    async def related(self, ids: list[int], *, reverse: bool, limit: int, offset: int = 0) -> list[int]:
        source, target = ("target", "source") if reverse else ("source", "target")
        db = await self._conn.get_db()
        rows = await (await db.execute(f"""SELECT DISTINCT {target} FROM memory_links
            WHERE kind='link' AND {source} IN (SELECT value FROM json_each(?))
            ORDER BY {target} DESC LIMIT ? OFFSET ?""", (json.dumps(ids), limit, offset))).fetchall()
        return [r[0] for r in rows]

    async def citations(self, targets: list[str], *, path: str = "", section: int = 0,
                        excluded: tuple[str, ...] = (), limit: int = 24, offset: int = 0,
                        typed_window: tuple[int, int] | None = None, evidence_only: bool = False,
                        files_only: bool = False) -> list[dict[str, Any]]:
        params: list[str | int]
        if path:
            predicate, params = "n.path=?", [path]
            if targets:
                predicate = "(n.path=? OR n.target IN (SELECT value FROM json_each(?)))"
                params.append(json.dumps(targets))
            if typed_window:
                predicate += (" AND n.line BETWEEN ? AND ? AND n.target LIKE 'anelf-ref:%' "
                              "AND (n.target NOT LIKE 'anelf-ref:tag/%' OR n.target GLOB 'anelf-ref:tag/skill%3A*')")
                params.extend(typed_window)
            if section:
                predicate += " AND n.section=?"
                params.append(section)
        elif targets:
            predicate, params = "n.target IN (SELECT value FROM json_each(?))", [json.dumps(targets)]
            if len(targets) == 1 and targets[0].startswith("anelf-ref:file/") and targets[0].count("/") == 2:
                predicate = "(" + predicate + " OR n.target GLOB ?)"
                params.append(targets[0] + "/*")
        else:
            return []
        if files_only:
            predicate += " AND n.target GLOB 'anelf-ref:file/*'"
        if evidence_only:
            predicate += " AND n.source_version IS NULL AND (n.target GLOB 'mem:*' OR n.target GLOB 'anelf-ref:relation/*')"
        async with self._conn.read_committed() as db:
            rows = await db.execute_fetchall(f"""SELECT n.*,f.hash AS revision FROM note_links n
                JOIN note_link_files k ON k.path=n.path JOIN files f ON f.path=k.path AND f.hash=k.revision AND f.stale=0
                WHERE k.parser=? AND {predicate} AND NOT EXISTS(SELECT 1 FROM json_each(?) d WHERE instr(n.path,d.value||'/')=1)
                ORDER BY n.path,n.line,n.target LIMIT ? OFFSET ?""", (NOTE_REFERENCE_VERSION, *params, json.dumps(excluded), limit, offset))
        return [{key: row[key] for key in row.keys() if row[key] is not None} for row in rows]

    async def section_neighbors(self, ref: Reference, limit: int, offset: int) -> list[dict[str, Any]]:
        async with self._conn.read_committed() as db:
            return await section_neighbors(db, ref, limit, offset)

    async def pending(self) -> bool:
        db = await self._conn.get_db()
        row = await (await db.execute("""SELECT EXISTS(SELECT 1 FROM files f LEFT JOIN note_link_files n ON n.path=f.path
            WHERE f.path LIKE 'memory/%' AND (n.revision IS NULL OR n.revision!=f.hash OR n.parser!=?))
            OR EXISTS(SELECT 1 FROM memories WHERE id>(SELECT CAST(value AS INTEGER) FROM schema_meta
            WHERE key='memory_link_cursor'))""", (NOTE_REFERENCE_VERSION,))).fetchone()
        return bool(row and row[0])
