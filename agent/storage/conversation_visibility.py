"""模型可用的会话窗口。换向只影响原会话的 (起点, 终点]，不改原始历史。

模型看到：已放弃的路径只留一个带摘要的系统标记，实时输入和自动检索不回放原文。
Token：标记在截取窗口前合并，保留既有条数预算，避免挤出有效上下文。
缓存：折叠和恢复沿用会话层已有的合法变更，普通轮次不写入额外前缀。
"""

from __future__ import annotations

import aiosqlite

from core.sqlite_utils import required_row

_ACTIVE_FOLD = """
    FROM conversation_folds AS f
    WHERE f.scope_type=m.scope_type AND f.scope_id=m.scope_id AND f.active=1
      AND m.id > f.from_msg_id AND m.id <= f.to_msg_id
"""
VISIBLE_MESSAGE = f"NOT EXISTS (SELECT 1 {_ACTIVE_FOLD})"

# 允许从更早处重新换向。嵌套时只保留最外层标记，并以段尾行号推进水位。
_WINDOW = f"""
    FROM conversation_messages AS m
    LEFT JOIN conversation_folds AS fold ON fold.id = (
        SELECT f.id {_ACTIVE_FOLD} ORDER BY f.from_msg_id, f.id LIMIT 1
    )
    WHERE (fold.id IS NULL OR m.id=fold.to_msg_id)
"""


def _bounds(scopes: list[tuple[str, str]], watermarks: dict | None,
            watermark_ids: dict | None) -> tuple[str, list[str | int]]:
    """每个来源分别使用行号水位，仅有旧时间水位时按时间读取。"""
    clauses = []
    params: list[str | int] = []
    for kind, scope_id in scopes:
        key = f"{kind}:{scope_id}"
        row_id = int((watermark_ids or {}).get(key, 0) or 0)
        column = "id" if row_id else "ts_ns"
        value = row_id or int((watermarks or {}).get(key, 0) or 0)
        clauses.append(f"(m.scope_type=? AND m.scope_id=? AND m.{column}>?)")
        params.extend((kind, scope_id, value))
    return " OR ".join(clauses), params


async def fetch_window(
    db: aiosqlite.Connection, scopes: list[tuple[str, str]], watermarks: dict | None,
    watermark_ids: dict | None, limit: int, *, oldest: bool = False,
) -> list[dict]:
    """模型上下文取最近一页，后台摘要取最早一页，两者均按时间正序返回。"""
    if not scopes:
        return []
    bounds, params = _bounds(scopes, watermarks, watermark_ids)
    direction = "ASC" if oldest else "DESC"
    cursor = await db.execute(f"""
        SELECT m.id, m.scope_type, m.scope_id, m.role,
               CASE WHEN fold.id IS NULL THEN m.content END, m.ts_ns, fold.folded_count, fold.summary
        {_WINDOW} AND ({bounds})
        ORDER BY m.ts_ns {direction}, m.id {direction} LIMIT ?
    """, (*params, limit))
    rows = []
    for row_id, kind, scope_id, role, content, ts, count, summary in await cursor.fetchall():
        if count is not None:
            role = "system"
            content = (f"[换向折叠] 用户从此处换了方向：其后 {count} 条消息"
                       f"已折叠（不再回放进上下文，可在数据库查看/恢复）。"
                       f"弃置路径摘要：{summary or '（无）'}")
        rows.append(dict(id=row_id, scope_type=kind, scope_id=scope_id, role=role, content=content, ts_ns=ts))
    if not oldest:
        rows.reverse()
    return rows


async def window_count(
    db: aiosqlite.Connection, scopes: list[tuple[str, str]], watermarks: dict | None, watermark_ids: dict | None,
) -> int:
    if not scopes:
        return 0
    bounds, params = _bounds(scopes, watermarks, watermark_ids)
    # 积压计数可能覆盖整个历史库。没有活动折叠时只需扫描覆盖索引。
    keys = " OR ".join("(scope_type=? AND scope_id=?)" for _ in scopes)
    folded = await db.execute_fetchall(
        f"SELECT 1 FROM conversation_folds WHERE active=1 AND ({keys}) LIMIT 1",
        [part for scope in scopes for part in scope],
    )
    source = _WINDOW + " AND" if folded else "FROM conversation_messages AS m WHERE"
    cursor = await db.execute(f"SELECT COUNT(*) {source} ({bounds})", params)
    return int(required_row(await cursor.fetchone())[0])
