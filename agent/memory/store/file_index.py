"""文件/chunks 索引与 embedding 缓存：memory.md + memory/*.md 分块索引存储。

覆盖 files / chunks / chunks_fts / embedding_cache 表的 CRUD 与检索
（sqlite-vec KNN 优先，keyset 分页批量评分兜底，LIKE 为 FTS 不可用时的回退）。
连接与 vec 索引维护由 MemoryConnectionManager 提供，本模块不自建连接。

模型可见：文件结果提供命中附近原文、行号和原始块范围，失效索引只在状态中计数。
Token：窗口最多 500 字符，与召回注入预算一致；无额外模型调用。
缓存：只改变查询结果，不改变稳定前缀或索引内容。
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Dict, Optional

import aiosqlite

from core.log import log
from core.sqlite_utils import escape_like

from ..memory_utils import FileSignature, indexed_signatures, pack_embedding, rank_embedding_blobs, unpack_embedding
from ..note_navigation import current_note_chunks, note_passage
from ..note_references import NOTE_REFERENCE_VERSION, NoteCitation
from ..tag_query import TagQuery
from ..topic_conclusions import ConclusionPassage, mask_conclusions
from ._shared import (
    extract_like_keywords,
    get_memory_config_value,
)
from .connection import MemoryConnectionManager
from .fts import LexicalQuery
from .reference_index import replace_note_links
from .section_links import tagged_sections
from .section_search import section_passages
from .tokenizer import tokenize_for_index

_UPSERT_FILE = """INSERT INTO files(path,hash,mtime_ns,size,chunk_profile,source_identity) VALUES(?,?,?,?,?,?)
    ON CONFLICT(path) DO UPDATE SET hash=excluded.hash,mtime_ns=excluded.mtime_ns,size=excluded.size,
    chunk_profile=excluded.chunk_profile,source_identity=excluded.source_identity,stale=0"""

_CHUNK_FIELDS = ("c.id, c.path, c.start_line, c.end_line, c.text, c.line_hash, i.mtime_ns, i.size, "
                 "i.source_identity, c.embedding IS NULL AS pending")
_FILE_JOIN = "LEFT JOIN files i ON i.path=c.path"
_CURRENT_INDEX = f"{_FILE_JOIN} WHERE IFNULL(i.stale,0)=0"


def _note_path_filter(directories: tuple[str, ...]) -> tuple[str, tuple[str, ...]]:
    """限定 chunks（别名 c）的候选范围，目录按完整索引路径逐字匹配。"""
    if not directories:
        return "", ()
    return (
        " AND NOT EXISTS (SELECT 1 FROM json_each(?) d WHERE instr(c.path, d.value || '/') = 1)",
        (json.dumps(directories),),
    )


def _chunk_hit(row: aiosqlite.Row, score: float) -> dict[str, Any]:
    """所有检索路径共用原件定位信息，行内片段保留整行摘要直到校验完成。"""
    return {"id": row["id"], "path": row["path"], "start_line": row["start_line"],
            "end_line": row["end_line"], "snippet": row["text"], "line_hash": row["line_hash"],
            "score": score, "source": "file", "pending": bool(row["pending"]),
            "_stamp": (row["size"], row["mtime_ns"], row["source_identity"])}


def _passages(
    results: list[Dict[str, Any]], query: str | LexicalQuery, notes_root: Path | None, docs_root: Path | None,
) -> list[Dict[str, Any]]:
    """为最终文件候选选择证据窗口，并保留原始块范围供完整读取。"""
    if not results:
        return []
    focus = LexicalQuery.prepare(query).focus
    passages = {}
    signatures = indexed_signatures((item["path"] for item in results), docs_root=docs_root) if docs_root else {}
    valid = []
    for item in results:
        path = item["path"]
        size, mtime_ns, identity = item.pop("_stamp")
        if docs_root is not None and path.startswith("uploads/docs/"):
            signature = signatures.get(path)
            if signature is None or (signature.size, signature.mtime_ns) != (size, mtime_ns):
                continue
            if identity is not None and signature.identity != identity:
                continue
            item["file_signature"] = signature
        valid.append(item)
        if path.startswith("memory/"):
            text, claims = mask_conclusions(item["path"], item["snippet"], item["start_line"], fragment=True)
            if notes_root is None and not claims:
                continue
            passage, anchor = note_passage(text, focus, item["start_line"])
            passages[item["id"]] = (text, passage)
            item["note_anchor"] = anchor
            _, item["note_end"] = passage.line_range(text, item["start_line"])
            if claims and notes_root is not None:
                item["note_conclusion"] = ConclusionPassage.select(passage.text, claims)
    results = current_note_chunks(notes_root, valid) if notes_root is not None else valid
    for result in results:
        text = result["snippet"]
        origin = result["start_line"]
        text, passage = passages[result["id"]] if result["id"] in passages else (text, focus.select(text))
        result.pop("note_anchor", None)
        result.pop("note_end", None)
        section = result.pop("note_section", {})
        if section:
            result["note_references"] = tuple(section.pop("note_references"))
        result["provenance"] = {
            **section,
            "chunk_start_line": origin,
            "chunk_end_line": result["end_line"],
            "truncated": bool(result.pop("line_hash", None)) or passage.start > 0 or passage.end < len(text),
        }
        result["start_line"], result["end_line"] = passage.line_range(text, origin)
        result["snippet"] = passage.text
    return results


class FileIndexStore:
    """文件索引、chunks 双轨检索与 embedding 缓存。"""

    def __init__(
        self, conn: MemoryConnectionManager, notes_root: Path | None = None, docs_root: Path | None = None,
    ) -> None:
        self._conn = conn
        self._notes_root = notes_root
        self._docs_root = docs_root

    # ------------------------------------------------------------------
    # 文件索引 CRUD
    # ------------------------------------------------------------------

    async def get_file(self, path: str) -> Optional[Dict[str, Any]]:
        async with self._conn.read_committed() as db:
            rows = await db.execute_fetchall(
                "SELECT f.*, CASE WHEN n.parser=? THEN n.revision END AS link_revision FROM files f "
                "LEFT JOIN note_link_files n ON n.path=f.path WHERE f.path=?", (NOTE_REFERENCE_VERSION, path),
            )
        row = next(iter(rows), None)
        return dict(row) if row is not None else None

    async def upsert_file(self, path: str, hash_val: str, mtime_ns: int, size: int) -> None:
        db = await self._conn.get_db()
        async with self._conn.tx(db):
            await db.execute(
                _UPSERT_FILE,
                (path, hash_val, mtime_ns, size, None, None),
            )

    async def mark_file_stale(self, path: str) -> None:
        """上次成功快照留在库内，重新核对原件前不进入候选。"""
        db = await self._conn.get_db()
        async with self._conn.tx(db):
            await db.execute("UPDATE files SET stale=1 WHERE path=? AND stale=0", (path,))

    async def refresh_file(self, path: str, revision: str, source: FileSignature) -> None:
        """只在正文修订依旧一致时确认原件，不更新分块、引用与向量。"""
        db = await self._conn.get_db()
        async with self._conn.tx(db):
            await db.execute(
                "UPDATE files SET mtime_ns=?,size=?,source_identity=?,stale=0 WHERE path=? AND hash=?",
                (source.mtime_ns, source.size, source.identity, path, revision),
            )

    async def delete_file(self, path: str) -> None:
        """删除文件记录及其所有 chunks。"""
        db = await self._conn.get_db()
        async with self._conn.tx(db):
            await self._delete_chunks(db, path)
            await db.execute("DELETE FROM files WHERE path=?", (path,))

    async def list_files(self) -> list[Dict[str, Any]]:
        async with self._conn.read_committed() as db:
            rows = await db.execute_fetchall("SELECT path, hash, mtime_ns, size, stale FROM files ORDER BY path")
        return [dict(row) for row in rows]

    async def list_chunk_counts(self) -> Dict[str, int]:
        """返回每个已索引文件的 chunk 数量（path → count）。"""
        async with self._conn.read_committed() as db:
            rows = await db.execute_fetchall("SELECT path, COUNT(*) AS c FROM chunks GROUP BY path")
        return {str(row["path"]): int(row["c"]) for row in rows}

    # ------------------------------------------------------------------
    # Chunks CRUD
    # ------------------------------------------------------------------

    async def upsert_chunks(self, chunks: list[Dict[str, Any]]) -> int:
        """批量写入分块，返回写入数量。"""
        if not chunks:
            return 0
        tokenized = await asyncio.to_thread(lambda: [tokenize_for_index(ch["text"]) for ch in chunks])
        db = await self._conn.get_db()
        async with self._conn.tx(db):
            await self._write_chunks(db, chunks, tokenized)
        return len(chunks)

    async def replace_file_index(
        self, path: str, hash_val: str, mtime_ns: int, size: int, chunks: list[Dict[str, Any]],
        links: list[NoteCitation] | None = None,
        *, chunk_profile: str | None = None, check_source: Callable[[], FileSignature] | None = None,
    ) -> int:
        """在一个事务内替换文件及其分块，失败或取消时恢复旧索引。"""
        if any(ch["path"] != path for ch in chunks):
            raise ValueError("分块路径必须与文件路径一致")
        tokenized = await asyncio.to_thread(lambda: [tokenize_for_index(ch["text"]) for ch in chunks])
        db = await self._conn.get_db()
        async with self._conn.tx(db):
            await self._delete_chunks(db, path)
            await self._write_chunks(db, chunks, tokenized)
            if links is not None:
                await replace_note_links(db, path, hash_val, links)
            source = await asyncio.to_thread(check_source) if check_source else None
            await db.execute(
                _UPSERT_FILE, (path, hash_val, mtime_ns, size, chunk_profile, source.identity if source else None),
            )
        return len(chunks)

    async def _write_chunks(
        self, db: aiosqlite.Connection, chunks: list[Dict[str, Any]], tokenized: list[str],
    ) -> None:
        """在调用方事务内写入分块及启用的检索索引。"""
        # 缓存读取与分块替换同在写事务内，避免重建期间带回旧快照，也省去向量的解包和再打包。
        cached = await self._cached_blobs(db, [ch["hash"] for ch in chunks if "embedding" not in ch])
        for ch, fts_text in zip(chunks, tokenized, strict=True):
            blob = ch.get("embedding", cached.get(ch["hash"]))
            if ch.get("embedding"):
                await self._conn.vectors.check_input(db, unpack_embedding(ch["embedding"]))
            await db.execute(
                "INSERT OR REPLACE INTO chunks(id, path, start_line, end_line, hash, text, embedding, updated_ns, line_hash) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (ch["id"], ch["path"], ch["start_line"], ch["end_line"],
                 ch["hash"], ch["text"], blob, ch["updated_ns"], ch.get("line_hash")),
            )
            await self._conn.vec_upsert_chunk(db, ch["id"], blob)
            if self._conn.chunks_fts_available:
                await db.execute("DELETE FROM chunks_fts WHERE id=?", (ch["id"],))
                await db.execute(
                    "INSERT INTO chunks_fts(id, path, start_line, end_line, text) VALUES(?,?,?,?,?)",
                    (ch["id"], ch["path"], ch["start_line"], ch["end_line"], fts_text),
                )

    async def _delete_chunks(self, db: aiosqlite.Connection, path: str) -> int:
        """在调用方事务内移除文件的所有分块与检索条目。"""
        await self._conn.vec_delete_chunks_by_path(db, path)
        if self._conn.chunks_fts_available:
            await db.execute("DELETE FROM chunks_fts WHERE path=?", (path,))
        cursor = await db.execute("DELETE FROM chunks WHERE path=?", (path,))
        return cursor.rowcount or 0

    async def delete_chunks_by_path(self, path: str) -> int:
        db = await self._conn.get_db()
        async with self._conn.tx(db):
            return await self._delete_chunks(db, path)

    async def search_chunks_vector(
        self,
        query_vec: list[float],
        limit: int = 10,
        min_score: float = 0.3,
        *,
        query: str | LexicalQuery = "",
        exclude_note_dirs: tuple[str, ...] = (),
    ) -> list[Dict[str, Any]]:
        """在 chunks 表中执行向量搜索：优先 sqlite-vec 索引，降级分批全表扫描。"""
        await self._conn.get_db()
        if not query_vec or not self._conn.vectors.accepts(query_vec):
            return []
        if self._conn.vec_available and self._conn.vec_dims == len(query_vec):
            try:
                results = await self._search_chunks_vector_vec(query_vec, limit, min_score, exclude_note_dirs)
                hits = await asyncio.to_thread(_passages, results, query, self._notes_root, self._docs_root)
                return hits if self._conn.vectors.accepts(query_vec) else []
            except Exception as exc:
                log(f"chunks vec 检索失败，降级全表扫描: {exc}", "WARNING")

        batch_size: int = get_memory_config_value("vector_search_batch_size", 500)

        # keyset 分页顺序扫描（与记忆向量搜索同约定：避免深页 OFFSET O(n²) IO）
        merged: list[Dict[str, Any]] = []
        last_id = ""
        while True:
            rows, last_id = await self._fetch_chunks_vector_batch(last_id, batch_size, exclude_note_dirs)
            if not rows:
                break
            scored = await asyncio.to_thread(
                self._score_chunks_vector_rows, rows, query_vec, min_score, limit,
            )
            merged.extend(scored)
            if len(rows) < batch_size:
                break
            if len(merged) > limit * 4:
                merged.sort(key=lambda x: x["score"], reverse=True)
                merged = merged[:limit]

        merged.sort(key=lambda x: x["score"], reverse=True)
        hits = await asyncio.to_thread(_passages, merged[:limit], query, self._notes_root, self._docs_root)
        return hits if self._conn.vectors.accepts(query_vec) else []

    async def _fetch_chunks_vector_batch(
        self, last_id: str, batch_size: int, exclude_note_dirs: tuple[str, ...],
    ) -> tuple[list[Any], str]:
        """按 id 游标取一批带向量的 chunks（keyset 分页），返回 (行, 新游标)。"""
        path_filter, params = _note_path_filter(exclude_note_dirs)
        async with self._conn.read_committed() as db:
            rows = list(await db.execute_fetchall(
                f"SELECT {_CHUNK_FIELDS}, c.embedding FROM chunks c {_CURRENT_INDEX}"
                f" AND c.embedding IS NOT NULL AND c.id > ?{path_filter} ORDER BY c.id LIMIT ?",
                (last_id, *params, batch_size),
            ))
        new_last = str(rows[-1]["id"]) if rows else last_id
        return rows, new_last

    @staticmethod
    def _score_chunks_vector_rows(
        rows: list[Any],
        query_vec: list[float],
        min_score: float,
        limit: int,
    ) -> list[Dict[str, Any]]:
        """对一批 chunk 行计算余弦相似度（纯 CPU，供 to_thread 调用）。"""
        ranked = rank_embedding_blobs(query_vec, [row["embedding"] for row in rows],
                                      limit=limit, min_score=min_score)
        return [_chunk_hit(rows[index], score) for index, score in ranked]

    async def _search_chunks_vector_vec(
        self,
        query_vec: list[float],
        limit: int,
        min_score: float,
        exclude_note_dirs: tuple[str, ...],
    ) -> list[Dict[str, Any]]:
        """基于 sqlite-vec 的 chunks 精确 KNN 检索。"""
        path_filter, params = _note_path_filter(exclude_note_dirs)
        async with self._conn.read_committed() as db:
            # 常规 KNN 不构造全库 ID 集，失效文件在截取最近邻前排除。
            candidates = ""
            if path_filter or await db.execute_fetchall("SELECT 1 FROM files WHERE stale=1 LIMIT 1"):
                candidates = (f" AND chunk_id IN (SELECT c.id FROM chunks c {_CURRENT_INDEX}"
                              f" AND c.embedding IS NOT NULL{path_filter})")
            vec_rows = list(await db.execute_fetchall(
                "SELECT chunk_id, distance FROM chunks_vec "
                f"WHERE embedding MATCH ? AND k = ?{candidates} ORDER BY distance",
                (pack_embedding(query_vec), max(1, limit), *params),
            ))
            if not vec_rows:
                return []
            ids = [str(r["chunk_id"]) for r in vec_rows]
            placeholders = ",".join("?" for _ in ids)
            rows = await db.execute_fetchall(
                f"SELECT {_CHUNK_FIELDS} FROM chunks c {_CURRENT_INDEX} AND c.id IN ({placeholders}){path_filter}",
                (*ids, *params),
            )
        chunk_rows = {str(row["id"]): row for row in rows}

        scored: list[Dict[str, Any]] = []
        for r in vec_rows:
            score = 1.0 - float(r["distance"])
            if score < min_score:
                continue
            row = chunk_rows.get(str(r["chunk_id"]))
            if row is None:
                continue
            scored.append(_chunk_hit(row, score))
        scored.sort(key=lambda x: x["score"], reverse=True)
        return scored[:limit]

    async def search_tagged_sections(self, query: LexicalQuery, tags: TagQuery, limit: int,
                                     excluded: tuple[str, ...]) -> list[Dict[str, Any]]:
        if self._notes_root is None or not (tags.all_of or tags.any_of):
            return []
        async with self._conn.read_committed() as db:
            rows = await tagged_sections(db, tags, excluded, min(64, limit * 2))
        return await asyncio.to_thread(section_passages, self._notes_root, rows, query) if rows else []

    async def search_chunks_fts(
        self, query: str | LexicalQuery, limit: int = 10, *, exclude_note_dirs: tuple[str, ...] = (),
    ) -> list[Dict[str, Any]]:
        """在 chunks_fts 中执行全文搜索。"""
        query = LexicalQuery.prepare(query)
        if not self._conn.chunks_fts_available:
            return await self._search_chunks_like(query, limit, exclude_note_dirs)
        path_filter, params = _note_path_filter(exclude_note_dirs)
        try:
            async with self._conn.read_committed() as db:
                rows = await query.rows(
                    db, f"SELECT {_CHUNK_FIELDS}, rank FROM chunks_fts f JOIN chunks c ON c.id=f.id"
                    f" {_FILE_JOIN} WHERE chunks_fts MATCH ? AND IFNULL(i.stale,0)=0{path_filter} ORDER BY rank LIMIT ?",
                    params, limit, column="text",
                )
            return await asyncio.to_thread(_passages, [
                _chunk_hit(r, abs(r["rank"]) / (1.0 + abs(r["rank"]))) for r in rows
            ], query, self._notes_root, self._docs_root)
        except Exception as exc:
            log(f"文件全文检索失败，降级文本匹配: {exc}", "DEBUG", tag="记忆")
            return await self._search_chunks_like(query, limit, exclude_note_dirs)

    async def _search_chunks_like(
        self, query: LexicalQuery, limit: int, exclude_note_dirs: tuple[str, ...],
    ) -> list[Dict[str, Any]]:
        keywords = extract_like_keywords(query.raw)
        if not keywords:
            return []
        conditions = " OR ".join(r"text LIKE ? ESCAPE '\'" for _ in keywords)
        patterns = [f"%{escape_like(kw)}%" for kw in keywords]
        path_filter, params = _note_path_filter(exclude_note_dirs)
        async with self._conn.read_committed() as db:
            rows = await db.execute_fetchall(
                f"SELECT {_CHUNK_FIELDS} FROM chunks c {_CURRENT_INDEX} AND ({conditions}){path_filter} LIMIT ?",
                (*patterns, *params, limit),
            )
        return await asyncio.to_thread(_passages, [_chunk_hit(r, 0.5) for r in rows], query, self._notes_root, self._docs_root)

    async def get_index_status(self) -> Dict[str, Any]:
        """返回文件索引的统计信息。"""
        async with self._conn.read_committed() as db:
            (row,) = await db.execute_fetchall("""
                SELECT (SELECT COUNT(*) FROM files) AS files,
                       (SELECT COUNT(*) FROM files WHERE stale=1) AS stale_files,
                       (SELECT COUNT(*) FROM chunks) AS chunks,
                       (SELECT COUNT(*) FROM chunks WHERE embedding IS NOT NULL) AS chunks_with_embedding,
                       (SELECT COUNT(*) FROM memories) AS memories,
                       (SELECT COUNT(*) FROM embedding_cache) AS embedding_cache
            """)
        counts = dict(row)
        if not counts["stale_files"]:
            del counts["stale_files"]
        return {
            **counts,
            "fts_available": self._conn.fts_available,
            "chunks_fts_available": self._conn.chunks_fts_available,
        }

    # ------------------------------------------------------------------
    # Embedding 缓存
    # ------------------------------------------------------------------

    async def get_cached_embedding(self, text_hash: str) -> Optional[list[float]]:
        return (await self.get_cached_embeddings([text_hash])).get(text_hash)

    async def get_cached_embeddings(self, text_hashes: list[str]) -> dict[str, list[float]]:
        """按去重后的内容哈希分批读取缓存，限制 SQLite 绑定参数数量。"""
        if not text_hashes:
            return {}
        async with self._conn.read_committed() as db:
            cached = await self._cached_blobs(db, text_hashes)
        return {key: unpack_embedding(blob) for key, blob in cached.items()}

    async def _cached_blobs(self, db: aiosqlite.Connection, text_hashes: list[str]) -> dict[str, bytes]:
        if not text_hashes or not self._conn.vectors.usable:
            return {}
        hashes = list(dict.fromkeys(text_hashes))
        found: dict[str, bytes] = {}
        for start in range(0, len(hashes), 500):
            batch = hashes[start:start + 500]
            placeholders = ",".join("?" for _ in batch)
            cursor = await db.execute(
                f"SELECT hash, embedding FROM embedding_cache WHERE hash IN ({placeholders})", batch,
            )
            found.update({row["hash"]: row["embedding"] for row in await cursor.fetchall() if row["embedding"]})
        return found if self._conn.vectors.usable else {}

    async def put_cached_embedding(self, text_hash: str, vec: list[float]) -> None:
        db = await self._conn.get_db()
        blob = pack_embedding(vec)
        now_ns = int(time.time() * 1e9)
        async with self._conn.tx(db):
            await self._conn.vectors.check_input(db, vec)
            await db.execute(
                "INSERT OR REPLACE INTO embedding_cache(hash, embedding, dims, updated_ns) VALUES(?,?,?,?)",
                (text_hash, blob, len(vec), now_ns),
            )

    async def clean_embedding_cache(self) -> int:
        """清理不再被 chunks 引用的过期 embedding 缓存。"""
        db = await self._conn.get_db()
        async with self._conn.tx(db):
            cursor = await db.execute(
                "DELETE FROM embedding_cache WHERE hash NOT IN "
                "(SELECT DISTINCT hash FROM chunks WHERE hash IS NOT NULL)"
            )
        cleaned = cursor.rowcount or 0
        if cleaned:
            log(f"🗑️ 清理 embedding 缓存: {cleaned} 条", tag="思维")
        return cleaned
