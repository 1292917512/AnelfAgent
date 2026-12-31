"""平台消息 ID 与历史行的关联。历史行持有来源和正文，同一行可对应多个出站分段。"""

from __future__ import annotations

from collections.abc import Sequence

import aiosqlite

from agent.messages.revision import MessageRevision
from core.tags import etag_all

from .conversation_visibility import VISIBLE_MESSAGE

# 撤回优先于编辑。补到的附件不恢复已改动或撤回的旧话。
REVISION_ORDER = ("CASE i.revision WHEN 'recall' THEN 3 WHEN 'edit' THEN 2 WHEN 'attachment' THEN 1 ELSE 0 END DESC, "
                  "CASE WHEN i.revision != '' THEN i.source_ts_ns ELSE 0 END DESC, ")

# 检索时跳过被修订的旧版本。历史原文不变，仍可按消息 ID 核对操作经过。
CURRENT_VERSION = f"""NOT EXISTS (
    SELECT 1 FROM conversation_message_ids original
    WHERE original.row_id=m.id AND m.id != (
        SELECT i.row_id FROM conversation_message_ids i CROSS JOIN conversation_messages v ON v.id=i.row_id
        WHERE i.message_id=original.message_id AND i.revision!=''
          AND v.scope_type=m.scope_type AND v.scope_id=m.scope_id
        ORDER BY {REVISION_ORDER}v.ts_ns DESC,v.id DESC LIMIT 1
    )
)"""


# 首次读取和提交前复核共用同一条件。撤回本身可供聊天核对，不作为新的记忆证据。
MEMORY_SOURCE = f"""m.memory_excluded=0 AND {VISIBLE_MESSAGE} AND {CURRENT_VERSION}
AND NOT EXISTS (SELECT 1 FROM conversation_message_ids i WHERE i.row_id=m.id AND i.revision='recall')"""


def _header(content: str) -> tuple[str, str]:
    """仅兼容受信入站前缀，引用预览和正文中的标签不能建立关联。"""
    tags = dict(reversed(etag_all(content.partition("\n")[0], prefix_only=True)))
    return tags.get("message_id", "").strip(), tags.get("reply_to", "")


async def reply_message_id(
    db: aiosqlite.Connection, scope_type: str, scope_id: str, *, row_id: int, message_id: str,
) -> str:
    """短引用限入站原话，原生 ID 也可引用自己发出的分段。修订事件 ID 不能当作原话。"""
    if bool(row_id) == bool(message_id):
        raise ValueError("回复引用须且只能提供一种标识")
    match = "i.row_id=? AND m.role='user'" if row_id else "i.message_id=?"
    rows = await db.execute_fetchall(
        "SELECT DISTINCT i.message_id, CASE WHEN i.revision!='' THEN m.content END "
        "FROM conversation_message_ids i CROSS JOIN conversation_messages m ON m.id=i.row_id "
        f"WHERE {match} AND m.scope_type=? AND m.scope_id=? AND i.revision!='recall' "
        f"AND {VISIBLE_MESSAGE} AND {CURRENT_VERSION} LIMIT 2",
        (row_id or message_id, scope_type, scope_id),
    )
    ids = {mid for mid, revised in rows if revised is None or _header(revised)[0] == mid}
    return ids.pop() if len(ids) == 1 else ""


async def initialize(db: aiosqlite.Connection) -> None:
    """索引在旧库补齐后创建，意外中断可重复执行。只扫描一次旧来信。"""
    await db.execute(
        "CREATE TABLE IF NOT EXISTS conversation_message_ids("
        "message_id TEXT NOT NULL, row_id INTEGER NOT NULL, reply_to TEXT NOT NULL DEFAULT '',"
        "source_ts_ns INTEGER NOT NULL DEFAULT 0, revision TEXT NOT NULL DEFAULT '',"
        "PRIMARY KEY(message_id,row_id)) WITHOUT ROWID"
    )
    columns = await db.execute_fetchall("PRAGMA table_info(conversation_message_ids)")
    if not any(c[1] == "revision" for c in columns):
        await db.execute("ALTER TABLE conversation_message_ids ADD COLUMN revision TEXT NOT NULL DEFAULT ''")
    await db.execute(
        "CREATE TRIGGER IF NOT EXISTS delete_message_ids AFTER DELETE ON conversation_messages "
        "BEGIN DELETE FROM conversation_message_ids WHERE row_id=OLD.id; END"
    )
    if await db.execute_fetchall("SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_message_ids_by_row'"):
        return
    await backfill(db)
    await db.execute("CREATE INDEX IF NOT EXISTS idx_message_ids_by_row ON conversation_message_ids(row_id)")


_INSERT = ("INSERT OR IGNORE INTO conversation_message_ids(message_id,row_id,reply_to,source_ts_ns,revision) "
           "VALUES(?,?,?,?,?)")


async def backfill(db: aiosqlite.Connection, after_id: int = 0) -> None:
    """批量导入旧记录。助手正文里的编号从来不代表平台回执。"""
    async with db.execute(
        "SELECT id, CASE WHEN instr(content,char(10))>0 THEN substr(content,1,instr(content,char(10))-1) "
        "ELSE content END FROM conversation_messages WHERE id>? AND role='user' AND substr(content,1,1)='['",
        (after_id,),
    ) as cursor:
        while rows := await cursor.fetchmany(512):
            records = []
            for row_id, header in rows:
                mid, reply = _header(header)
                if mid:
                    records.append((mid, row_id, reply, 0, ""))
            if records:
                await db.executemany(_INSERT, records)


async def seen_revision(
    db: aiosqlite.Connection, scope_type: str, scope_id: str, message_id: str, revision: MessageRevision,
) -> bool:
    """原话与操作 ID 必须同时命中。重放时下载结果和引用预览可能已改变。"""
    return bool(await db.execute_fetchall(
        "SELECT 1 FROM conversation_message_ids e "
        "JOIN conversation_message_ids i ON i.row_id=e.row_id "
        "JOIN conversation_messages m ON m.id=e.row_id "
        "WHERE e.message_id=? AND i.message_id=? AND i.revision=? AND m.scope_type=? AND m.scope_id=? LIMIT 1",
        (revision.event_id, message_id, revision.action, scope_type, scope_id),
    ))


async def attach(
    db: aiosqlite.Connection, row_id: int, role: str, content: str, message_id: str,
    message_ids: Sequence[str], reply_to: str, source_ts_ns: int, revision: MessageRevision | None = None,
) -> None:
    """与历史同事务写入。未显式提供消息 ID 的旧入站接口仍可识别原始头部。"""
    if role == "user":
        original, quoted = _header(content)
        message_id = message_id or original
        reply_to = reply_to or quoted
    ids = {mid.strip() for mid in (message_id, *message_ids) if mid and mid.strip()}
    if revision:
        ids.add(revision.event_id)
    action = revision.action if revision else ""
    if ids:
        await db.executemany(_INSERT, ((mid, row_id, reply_to, source_ts_ns, action) for mid in ids))
