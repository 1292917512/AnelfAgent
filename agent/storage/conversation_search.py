"""对话历史检索：限定会话和时间窗口，复用精确批量向量评分。

模型看到：以时间与行号确定窗口；自动召回在排名前排除弃置分支和上下文已有的原文。
Token：不增加模型调用或检索结果条数。
缓存：仅读取原数据库，不修改历史、向量格式或提示词前缀。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable

import aiosqlite

from agent.memory.memory_utils import rank_embedding_blobs
from core.sqlite_utils import escape_like

from .conversation_visibility import VISIBLE_MESSAGE
from .message_index import CURRENT_VERSION


def _history_range(
    scope_type: str, scope_id: str, skip_recent: int, visible_only: bool, exclude_ids: frozenset[int],
) -> tuple[str, list[str | int]]:
    """精确跳过最近 N 行，时间相同时用入库行号确定先后。"""
    predicate = "m.memory_excluded=0 AND m.scope_type=? AND m.scope_id=? AND m.role IN ('user','assistant')"
    params: list[str | int] = [scope_type, scope_id]
    if skip_recent > 0:
        predicate += """ AND (m.ts_ns,m.id) <= (
            SELECT ts_ns,id FROM conversation_messages WHERE scope_type=? AND scope_id=?
            ORDER BY ts_ns DESC,id DESC LIMIT 1 OFFSET ?
        )"""
        params.extend((scope_type, scope_id, skip_recent))
    if visible_only:
        predicate += f" AND {VISIBLE_MESSAGE} AND {CURRENT_VERSION}"
    if exclude_ids:
        predicate += " AND m.id NOT IN (SELECT value FROM json_each(?))"
        params.append(json.dumps(list(exclude_ids)))
    return predicate, params


class ConversationSearch:
    """复用宿主持有的数据库连接，不拥有写事务、连接关闭或迁移。"""

    def __init__(self, connection: Callable[[], Awaitable[aiosqlite.Connection]]) -> None:
        self._connection = connection

    async def search_vector(
        self,
        scope_type: str,
        scope_id: str,
        query_vec: list[float],
        *,
        limit: int = 5,
        skip_recent: int = 30,
        min_score: float = 0.25,
        scan_limit: int = 500,
        visible_only: bool = False,
        exclude_ids: frozenset[int] = frozenset(),
    ) -> list[dict]:
        """向量语义搜索历史对话（跳过最近 skip_recent 条避免与上下文窗口重叠）。

        返回列表按相关度降序排列，每项包含 id / role / content / ts_ns / score。
        """
        db = await self._connection()

        predicate, params = _history_range(scope_type, scope_id, skip_recent, visible_only, exclude_ids)
        rows_cursor = await db.execute(
            "SELECT id, role, content, ts_ns, embedding_blob FROM conversation_messages AS m "
            f"WHERE {predicate} AND embedding_blob IS NOT NULL ORDER BY ts_ns DESC,id DESC LIMIT ?",
            (*params, scan_limit),
        )
        rows = list(await rows_cursor.fetchall())
        if not rows:
            return []

        def score_rows() -> list[dict]:
            ranked: list[tuple[int, float]] = []
            for offset in range(0, len(rows), 128):
                hits = rank_embedding_blobs(query_vec, [row[4] for row in rows[offset:offset + 128]],
                                            limit=limit, min_score=min_score)
                ranked.extend((offset + i, score) for i, score in hits)
                ranked.sort(key=lambda hit: -hit[1])
                del ranked[limit:]
            return [{"id": rows[i][0], "role": rows[i][1], "content": rows[i][2],
                     "ts_ns": rows[i][3], "score": score} for i, score in ranked]

        return await asyncio.to_thread(score_rows)

    async def search_keyword(
        self,
        scope_type: str,
        scope_id: str,
        keywords: list[str],
        *,
        limit: int = 5,
        skip_recent: int = 30,
        scan_limit: int | None = None,
        visible_only: bool = False,
        exclude_ids: frozenset[int] = frozenset(),
        row_id: int = 0,
    ) -> list[dict]:
        """在候选窗口内查原文。主动查询保留完整范围，自动召回限制最近的可见行。"""
        if not keywords and row_id <= 0:
            return []
        db = await self._connection()
        predicate, params = _history_range(scope_type, scope_id, skip_recent, visible_only, exclude_ids)
        sql = ("SELECT id,role,content,ts_ns FROM conversation_messages AS m "
               f"WHERE {predicate}")
        if scan_limit is not None:
            sql = f"SELECT * FROM ({sql} ORDER BY ts_ns DESC,id DESC LIMIT ?) WHERE 1"
            params.append(max(0, scan_limit))
        if row_id > 0:
            sql += " AND id=?"
            params.append(row_id)
        for word in keywords:
            sql += " AND content LIKE ? ESCAPE '\\'"
            params.append(f"%{escape_like(word)}%")
        rows_cursor = await db.execute(f"{sql} ORDER BY ts_ns DESC,id DESC LIMIT ?", (*params, limit))
        rows = await rows_cursor.fetchall()
        return [
            {"id": r[0], "role": r[1], "content": r[2], "ts_ns": r[3], "score": 0.0}
            for r in rows
        ]
