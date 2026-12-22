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
CANCELLED = "EXISTS (SELECT 1 FROM chat_receipts c WHERE c.row_id=m.id AND c.status='cancelled')"
VISIBLE_MESSAGE = f"NOT {CANCELLED} AND NOT EXISTS (SELECT 1 {_ACTIVE_FOLD})"
PENDING_RECEIPT = "m.reply_pending=1 AND EXISTS (SELECT 1 FROM chat_receipts c WHERE c.row_id=m.id)"

# 允许从更早处重新换向。嵌套时只保留最外层标记，并以段尾行号推进水位。
_WINDOW = f"""
    FROM conversation_messages AS m
    LEFT JOIN conversation_folds AS fold ON fold.id = (
        SELECT f.id {_ACTIVE_FOLD} ORDER BY f.from_msg_id, f.id LIMIT 1
    )
    WHERE NOT {CANCELLED} AND (fold.id IS NULL OR m.id=fold.to_msg_id)
"""


async def redirect_material(
    db: aiosqlite.Connection, kind: str, sid: str, anchor: int, *, through_id: int | None = None,
) -> list[dict]:
    """按原文行号读取可放弃的连续窗口，嵌套分支只读标记，未结算的来信留在窗口外。"""
    existing = await db.execute_fetchall(
        "SELECT id,from_msg_id FROM conversation_folds WHERE scope_type=? AND scope_id=? AND active=1 "
        "AND from_msg_id<=? AND to_msg_id>=? ORDER BY from_msg_id LIMIT 1", (kind, sid, anchor, anchor),
    )
    if existing:
        (fold_id, start), = existing
        if start == anchor:
            raise ValueError(f"该处已有生效中的折叠 #{fold_id}")
        raise ValueError(f"该消息已在折叠段 #{fold_id} 内，请先恢复该折叠")
    async with db.execute(f"""
        SELECT m.id,m.role,CASE WHEN fold.id IS NULL THEN m.content ELSE fold.summary END,
               fold.id,m.reply_pending
        {_WINDOW} AND m.scope_type=? AND m.scope_id=? AND m.id>=? AND (? IS NULL OR m.id<=?)
        ORDER BY m.id LIMIT 2000
    """, (kind, sid, anchor, through_id, through_id)) as cursor:
        first = await cursor.fetchone()
        if not first or first[0] != anchor:
            raise ValueError(f"消息 {anchor} 在该会话中不存在或不可见")
        rows = []
        async for row_id, role, content, fold_id, pending in cursor:
            if pending and fold_id is None:
                break
            if fold_id is not None:
                role, content = "system", f"已折叠的分支：{content}"
            rows.append({"id": row_id, "role": role, "content": content})
    if not rows:
        raise ValueError("该消息之后没有可折叠的消息")
    return rows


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
    # 摘要按行号截取连续前缀，呈现才按时间排序，防止迟到消息推进水位跳过其他行。
    order = "m.id ASC" if oldest else "m.ts_ns DESC, m.id DESC"
    cursor = await db.execute(f"""
        SELECT m.id, m.scope_type, m.scope_id, m.role,
               CASE WHEN fold.id IS NULL THEN m.content END, m.ts_ns, fold.folded_count, fold.summary, m.reply_pending
        {_WINDOW} AND ({bounds})
        ORDER BY {order} LIMIT ?
    """, (*params, limit))
    rows = []
    blocked: set[tuple[str, str]] = set()
    for row_id, kind, scope_id, role, content, ts, count, summary, pending in await cursor.fetchall():
        if oldest:
            if pending and count is None:
                blocked.add((kind, scope_id))
            if (kind, scope_id) in blocked:
                continue
        if count is not None:
            role = "system"
            content = (f"[换向折叠] 用户从此处换了方向：其后 {count} 条消息"
                       f"已折叠（不再回放进上下文，可在数据库查看/恢复）。"
                       f"弃置路径摘要：{summary or '（无）'}")
        rows.append(dict(id=row_id, scope_type=kind, scope_id=scope_id, role=role, content=content, ts_ns=ts))
    if oldest:
        rows.sort(key=lambda item: (item["ts_ns"], item["id"]))
    else:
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
    source = _WINDOW + " AND" if folded else f"FROM conversation_messages AS m WHERE NOT {CANCELLED} AND"
    cursor = await db.execute(f"SELECT COUNT(*) {source} ({bounds})", params)
    return int(required_row(await cursor.fetchone())[0])


async def invalidate_summary(db: aiosqlite.Connection, kind: str, sid: str, *, changed_id: int | None = None) -> None:
    """在原文变更事务内丢弃相关摘要，包含引用这个别名的合并摘要。"""
    if changed_id is not None:
        await db.execute(
            "UPDATE conversation_folds SET summary='' WHERE scope_type=? AND scope_id=? AND active=1 "
            "AND from_msg_id<? AND to_msg_id>=?", (kind, sid, changed_id, changed_id),
        )
    await db.execute("""
        DELETE FROM conversation_summary WHERE (scope_type=? AND scope_id=?)
        OR EXISTS (SELECT 1 FROM json_each(CASE WHEN json_valid(watermarks_json) THEN watermarks_json ELSE '{}' END)
                   WHERE key=?)
        OR EXISTS (SELECT 1 FROM json_each(CASE WHEN json_valid(watermark_ids_json) THEN watermark_ids_json ELSE '{}' END)
                   WHERE key=?)
    """, (kind, sid, f"{kind}:{sid}", f"{kind}:{sid}"))
