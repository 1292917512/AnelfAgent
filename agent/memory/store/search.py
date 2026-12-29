"""记忆搜索管线：FTS5 / 向量 / 混合评分 / 标签关联 / 双轨统一搜索。

语义评分 (Vector + FTS + TagMatch) × 衰减评分 (Recency + Frequency + Importance)。
向量检索优先 sqlite-vec 精确 KNN，标签在限量前过滤；不可用时 keyset 分页批量评分。
FTS 不可用或异常时回退 LIKE（ESCAPE 转义）。chunks 侧检索委托 FileIndexStore。
连接由 MemoryConnectionManager 提供，本模块不自建连接。

模型可见：软标签任一命中可参与评分，硬过滤限定范围；标签目录可按 ID 续页。
Token 影响：不增加调用或召回结果预算，目录分页附短游标与总数。
缓存影响：只影响动态召回，不改稳定前缀。
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable, Iterable
from datetime import date
from itertools import chain
from sqlite3 import Row
from typing import Any, Dict, Optional

from core.log import log
from core.sqlite_utils import escape_like

from ..event_time import matches_event_day
from ..memory_types import MemoryEntry, MemorySearchResult, MemoryType
from ..memory_utils import pack_embedding, rank_embedding_blobs
from ..passages import PassageQuery
from ..provenance import visible_captures
from ..tag_query import TagQuery
from ._shared import (
    ACTIVITY_DAY_SQL,
    CONTENT_KEY_SQL,
    MEM_COLUMNS,
    MEM_COLUMNS_NO_EMB,
    compute_effective_score,
    decay_half_life_hours,
    entry_projection_payload,
    extract_like_keywords,
    file_temporal_decay,
    frequency_boost,
    get_memory_config_value,
    idf_tag_score,
    memory_query_source,
    projection_content_hash,
    row_to_entry,
    temporal_weight,
    time_decay,
    tombstone_disclosure,
)
from .connection import MemoryConnectionManager, fetch_count
from .file_index import FileIndexStore
from .fts import LexicalQuery
from .ranking import AutoRecall, Relevance
from .tag_intel import TagIntelligence

# 仅查询方知道向量预算。存储层提供已命中的原文，并复用同一批候选参与混排。
PendingVector = Callable[[Iterable[str]], Awaitable[list[float] | None]]
_MemoryText = tuple[list[tuple[MemoryEntry, float]], set[int]]
_MEMORY_POOL_FACTOR = 5


def _memory_hits(rows: list[tuple[MemoryEntry, float]], query: str) -> list[MemorySearchResult]:
    """仅长正文需要定位命中位置，同批次共用分词和匹配器。"""
    focus = PassageQuery.from_text(query) if any(len(entry.content) > 300 for entry, _ in rows) else None
    return [MemorySearchResult.from_entry(entry, score, focus=focus) for entry, score in rows]


# 混合评分权重：动态配置（core.config 注册表），默认值见文件底部注册
def _w(name: str, default: float) -> float:
    try:
        from core.config import get_config_float

        return get_config_float(name, default)
    except Exception:
        return default


def _archived_row_dict(row: Any) -> Dict[str, Any]:
    """归档表行 → 统一字典（按列名访问；embedding_blob 列忽略）。"""
    tags: list[str] = []
    try:
        parsed = json.loads(row["tags_json"]) if row["tags_json"] else []
        tags = [str(t) for t in parsed]
    except (ValueError, TypeError):
        pass
    from ..provenance import recall_provenance
    from ._shared import parse_metadata_json

    metadata = parse_metadata_json(row["metadata_json"])
    return {
        "id": int(row["id"]),
        "type": str(row["type"]),
        "content": str(row["content"]),
        "tags": tags,
        "importance": float(row["importance"]),
        "archived_at": int(row["archived_at_ns"]) / 1e9,
        "reason": str(row["archive_reason"] or ""),
        "provenance": recall_provenance(metadata, source=str(row["source"] or "")),
        "timestamp": int(row["ts_ns"]) / 1e9,
        "sensitivity": str(metadata.get("sensitivity", "normal")),
    }


class SearchEngine:
    """memories 表多路检索与 memories + chunks 双轨统一搜索。"""

    def __init__(self, conn: MemoryConnectionManager, file_index: FileIndexStore) -> None:
        self._conn = conn
        self._file_index = file_index
        self._tag_intel = TagIntelligence(conn)

    # ------------------------------------------------------------------
    # 标签索引
    # ------------------------------------------------------------------

    async def list_tags(self, *, fresh: bool = False) -> Dict[str, int]:
        """聚合所有活跃标签及其出现次数（importance=0 的已合并条目不计）。"""
        df, _ = await self._tag_intel.tag_stats(fresh=fresh)
        return dict(df)

    async def get_tag_df(self) -> tuple[Dict[str, int], int]:
        """标签文档频率 + 活跃记忆总数（IDF 评分用；TagIntelligence TTL 缓存）。"""
        return await self._tag_intel.tag_stats()

    async def cooccurring_tags(
        self,
        seed_tags: list[str],
        *,
        limit: int = 3,
    ) -> list[tuple[str, float]]:
        """共现联想：与种子标签同现过的其他关联标签（共现次数×IDF 降序）。"""
        return await self._tag_intel.cooccurring_tags(seed_tags, limit=limit)

    async def extract_query_mentions(self, query: str, *, limit: int = 3) -> list[str]:
        """从查询文本识别已知实体/话题提及，返回对应标签。"""
        return await self._tag_intel.extract_mentions(query, limit=limit)

    async def tag_merge_candidates(self, *, limit: int = 20) -> list[Dict[str, Any]]:
        """标签归并候选（豁免过滤 + 签名下发；候选生产归 TagIntelligence）。"""
        if limit <= 0:
            return []
        raw = await self._tag_intel.merge_candidates(limit=None)
        from .tag_curation import curate_candidates

        return await curate_candidates(raw, self._conn, limit=limit)

    async def search_by_tags(
        self,
        tags: list[str],
        limit: int = 20,
    ) -> list[MemoryEntry]:
        """按标签交集筛选记忆（返回包含所有指定标签的记忆）。

        使用 json_each 精确匹配标签值，避免 LIKE '%"tag"%' 的子串误命中
        （如标签 "art" 误匹配 "article"）。
        """
        if not tags:
            return []
        db = await self._conn.get_db()
        conditions = " AND ".join("EXISTS (SELECT 1 FROM json_each(memories.tags_json) WHERE value = ?)" for _ in tags)
        params: list[Any] = list(tags)
        params.append(limit)
        cursor = await db.execute(
            f"SELECT {MEM_COLUMNS} FROM memories WHERE importance > 0 AND {conditions} ORDER BY ts_ns DESC LIMIT ?",
            params,
        )
        rows = await cursor.fetchall()
        return [row_to_entry(r) for r in rows]

    async def event_candidates(self, start: date, end: date, query_vec: list[float] | None,
                               limit: int) -> list[MemorySearchResult]:
        """按发生日索引限量取原件，用本轮已有的向量在窗口内部比较。"""
        db = await self._conn.get_db()
        if query_vec and not self._conn.vectors.accepts(query_vec):
            query_vec = None
        columns = MEM_COLUMNS if query_vec else MEM_COLUMNS_NO_EMB
        cursor = await db.execute(f"""SELECT {columns}, {ACTIVITY_DAY_SQL} AS event_day
            FROM memories WHERE importance>0 AND ({ACTIVITY_DAY_SQL}) BETWEEN ? AND ?
            AND date(event_day,'+0 days')=event_day
            AND coalesce(json_extract(metadata_json,'$.sensitivity'),'normal')='normal'
            AND json_extract(metadata_json,'$.merged_into') IS NULL
            ORDER BY event_day DESC,id DESC LIMIT ?""", (start.isoformat(), end.isoformat(), limit))
        rows = list(await cursor.fetchall())
        scores: dict[int, float] = {}
        if query_vec and self._conn.vectors.accepts(query_vec):
            scores = dict(rank_embedding_blobs(query_vec, [r["embedding_blob"] for r in rows],
                                               limit=limit, min_score=0.0))
        return [MemorySearchResult.from_entry(row_to_entry(row, with_embedding=False), scores.get(i, 0.0))
                for i, row in enumerate(rows)]

    async def list_tag_page(
        self, tag: str, *, before_id: int = 0, limit: int = 20, include_archived: bool = False,
        activity_dates: tuple[date, date] | None = None,
    ) -> tuple[list[MemoryEntry], int, int | None]:
        """按 ID 倒序浏览精确标签或已知发生日，返回条目、当前总数与续页游标。

        游标不依赖页前条目是否仍带原标签，适合边浏览边改标；新写入从首页查看。
        总数和页面在写锁内读取，不观察同连接事务的中间状态。
        """
        if before_id < 0 or not 1 <= limit <= 200:
            raise ValueError("标签分页游标不能为负数，页大小须在 1-200 之间")
        if include_archived and not tag:
            raise ValueError("穿透归档须指定 tag")
        db = await self._conn.get_db()
        source = memory_query_source(include_archived=include_archived)
        columns = MEM_COLUMNS_NO_EMB + (", archived_at_ns, archive_reason" if include_archived else "")
        conditions = ["importance>0"]
        params: list[str | int] = []
        if tag or activity_dates is None:
            conditions.append("EXISTS (SELECT 1 FROM json_each(items.tags_json) WHERE value=?)")
            params.append(tag)
        if activity_dates:
            start, end = activity_dates
            if start > end:
                raise ValueError("发生日范围的起日不能晚于止日")
            source = f"(SELECT *, {ACTIVITY_DAY_SQL} AS event_day FROM {source})"
            conditions.append("event_day BETWEEN ? AND ? AND date(event_day, '+0 days') = event_day")
            params.extend((start.isoformat(), end.isoformat()))
        predicate = " AND ".join(conditions)
        cursor_sql = " AND id<?" if before_id else ""
        async with self._conn.write_lock:
            total = await fetch_count(db, f"SELECT COUNT(*) FROM {source} AS items WHERE {predicate}", params)
            if before_id:
                params.append(before_id)
            rows = list(await (await db.execute(
                f"SELECT {columns} FROM {source} AS items WHERE {predicate}{cursor_sql} ORDER BY id DESC LIMIT ?",
                (*params, limit + 1),
            )).fetchall())
        entries = [row_to_entry(row, with_embedding=False) for row in rows[:limit]]
        next_id = entries[-1].id if len(rows) > limit else None
        return entries, total, next_id

    async def _soft_tag_candidates(
        self, tags: list[str], *, limit: int, tag_query: TagQuery, exclude_ids: set[int] | None = None,
    ) -> list[MemoryEntry]:
        """精确软标签任一命中入池，按 IDF 匹配强度限量；硬过滤先行。"""
        if not tags or limit <= 0:
            return []
        tags = list(dict.fromkeys(tags))
        db = await self._conn.get_db()
        placeholders = ",".join("?" for _ in tags)
        hard_sql, hard_params = tag_query.sql()
        excluded = sorted(exclude_ids or ())
        exclude_sql = " AND id NOT IN (" + ",".join("?" for _ in excluded) + ")" if excluded else ""
        rank_sql = ""
        rank_params: list[Any] = []
        if len(tags) > 1:
            tag_df, total_docs = await self.get_tag_df()
            terms = []
            for tag in tags:
                terms.append("CASE WHEN EXISTS (SELECT 1 FROM json_each(memories.tags_json) WHERE value=?) THEN ? ELSE 0 END")
                rank_params.extend((tag, idf_tag_score(tags, [tag], tag_df, total_docs)))
            rank_sql = "(" + " + ".join(terms) + ") DESC, "
        rows = await (await db.execute(
            f"SELECT {MEM_COLUMNS_NO_EMB} FROM memories WHERE importance>0 AND ({hard_sql}) "
            f"AND EXISTS (SELECT 1 FROM json_each(memories.tags_json) WHERE value IN ({placeholders})) "
            f"{exclude_sql} "
            f"ORDER BY {rank_sql}ts_ns DESC, id DESC LIMIT ?",
            (*hard_params, *tags, *excluded, *rank_params, limit),
        )).fetchall()
        return [row_to_entry(row, with_embedding=False) for row in rows]

    async def search_associative(
        self,
        tags: list[str],
        *,
        exclude_ids: Optional[set[int]] = None,
        limit: int = 5,
    ) -> list[tuple[MemoryEntry, float]]:
        """关联检索：查找与给定标签集合有任一交集的记忆（标签网络的一跳扩展）。

        匹配口径与 search_by_tags 一致（json_each 精确匹配，不用 LIKE）。
        评分 = IDF 加权标签命中 × 0.6 + 有效分 × 0.4——稀有标签命中的关联
        强度显著高于全局高频标签（如当前用户 user: 标签）。
        Returns: [(entry, score)] 按分数降序。
        """
        if not tags or limit <= 0:
            return []
        entries = await self._soft_tag_candidates(
            tags, limit=200, tag_query=TagQuery(), exclude_ids=exclude_ids,
        )
        tag_df, total_docs = await self.get_tag_df()
        now = time.time()
        scored: list[tuple[MemoryEntry, float]] = []
        for entry in entries:
            if entry.id is None:
                continue
            tag_score = idf_tag_score(tags, entry.tags, tag_df, total_docs)
            if tag_score == 0:
                continue
            score = tag_score * 0.6 + compute_effective_score(entry, now) * 0.4
            scored.append((entry, score))
        scored.sort(key=lambda x: x[1], reverse=True)
        return scored[:limit]

    # ------------------------------------------------------------------
    # FTS5 全文检索
    # ------------------------------------------------------------------

    async def search_fts(
        self, query: str | LexicalQuery, limit: int = 10, *, tag_query: TagQuery | None = None,
        pending_vectors: set[int] | None = None,
    ) -> list[tuple[MemoryEntry, float]]:
        """提供 pending_vectors 时只记录尚待向量回填的 ID，省去候选的向量读取与解包。"""
        lexical = LexicalQuery.prepare(query)
        db = await self._conn.get_db()
        if not self._conn.fts_available:
            return await self._search_like(lexical.raw, limit, tag_query=tag_query, with_embedding=pending_vectors is None)

        try:
            tag_sql, tag_params = (tag_query or TagQuery()).sql("m.tags_json")
            columns = MEM_COLUMNS if pending_vectors is None else MEM_COLUMNS_NO_EMB
            fts_select = ", ".join(f"m.{c.strip()}" for c in columns.split(","))
            if pending_vectors is not None:
                fts_select += ", m.embedding_blob IS NULL AS pending"
            rows = await lexical.rows(
                db, f"""
                SELECT {fts_select}, rank
                FROM memories_fts f
                JOIN memories m ON m.id = f.rowid
                WHERE memories_fts MATCH ? AND m.importance > 0 AND ({tag_sql})
                ORDER BY rank
                LIMIT ?
                """,
                tag_params, limit, column="content",
            )
            results: list[tuple[MemoryEntry, float]] = []
            for row in rows:
                entry = row_to_entry(row, with_embedding=pending_vectors is None)
                if pending_vectors is not None and row["pending"]:
                    pending_vectors.add(int(row["id"]))
                # FTS5 rank 为负值且越小（越负）匹配越好；
                # 映射为 |rank|/(1+|rank|) 保持单调递增、有界 0~1
                magnitude = abs(row["rank"])
                score = magnitude / (1.0 + magnitude)
                results.append((entry, score))
            return results
        except Exception as exc:
            log(f"FTS 搜索异常，回退 LIKE: {exc}", "DEBUG")
            return await self._search_like(lexical.raw, limit, tag_query=tag_query, with_embedding=pending_vectors is None)

    async def _search_like(
        self, query: str, limit: int, *, tag_query: TagQuery | None = None, with_embedding: bool = True,
    ) -> list[tuple[MemoryEntry, float]]:
        """LIKE 回退搜索：将查询拆成关键词段，用 OR 匹配。"""
        db = await self._conn.get_db()
        keywords = extract_like_keywords(query)
        if not keywords:
            return []
        conditions = " OR ".join(r"content LIKE ? ESCAPE '\'" for _ in keywords)
        params: list[Any] = [f"%{escape_like(kw)}%" for kw in keywords]
        tag_sql, tag_params = (tag_query or TagQuery()).sql()
        params.extend([*tag_params, limit])
        columns = MEM_COLUMNS if with_embedding else MEM_COLUMNS_NO_EMB
        cursor = await db.execute(
            f"SELECT {columns} FROM memories WHERE importance > 0 AND ({conditions}) AND ({tag_sql}) "
            "ORDER BY ts_ns DESC LIMIT ?",
            params,
        )
        rows = await cursor.fetchall()
        return [(row_to_entry(r, with_embedding=with_embedding), 0.5) for r in rows]

    # ------------------------------------------------------------------
    # 向量相似度搜索（keyset 分页分批扫描）
    # ------------------------------------------------------------------

    async def search_vector(
        self,
        query_vec: list[float],
        limit: int = 10,
        min_score: float = 0.3,
        *,
        tag_query: TagQuery | None = None,
        with_embedding: bool = True,
    ) -> list[tuple[MemoryEntry, float]]:
        """向量搜索：标签预过滤后的精确 KNN，不可用时分批精确扫描。"""
        if limit <= 0 or not query_vec:
            return []
        await self._conn.get_db()
        if not self._conn.vectors.accepts(query_vec):
            return []
        if self._conn.vec_available and self._conn.vec_dims == len(query_vec):
            try:
                indexed = await self._search_vector_vec(
                    query_vec, limit, min_score, tag_query=tag_query, with_embedding=with_embedding,
                )
                return indexed if self._conn.vectors.accepts(query_vec) else []
            except Exception as exc:
                log(f"vec 检索失败，降级全表扫描: {exc}", "WARNING")

        batch_size: int = get_memory_config_value("vector_search_batch_size", 500)

        # keyset 分页（id 游标）顺序扫描：避免 LIMIT/OFFSET 深页 O(n²) IO；
        # 共享连接上并发 gather 实际串行，顺序循环语义更真实且更省连接占用
        merged: list[tuple[Row, float]] = []
        last_id = 0
        while True:
            rows, last_id = await self._fetch_vector_batch(last_id, batch_size, tag_query=tag_query)
            if not rows:
                break
            ranked = await asyncio.to_thread(
                rank_embedding_blobs, query_vec, [row["embedding_blob"] for row in rows],
                limit=limit, min_score=min_score,
            )
            merged.extend((rows[index], score) for index, score in ranked)
            merged.sort(key=lambda x: x[1], reverse=True)
            del merged[limit:]
            if len(rows) < batch_size:
                break

        if not self._conn.vectors.accepts(query_vec):
            return []
        return [(row_to_entry(row, with_embedding=with_embedding), score) for row, score in merged]

    async def _fetch_vector_batch(
        self,
        last_id: int,
        batch_size: int,
        *,
        tag_query: TagQuery | None = None,
    ) -> tuple[list[Row], int]:
        """按 id 游标取一批带向量的记忆（keyset 分页），返回 (行, 新游标)。"""
        db = await self._conn.get_db()
        tag_sql, tag_params = (tag_query or TagQuery()).sql()
        cursor = await db.execute(
            f"SELECT {MEM_COLUMNS} FROM memories WHERE embedding_blob IS NOT NULL "
            f"AND importance > 0 AND id > ? AND ({tag_sql}) ORDER BY id LIMIT ?",
            (last_id, *tag_params, batch_size),
        )
        rows = list(await cursor.fetchall())
        new_last = int(rows[-1]["id"]) if rows else last_id
        return rows, new_last

    async def _search_vector_vec(
        self,
        query_vec: list[float],
        limit: int,
        min_score: float,
        *,
        tag_query: TagQuery | None = None,
        with_embedding: bool = True,
    ) -> list[tuple[MemoryEntry, float]]:
        """通过 rowid 子查询预过滤，再由 vec0 求精确 top-k，稀有标签不欠召回。"""
        db = await self._conn.get_db()
        tag_sql, tag_params = (tag_query or TagQuery()).sql()
        cursor = await db.execute(
            "SELECT rowid, distance FROM memories_vec WHERE embedding MATCH ? AND k = ? "
            "AND rowid IN (SELECT id FROM memories WHERE importance > 0 "
            f"AND embedding_blob IS NOT NULL AND ({tag_sql})) ORDER BY distance",
            (pack_embedding(query_vec), limit, *tag_params),
        )
        vec_rows = await cursor.fetchall()
        if not vec_rows:
            return []

        scores = [(int(row["rowid"]), 1.0 - float(row["distance"])) for row in vec_rows]
        ids = [mid for mid, score in scores if score >= min_score]
        if not ids:
            return []
        columns = MEM_COLUMNS if with_embedding else MEM_COLUMNS_NO_EMB
        placeholders = ",".join("?" for _ in ids)
        cursor = await db.execute(
            f"SELECT {columns} FROM memories "
            f"WHERE importance > 0 AND embedding_blob IS NOT NULL AND id IN ({placeholders}) AND ({tag_sql})",
            [*ids, *tag_params],
        )
        entries = {int(row["id"]): row_to_entry(row, with_embedding=with_embedding) for row in await cursor.fetchall()}
        return [(entries[mid], score) for mid, score in scores if mid in entries]

    # ------------------------------------------------------------------
    # 混合搜索（两路并行评分管线）
    # ------------------------------------------------------------------

    async def search_hybrid(
        self,
        query: str | LexicalQuery,
        query_vec: Optional[list[float]] = None,
        query_tags: Optional[list[str]] = None,
        limit: int = 10,
        min_score: float = 0.1,
        require_tags: Optional[list[str]] = None,
        tag_query: TagQuery | None = None,
        *,
        evidence_candidates: list[MemorySearchResult] | None = None,
        with_embedding: bool = True,
        auto_recall: AutoRecall | None = None,
        preloaded: _MemoryText | None = None,
    ) -> list[tuple[MemoryEntry, float]]:
        """混合搜索：向量 + FTS 两路并行，取并集后统一评分。

        LIKE 全表扫描兜底由 search_fts 内部覆盖（FTS 不可用或异常时自动回退），
        不再作为独立一路重复执行（FTS 可用时 LIKE 与 FTS 命中高度重叠，
        却每次召回都付出一次全表扫描成本）。
        require_tags 为硬过滤：记忆必须包含全部指定标签才进入评分。
        """
        tag_query = tag_query or TagQuery(all_of=tuple(require_tags or ()))
        pool_size = limit * _MEMORY_POOL_FACTOR
        t0 = time.monotonic()

        async def _empty_vec() -> list[tuple[MemoryEntry, float]]:
            return []

        pending: set[int] | None = None if with_embedding else set()
        vec_coro = (
            self.search_vector(query_vec, limit=pool_size, min_score=0.05,
                               tag_query=tag_query, with_embedding=with_embedding)
            if query_vec else _empty_vec()
        )
        lexical = LexicalQuery.prepare(query)
        query = lexical.raw
        if preloaded is None:
            fts_coro = self.search_fts(lexical, limit=pool_size, tag_query=tag_query, pending_vectors=pending)
            vec_results, fts_results = await asyncio.gather(vec_coro, fts_coro)
        else:
            fts_results, pending = preloaded
            vec_results = await vec_coro

        # 运行指标：召回通道命中观测（进程内累计，memory_stats 工具查询）
        try:
            from .. import metrics

            metrics.incr("recall.requests")
            metrics.incr("recall.vec_hits", len(vec_results))
            metrics.incr("recall.fts_hits", len(fts_results))
            metrics.incr("recall.latency_ms_total", int((time.monotonic() - t0) * 1000))
            if not fts_results:
                metrics.incr("recall.fts_empty")
        except Exception:
            pass

        max_access = max((entry.access_count for entry, _ in fts_results + vec_results), default=0)
        candidates = {entry.id or 0: (entry, 0.0, score) for entry, score in fts_results}
        for entry, vector in vec_results:
            key = entry.id or 0
            memory, _, text = candidates.get(key, (entry, 0.0, 0.0))
            candidates[key] = memory, vector, text

        q_tags = query_tags or []
        # 标签候选通道：query_tags 非空时把任一软标签命中的记忆并入候选池，
        # 纯标签意图（文本/向量不命中）不再丢失结果
        if q_tags:
            tag_entries = await self._soft_tag_candidates(q_tags, limit=pool_size, tag_query=tag_query)
            if tag_entries:
                try:
                    from .. import metrics

                    metrics.incr("recall.tag_hits", len(tag_entries))
                except Exception:
                    pass
            for entry in tag_entries:
                candidates.setdefault(entry.id or 0, (entry, 0.0, 0.0))

        # 自动召回已单独读取同标签的近期背景，避免在检索通道重复扫描并将其当作正文命中。
        if tag_query.active and (auto_recall is None or not query):
            db = await self._conn.get_db()
            tag_sql, tag_params = tag_query.sql()
            columns = MEM_COLUMNS if with_embedding else MEM_COLUMNS_NO_EMB
            rows = await (
                await db.execute(
                    f"SELECT {columns} FROM memories WHERE importance>0 AND ({tag_sql}) ORDER BY ts_ns DESC LIMIT ?",
                    (*tag_params, pool_size),
                )
            ).fetchall()
            for row in rows:
                entry = row_to_entry(row, with_embedding=with_embedding)
                candidates.setdefault(entry.id or 0, (entry, 0.0, 0.0))
        if tag_query.active:
            candidates = {key: value for key, value in candidates.items() if tag_query.matches(value[0].tags)}

        tag_df: Dict[str, int] = {}
        total_docs = 0
        if q_tags:
            tag_df, total_docs = await self.get_tag_df()

        w_semantic = _w("memory_search_w_semantic", 0.7)
        w_decay = _w("memory_search_w_decay", 0.3)
        w_vec = _w("memory_search_w_vec", 0.6)
        w_fts = _w("memory_search_w_fts", 0.25)
        w_tag = _w("memory_search_w_tag", 0.15)
        w_recency = _w("memory_search_w_recency", 0.5)
        w_frequency = _w("memory_search_w_frequency", 0.3)
        w_importance = _w("memory_search_w_importance", 0.2)

        relevance = Relevance.for_query(query, [
            (vec if w_vec else 0.0, text if w_fts else 0.0, entry.content)
            for entry, vec, text in candidates.values()
        ], auto=auto_recall)
        # 缺席通道的权重按比例分给有候选的通道。
        w_vec_a = w_vec if relevance.peak else 0.0
        w_fts_a = w_fts if relevance.best_text else 0.0
        w_tag_a = w_tag if q_tags else 0.0
        w_sum = w_vec_a + w_fts_a + w_tag_a
        if w_sum > 0:
            w_vec_a, w_fts_a, w_tag_a = w_vec_a / w_sum, w_fts_a / w_sum, w_tag_a / w_sum
        # 小语料特判：候选总数不超过返回上限时忽略 min_score（小文档集
        # 绝对分不可靠，过滤只会丢结果）
        bypass_threshold = len(candidates) <= limit

        results: list[tuple[MemoryEntry, float]] = []
        winners: dict[int, str] = {}
        # 向量回填前只保护前三条有真实 BM25 支持的命中，LIKE 的占位分不参与。
        text_only = {
            entry.id for entry, score in fts_results[:3]
            if score >= 0.5 and (not entry.embedding if pending is None else entry.id in pending)
        }
        now = auto_recall.as_of if auto_recall else time.time()
        half_life = decay_half_life_hours()
        for entry, vec_score, text_score in candidates.values():
            tag_score = idf_tag_score(q_tags, entry.tags, tag_df, total_docs) if q_tags else 0.0
            awaiting = self._conn.fts_available and entry.id in text_only and not vec_score
            parts = relevance.parts(
                vec_score, text_score if w_fts else 0.0, entry.content,
                None if tag_score or tag_query.active else auto_recall, pending=awaiting,
            )
            if parts is None:
                continue
            vec_part, fts_part = parts[0] * w_vec_a, parts[1] * w_fts_a
            tag_part = tag_score * w_tag_a
            semantic = vec_part + fts_part + tag_part
            if awaiting and w_vec_a and w_fts_a:
                semantic = (fts_part + tag_part) / (w_fts_a + w_tag_a)

            recency = time_decay(entry.timestamp, half_life_hours=half_life, now=now)
            freq = frequency_boost(entry.access_count, max_access)
            decay = recency * w_recency + freq * w_frequency + entry.importance * w_importance

            # temporal_scope 时间语义：超期 state/episode（状态已变/事件已过）
            # 整体降权——不再以"现状"的排位被召回，聊往事时仍可低权命中
            final = (semantic * w_semantic + decay * w_decay) * temporal_weight(entry.metadata, entry.timestamp, now=now)
            if bypass_threshold or final >= min_score:
                results.append((entry, final))
                contributions = {"vec": vec_part, "fts": fts_part, "tag": tag_part}
                winner = max(contributions, key=contributions.__getitem__)
                if contributions[winner] > 0 and entry.id is not None:
                    winners[entry.id] = winner

        results.sort(key=lambda x: x[1], reverse=True)
        if evidence_candidates is not None:
            # 文本高位可包含尚无向量的新记忆。两路复用本次评分，硬过滤和最低分仍然生效。
            source_ids = dict.fromkeys(entry.id for entry, _ in [*fts_results[:3], *vec_results[:10]])
            eligible = {entry.id: (entry, score) for entry, score in results if entry.id in source_ids}
            evidence_candidates.extend(_memory_hits([eligible[mid] for mid in source_ids if mid in eligible], query))
        results = results[:limit]
        # 通道贡献观测：终选结果按分通道最高者计数（memory_stats 查询，不进上下文）
        try:
            from .. import metrics

            if results:
                for channel in ("vec", "fts", "tag"):
                    metrics.incr(f"recall.win_{channel}", sum(winners.get(entry.id or 0) == channel for entry, _ in results))
        except Exception:
            pass
        return results

    # ------------------------------------------------------------------
    # 统一搜索（memories + chunks 双轨并行）
    # ------------------------------------------------------------------

    async def search_unified(
        self,
        query: str,
        query_vec: list[float] | PendingVector | None = None,
        query_tags: Optional[list[str]] = None,
        limit: int = 10,
        min_score: float = 0.1,
        require_tags: Optional[list[str]] = None,
        tag_query: TagQuery | None = None,
        *,
        exclude_note_dirs: tuple[str, ...] = (),
        evidence_candidates: list[MemorySearchResult] | None = None,
        auto_recall: AutoRecall | None = None,
    ) -> list[MemorySearchResult]:
        """统一搜索：同时检索 memories 表和 chunks 表，合并排序返回。

        精确标签过滤可返回原记忆以及在同一便签小节明确标注的原文。排除目录对两种文件检索均生效。
        """
        tag_query = tag_query or TagQuery(all_of=tuple(require_tags or ()))
        pool_size = limit * 3

        # memories 搜索 + chunks 搜索并行执行
        # （chunks 的 LIKE 兜底由 search_chunks_fts 内部覆盖，不再重复一路）
        async def _empty_chunk_vec() -> list[Dict[str, Any]]:
            return []

        lexical = LexicalQuery(query, auto_recall.focus if auto_recall else "")
        chunk_fts_coro = (
            self._file_index.search_chunks_fts(lexical, limit=pool_size, exclude_note_dirs=exclude_note_dirs)
            if not tag_query.active else self._file_index.search_tagged_sections(lexical, tag_query, pool_size, exclude_note_dirs)
        )
        preloaded: _MemoryText | None = None
        if callable(query_vec):
            pending: set[int] = set()
            memory_text, chunk_fts_results = await asyncio.gather(
                self.search_fts(lexical, limit=pool_size * _MEMORY_POOL_FACTOR, tag_query=tag_query, pending_vectors=pending),
                chunk_fts_coro,
            )
            preloaded = memory_text, pending
            contents = chain((entry.content for entry, _ in memory_text),
                             (chunk["snippet"] for chunk in chunk_fts_results))
            query_vec = await query_vec(contents) if self._conn.vectors.usable else None

        mem_coro = self.search_hybrid(
            query=lexical,
            query_vec=query_vec,
            query_tags=query_tags,
            limit=pool_size,
            min_score=min_score,
            tag_query=tag_query,
            evidence_candidates=evidence_candidates,
            with_embedding=False, auto_recall=auto_recall, preloaded=preloaded,
        )
        chunk_vec_coro = (
            self._file_index.search_chunks_vector(
                query_vec, limit=pool_size, min_score=0.05, query=lexical, exclude_note_dirs=exclude_note_dirs,
            )
            if query_vec and not tag_query.active
            else _empty_chunk_vec()
        )
        if preloaded is None:
            mem_results, chunk_vec_results, chunk_fts_results = await asyncio.gather(mem_coro, chunk_vec_coro, chunk_fts_coro)
        else:
            mem_results, chunk_vec_results = await asyncio.gather(mem_coro, chunk_vec_coro)

        # 合并 chunks 候选
        chunk_candidates: Dict[str, Dict[str, Any]] = {}
        for r in chunk_fts_results:
            cid = r["id"]
            if cid not in chunk_candidates or r["score"] > chunk_candidates[cid].get("text_score", 0):
                chunk_candidates[cid] = {**r, "text_score": r["score"], "vec_score": 0.0}
        for r in chunk_vec_results:
            cid = r["id"]
            if cid in chunk_candidates:
                chunk_candidates[cid]["vec_score"] = r["score"]
            else:
                chunk_candidates[cid] = {**r, "text_score": 0.0, "vec_score": r["score"]}

        chunk_results: list[MemorySearchResult] = []
        w_vec = _w("memory_search_w_vec", 0.6)
        w_chunk_text = _w("memory_search_w_fts", 0.25) + _w("memory_search_w_tag", 0.15)
        relevance = Relevance.for_query(query, [
            (ch["vec_score"] if w_vec else 0.0, ch["text_score"] if w_chunk_text else 0.0, ch.get("snippet", ""))
            for ch in chunk_candidates.values()
        ], auto=auto_recall)
        if not relevance.peak and relevance.best_text:
            w_vec, w_chunk_text = 0.0, w_vec + w_chunk_text
        elif not relevance.best_text and relevance.peak:
            w_vec, w_chunk_text = w_vec + w_chunk_text, 0.0
        for cid, ch in chunk_candidates.items():
            parts = relevance.parts(
                ch["vec_score"], ch["text_score"] if w_chunk_text else 0.0, ch.get("snippet", ""),
                None if tag_query.active else auto_recall,
            )
            if parts is None:
                continue
            semantic = parts[0] * w_vec + parts[1] * w_chunk_text
            decay_mult = file_temporal_decay(ch.get("path", ""), now=auto_recall.as_of if auto_recall else None)
            final = semantic * decay_mult
            if final >= min_score:
                chunk_results.append(
                    MemorySearchResult(
                        id=cid,
                        path=ch.get("path", ""),
                        start_line=ch.get("start_line", 0),
                        end_line=ch.get("end_line", 0),
                        snippet=ch.get("snippet", ""),
                        score=final,
                        source="file",
                        tags=ch.get("tags", []),
                        note_signature=ch.get("note_signature"),
                        note_references=ch.get("note_references", ()),
                        note_conclusion=ch.get("note_conclusion"),
                        provenance=ch.get("provenance", {}),
                    )
                )

        unified = _memory_hits(mem_results, query)
        unified.extend(chunk_results)
        unified.sort(key=lambda r: r.score, reverse=True)
        selected = (await visible_captures(unified, evidence=evidence_candidates))[:limit]
        for hit in selected:
            if hit.source == "file":
                hit.snippet_span = lexical.focus.anchor_span(hit.snippet, limit=300)
        return selected

    # ------------------------------------------------------------------
    # 遗忘层兜底检索（归档 + 墓碑："似曾相识"通道）
    # ------------------------------------------------------------------

    async def search_forgotten(
        self,
        query: str,
        query_vec: Optional[list[float]] = None,
        *,
        limit: int = 3,
        min_score: float = 0.3,
    ) -> list[Dict[str, Any]]:
        """遗忘层统一检索：归档记忆（可恢复）+ 墓碑 gist（仅痕迹），合并排序。

        归档向量余弦为强信号（可达 1.0）；关键词命中为弱信号（归档基准 0.35，
        墓碑上限 0.3）——弱信号只有主召回无果时才应被调用方采纳。
        Returns: [{"kind": "archived"|"tombstone", "score": float, ...}] 降序。
        """
        archived, tombstones = await asyncio.gather(
            self.search_archived(query, query_vec, limit=limit, min_score=min_score),
            self.search_tombstones(query, limit=limit),
        )
        items: list[Dict[str, Any]] = [{"kind": "archived", **row} for row in archived]
        items.extend({"kind": "tombstone", **row} for row in tombstones)
        items.sort(key=lambda item: item["score"], reverse=True)
        return items[:limit]

    async def search_archived(
        self,
        query: str,
        query_vec: Optional[list[float]] = None,
        *,
        limit: int = 3,
        min_score: float = 0.3,
    ) -> list[Dict[str, Any]]:
        """归档记忆检索：批量精确向量评分 + 关键词 LIKE 两路合并。

        归档表无 FTS/vec 索引（量级小、受保留期约束），不参与常规索引维护；
        关键词命中给固定基准分 0.35，低于向量强匹配，避免弱命中喧宾夺主。
        Returns: [{"id", "type", "content", "tags", "archived_at", "reason", "score"}] 降序。
        """
        if limit <= 0:
            return []
        scored: Dict[int, Dict[str, Any]] = {}

        db = await self._conn.get_db()
        if query_vec and self._conn.vectors.accepts(query_vec):
            last_id = 0
            while True:
                cursor = await db.execute(
                    "SELECT id, type, content, source, ts_ns, metadata_json, tags_json, importance, archived_at_ns, "
                    "archive_reason, embedding_blob FROM memories_archive "
                    "WHERE embedding_blob IS NOT NULL AND id > ? ORDER BY id LIMIT ?",
                    (last_id, 500),
                )
                rows = list(await cursor.fetchall())
                if not rows:
                    break
                last_id = int(rows[-1]["id"])
                for item in await asyncio.to_thread(
                    self._score_archived_batch,
                    rows,
                    query_vec,
                    min_score,
                    limit,
                ):
                    scored[item["id"]] = item
                scored = dict(sorted(scored.items(), key=lambda item: item[1]["score"], reverse=True)[:limit])
                if len(rows) < 500:
                    break

        keywords = await self._match_archived_keywords(query, limit * 4)
        if query_vec and not self._conn.vectors.accepts(query_vec):
            scored.clear()
        for item in keywords:
            if item["score"] > scored.get(item["id"], {}).get("score", -1.0):
                scored[item["id"]] = item

        merged = sorted(scored.values(), key=lambda x: x["score"], reverse=True)
        return merged[:limit]

    @staticmethod
    def _score_archived_batch(
        rows: list[Any],
        query_vec: list[float],
        min_score: float,
        limit: int,
    ) -> list[Dict[str, Any]]:
        """对一批归档行计算余弦相似度（纯 CPU，供 to_thread 调用）。"""
        ranked = rank_embedding_blobs(query_vec, [row["embedding_blob"] for row in rows],
                                      limit=limit, min_score=min_score)
        return [{**_archived_row_dict(rows[index]), "score": score} for index, score in ranked]

    async def _match_archived_keywords(
        self,
        query: str,
        limit: int,
    ) -> list[Dict[str, Any]]:
        """归档内容关键词 LIKE 匹配（固定基准分 0.35 的弱信号）。"""
        keywords = extract_like_keywords(query)
        if not keywords:
            return []
        db = await self._conn.get_db()
        conditions = " OR ".join(r"content LIKE ? ESCAPE '\'" for _ in keywords)
        cursor = await db.execute(
            "SELECT id, type, content, source, ts_ns, metadata_json, tags_json, importance, archived_at_ns, "
            "archive_reason, NULL AS embedding_blob FROM memories_archive "
            f"WHERE {conditions} ORDER BY archived_at_ns DESC LIMIT ?",
            [*[f"%{escape_like(kw)}%" for kw in keywords], limit],
        )
        return [{**_archived_row_dict(row), "score": 0.35} for row in await cursor.fetchall()]

    async def search_tombstones(
        self,
        query: str,
        *,
        limit: int = 3,
    ) -> list[Dict[str, Any]]:
        """墓碑检索：已物理删除记忆的 gist 关键词匹配。

        分数 = 命中关键词比例 × 0.3——刻意压在归档弱信号（0.35）之下，
        gist 是截断梗概，匹配可信度最低。
        Returns: [{"id", "memory_id", "type", "gist", "tags", "reason", "purged_at", "score"}] 降序。
        """
        keywords = extract_like_keywords(query)
        if not keywords:
            return []
        db = await self._conn.get_db()
        conditions = " OR ".join(r"gist LIKE ? ESCAPE '\'" for _ in keywords)
        cursor = await db.execute(
            "SELECT memory_id, type, gist, tags_json, purge_reason, purged_at_ns, sensitivity "
            f"FROM memories_tombstone WHERE {conditions} "
            "ORDER BY purged_at_ns DESC LIMIT 100",
            [f"%{escape_like(kw)}%" for kw in keywords],
        )
        results: list[Dict[str, Any]] = []
        for row in await cursor.fetchall():
            gist = str(row["gist"])
            matched = sum(1 for kw in keywords if kw in gist)
            if matched <= 0:
                continue
            tags: list[str] = []
            try:
                parsed = json.loads(row["tags_json"]) if row["tags_json"] else []
                tags = [str(t) for t in parsed]
            except (ValueError, TypeError):
                pass
            results.append(
                {
                    "id": int(row["memory_id"]),
                    "memory_id": int(row["memory_id"]),
                    "type": str(row["type"]),
                    **tombstone_disclosure(row["sensitivity"], gist, tags, str(row["purge_reason"] or "")),
                    "purged_at": int(row["purged_at_ns"]) / 1e9,
                    "score": matched / len(keywords) * 0.3,
                }
            )
        results.sort(key=lambda x: x["score"], reverse=True)
        return results[:limit]

    # ------------------------------------------------------------------
    # 去重
    # ------------------------------------------------------------------

    async def resolve_memory_references(self, results: list[MemorySearchResult]) -> list[MemorySearchResult]:
        """批量回查可确定的记忆引用；派生索引只提供候选，正文与存续以原生库为准。"""
        ids = list(dict.fromkeys(int(ref.split(":")[1]) for result in results if (ref := result.memory_reference())))
        if not ids:
            return results
        db = await self._conn.get_db()
        entries: dict[int, MemoryEntry] = {}
        for offset in range(0, len(ids), 256):
            batch = ids[offset:offset + 256]
            placeholders = ",".join("?" for _ in batch)
            rows = await (await db.execute(
                f"SELECT {MEM_COLUMNS_NO_EMB} FROM memories WHERE importance>0 AND id IN ({placeholders})", batch,
            )).fetchall()
            entries.update({int(row["id"]): row_to_entry(row, with_embedding=False) for row in rows})
        resolved: list[MemorySearchResult] = []
        for result in results:
            reference = result.memory_reference()
            if not reference:
                resolved.append(result)
            elif entry := entries.get(int(reference.split(":")[1])):
                fresh = MemorySearchResult.from_entry(entry, result.score)
                # 仅完整投影指纹一致才保留旧片段；旧句出现在更正引文中不代表仍有效。
                fingerprint = result.provenance.get("anelf_content_hash")
                if fingerprint and fingerprint == projection_content_hash(entry_projection_payload(entry, entry.id or 0)):
                    fresh.snippet = result.snippet
                fresh.dataset_id, fresh.dataset_name = result.dataset_id, result.dataset_name
                for key in ("references", "conflicts"):
                    if key in result.provenance:
                        fresh.provenance[key] = result.provenance[key]
                resolved.append(fresh)
        return await visible_captures(resolved)

    async def find_duplicate_content(
        self, content: str, *, tags: list[str], activity_date: str | None = None,
    ) -> MemoryEntry | None:
        """字面判重只看完整正文、标签集合及事件日期，不受分词与检索名次影响。"""
        db = await self._conn.get_db()
        tag_set = set(tags)
        async with db.execute(
            f"SELECT {MEM_COLUMNS_NO_EMB} FROM memories WHERE importance>0 "
            f"AND {CONTENT_KEY_SQL.format(value='content')}={CONTENT_KEY_SQL.format(value='?1')} "
            "AND content=?1 ORDER BY id", (content,),
        ) as cursor:
            async for row in cursor:
                entry = row_to_entry(row, with_embedding=False)
                if entry.merge_blocked or set(entry.tags) != tag_set:
                    continue
                if activity_date is not None and entry.memory_type != MemoryType.EPISODIC:
                    continue
                if matches_event_day(entry.metadata, activity_date):
                    return entry
        return None


# ------------------------------------------------------------------
# 配置注册（混合评分权重）
# ------------------------------------------------------------------

_SEARCH_CONFIGS = {
    "memory/search": {
        "memory_search_w_semantic": {
            "description": "语义分权重（与衰减分互补）",
            "default": 0.7,
            "advanced": True,
            "value_type": "range",
            "min": 0,
            "max": 1,
            "step": 0.05,
        },
        "memory_search_w_decay": {
            "description": "衰减分权重（时间/频率/重要性）",
            "default": 0.3,
            "advanced": True,
            "value_type": "range",
            "min": 0,
            "max": 1,
            "step": 0.05,
        },
        "memory_search_w_vec": {
            "description": "语义分内向量通道权重",
            "default": 0.6,
            "advanced": True,
            "value_type": "range",
            "min": 0,
            "max": 1,
            "step": 0.05,
        },
        "memory_search_w_fts": {
            "description": "语义分内关键词通道权重",
            "default": 0.25,
            "advanced": True,
            "value_type": "range",
            "min": 0,
            "max": 1,
            "step": 0.05,
        },
        "memory_search_w_tag": {
            "description": "语义分内标签通道权重",
            "default": 0.15,
            "advanced": True,
            "value_type": "range",
            "min": 0,
            "max": 1,
            "step": 0.05,
        },
        "memory_search_w_recency": {
            "description": "衰减分内时间新近度权重",
            "default": 0.5,
            "advanced": True,
            "value_type": "range",
            "min": 0,
            "max": 1,
            "step": 0.05,
        },
        "memory_search_w_frequency": {
            "description": "衰减分内访问频率权重",
            "default": 0.3,
            "advanced": True,
            "value_type": "range",
            "min": 0,
            "max": 1,
            "step": 0.05,
        },
        "memory_search_w_importance": {
            "description": "衰减分内重要性权重",
            "default": 0.2,
            "advanced": True,
            "value_type": "range",
            "min": 0,
            "max": 1,
            "step": 0.05,
        },
    },
}

try:
    from core.config import register_configs_safe

    register_configs_safe(_SEARCH_CONFIGS)
except Exception:
    pass
