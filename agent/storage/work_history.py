"""会话操作回执随原消息提交、修订和删除，临时账本只在收尾时读取。

模型按需读到工具状态、短结果和原会话行号。
每次查询有独立的轮数与文本预算，不增加模型调用。
原会话正文继续使用已有简版，回执不会进入稳定前缀。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from enum import StrEnum

import aiosqlite

from agent.messages import build_scope_id, parse_entity_scope
from agent.messages.execution_summary import EXECUTION_HEADER
from agent.storage.conversation_visibility import VISIBLE_MESSAGE
from agent.storage.session_state import progress_receipts
from core.sqlite_utils import required_row

HISTORY_DEPTH = 8
_MAX_BYTES = 16_384


@dataclass(frozen=True, slots=True)
class WorkReceipt:
    """本次收尾的已观察事实，恢复时按最初读出的检查点结算。"""

    scope: str
    summary: str
    iterations: int = 0
    interrupted: bool = False
    checkpoint_ns: int = 0
    input_ids: frozenset[int] = frozenset()
    turn_id: str = ""
    delivered: frozenset[int] = frozenset()


class WorkCoverage(StrEnum):
    OBSERVED = "observed"
    INTERRUPTED = "interrupted"
    SUMMARY = "summary"

    @property
    def label(self) -> str:
        return {self.OBSERVED: "收尾时可见", self.INTERRUPTED: "中断前已观察", self.SUMMARY: "仅存的会话摘要"}[self]


@dataclass(frozen=True, slots=True)
class WorkRecord:
    row_id: int
    ts_ns: int
    iterations: int
    coverage: WorkCoverage
    summary: str
    request: str = ""
    follow_up: str = ""

    def preview(self) -> dict[str, str]:
        """供主动读取原件时附带的有界回执片段。"""
        return {"coverage": self.coverage.label, "row_id": str(self.row_id), "excerpt": bounded_text(self.summary, 800)}


def bounded_text(text: str, budget: int = _MAX_BYTES) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= budget:
        return text
    half = (budget - 64) // 2
    return raw[:half].decode("utf-8", "ignore") + "\n…（中段已省略）…\n" + raw[-half:].decode("utf-8", "ignore")


async def init_work_history(db: aiosqlite.Connection) -> None:
    await db.execute("""
        CREATE TABLE IF NOT EXISTS reply_work_history (
            message_row INTEGER PRIMARY KEY, scope_key TEXT NOT NULL, iterations INTEGER NOT NULL,
            coverage TEXT NOT NULL, summary TEXT NOT NULL
        )
    """)
    columns = await db.execute_fetchall("PRAGMA table_info(reply_work_history)")
    if not any(row[1] == "input_rows" for row in columns):
        await db.execute("ALTER TABLE reply_work_history ADD COLUMN input_rows TEXT NOT NULL DEFAULT '[]'")
    await db.execute("CREATE INDEX IF NOT EXISTS idx_work_scope ON reply_work_history(scope_key,message_row DESC)")
    await db.execute("""
        CREATE TRIGGER IF NOT EXISTS work_parent_deleted AFTER DELETE ON conversation_messages
        BEGIN DELETE FROM reply_work_history WHERE message_row=OLD.id; END
    """)
    await db.execute("""
        CREATE TRIGGER IF NOT EXISTS work_parent_edited
        AFTER UPDATE OF content,role,scope_type,scope_id ON conversation_messages
        WHEN OLD.content IS NOT NEW.content OR OLD.role IS NOT NEW.role
          OR OLD.scope_type IS NOT NEW.scope_type OR OLD.scope_id IS NOT NEW.scope_id
        BEGIN DELETE FROM reply_work_history WHERE message_row=OLD.id; END
    """)


async def accept_settlement(db: aiosqlite.Connection, work: WorkReceipt) -> bool:
    """检查点读取与随后提交同持会话写锁，迟到的恢复不能消费下一轮。"""
    row = await (await db.execute(
        "SELECT phase,started_ns FROM reply_checkpoints WHERE scope_key=?", (work.scope,),
    )).fetchone()
    if work.checkpoint_ns and (not row or row[1] != work.checkpoint_ns):
        return False
    return not row or row[0] not in ("history_cleared", "settled")


async def consume_checkpoint(db: aiosqlite.Connection, scope: str) -> None:
    await db.execute("DELETE FROM reply_tool_journal WHERE scope_key=?", (scope,))
    await db.execute("DELETE FROM reply_checkpoints WHERE scope_key=?", (scope,))


async def acknowledge_inputs(
    db: aiosqlite.Connection, scope: str, row_ids: frozenset[int], *, turn_id: str = "",
    delivered: frozenset[int] = frozenset(), interrupted: bool = False,
) -> None:
    """只结算本会话实际覆盖的行，相关会话和迟到的消息各自保留。"""
    if not row_ids:
        return
    kind, adapter, base, session = parse_entity_scope(scope)
    if not kind:
        return
    scope_id = build_scope_id(adapter, base, "#" + session if session else "")
    if adapter == "webui" and (turn_id or delivered):
        await progress_receipts(db, scope, row_ids & delivered, turn_id, "delivered")
        await progress_receipts(db, scope, row_ids - delivered, turn_id, "interrupted" if interrupted else "completed")
    # NOT INDEXED 保留整数主键查找，避免优化器按 scope 索引扫描整段历史。
    await db.execute(
        "UPDATE conversation_messages NOT INDEXED SET reply_pending=0 "
        "WHERE scope_type=? AND scope_id=? AND reply_pending=1 AND id IN (SELECT value FROM json_each(?)) "
        "AND NOT EXISTS (SELECT 1 FROM chat_receipts c WHERE c.row_id=conversation_messages.id "
        "AND c.status='running' AND c.turn_id<>? AND ?<>'')",
        (kind, scope_id, json.dumps(list(row_ids)), turn_id, turn_id),
    )


async def attach_receipt(db: aiosqlite.Connection, row_id: int, work: WorkReceipt) -> None:
    """与父消息共用调用方事务，按原登记顺序保留有界的操作预览。"""
    count_row = await (await db.execute(
        "SELECT count(*) FROM reply_tool_journal WHERE scope_key=?", (work.scope,),
    )).fetchone()
    count = int(required_row(count_row)[0])
    summary = work.summary
    coverage = WorkCoverage.INTERRUPTED if work.interrupted else WorkCoverage.OBSERVED
    if count:
        rows = list(await (await db.execute("""
            SELECT tool_name,arguments,result_head,status FROM (
                SELECT * FROM (SELECT * FROM reply_tool_journal WHERE scope_key=? ORDER BY id LIMIT 32)
                UNION SELECT * FROM (SELECT * FROM reply_tool_journal WHERE scope_key=? ORDER BY id DESC LIMIT 32)
            ) ORDER BY id
        """, (work.scope, work.scope))).fetchall())
        lines = []
        omitted = count - len(rows)
        for i, (name, args, result, status) in enumerate(rows, 1):
            if omitted and i == 33:
                lines.append(f"…另有 {omitted} 条未列出…")
            number = i + omitted if i > 32 else i
            lines.append(f"#{number} {name}({args}) [{status}] → {result}")
        summary = f"已登记 {count} 条操作\n" + "\n".join(lines)
    if summary:
        kind, adapter, base, session = parse_entity_scope(work.scope)
        sid = build_scope_id(adapter, base, "#" + session if session else "")
        inputs = await db.execute_fetchall(
            "SELECT m.id FROM conversation_messages m WHERE scope_type=? AND scope_id=? AND role='user' "
            f"AND reply_pending=1 AND memory_excluded=0 AND {VISIBLE_MESSAGE} "
            "AND NOT EXISTS (SELECT 1 FROM chat_receipts c WHERE c.row_id=m.id AND c.status='running' "
            "AND c.turn_id<>? AND ?<>'') AND m.id IN (SELECT value FROM json_each(?)) ORDER BY m.id",
            (kind, sid, work.turn_id, work.turn_id, json.dumps(sorted(work.input_ids))),
        ) if work.input_ids else []
        await db.execute(
            "INSERT INTO reply_work_history(message_row,scope_key,iterations,coverage,summary,input_rows) "
            "VALUES(?,?,?,?,?,?)", (row_id, work.scope, work.iterations, coverage, bounded_text(summary),
                                    json.dumps([r[0] for r in inputs])),
        )
        await db.execute("""
            DELETE FROM reply_work_history WHERE message_row IN (
                SELECT message_row FROM reply_work_history WHERE scope_key=? ORDER BY message_row DESC LIMIT -1 OFFSET ?
            )
        """, (work.scope, HISTORY_DEPTH))
    await acknowledge_inputs(db, work.scope, work.input_ids, turn_id=work.turn_id,
                             delivered=work.delivered, interrupted=work.interrupted)
    if work.checkpoint_ns:
        await consume_checkpoint(db, work.scope)
    else:
        await db.execute("UPDATE reply_checkpoints SET phase='settled' WHERE scope_key=?", (work.scope,))


async def recent_work(db: aiosqlite.Connection, scope: str, turns: int, *, row_id: int = 0) -> list[WorkRecord]:
    """从当前卷核对父行，旧会话只有原摘要时提供带来源的有界片段。"""
    kind, adapter, base, session = parse_entity_scope(scope)
    if not kind or not base:
        return []
    sid = build_scope_id(adapter, base, "#" + session if session else "")
    limit = max(1, min(HISTORY_DEPTH, turns))
    # 两个读取入口均先缩小范围，再按真实消息行号合并。历史窗口只用于已写过的简版。
    if row_id:
        condition = " AND m.id=?"
        key: tuple = (row_id,)
    else:
        condition = ""
        key = ()
    rows = await (await db.execute(f"""
        WITH history AS (
            SELECT id,ts_ns,role,content FROM conversation_messages AS m
            WHERE scope_type=? AND scope_id=? AND {VISIBLE_MESSAGE} {condition} ORDER BY ts_ns DESC LIMIT 160
        ), settled AS (
            SELECT m.id,m.ts_ns,w.iterations,w.coverage,w.summary FROM reply_work_history w
            JOIN conversation_messages m ON m.id=w.message_row
            WHERE w.scope_key=? AND m.scope_type=? AND m.scope_id=? AND m.role='system' AND {VISIBLE_MESSAGE} {condition}
        )
        SELECT * FROM settled UNION ALL
        SELECT h.id,h.ts_ns,0,'summary',h.content FROM history h
        WHERE h.role='system' AND substr(h.content,1,?)=?
        AND NOT EXISTS (SELECT 1 FROM settled s WHERE s.id=h.id)
        ORDER BY 1 DESC LIMIT ?
    """, (kind, sid, *key, scope, kind, sid, *key, len(EXECUTION_HEADER), EXECUTION_HEADER, limit))).fetchall()
    records: list[WorkRecord] = []
    for row in rows:
        request = follow_up = ""
        if row[3] != WorkCoverage.SUMMARY and not row_id:
            request, follow_up = await _dialogue_evidence(db, kind, sid, scope, row[0])
        records.append(WorkRecord(row[0], row[1], row[2], WorkCoverage(row[3]), row[4], request, follow_up))
    return records


async def _dialogue_evidence(
    db: aiosqlite.Connection, kind: str, sid: str, scope: str, parent: int,
) -> tuple[str, str]:
    """回查当前仍可见的触发原文和下一轮之前的反馈，先后关系不代表用户已经验收。"""
    rows = await db.execute_fetchall(f"""
        WITH work AS (SELECT input_rows FROM reply_work_history WHERE message_row=? AND scope_key=?),
        next_work AS (SELECT MIN(message_row) AS boundary FROM reply_work_history WHERE scope_key=? AND message_row>?),
        requests AS (
            SELECT id,content,0 AS later FROM conversation_messages AS m
            WHERE scope_type=? AND scope_id=? AND role='user' AND memory_excluded=0 AND {VISIBLE_MESSAGE}
              AND id IN (SELECT value FROM json_each((SELECT input_rows FROM work))) ORDER BY id DESC LIMIT 4
        ), replies AS (
            SELECT id,content,1 AS later FROM conversation_messages AS m
            WHERE scope_type=? AND scope_id=? AND role='user' AND memory_excluded=0 AND {VISIBLE_MESSAGE}
              AND id>? AND id<COALESCE((SELECT boundary FROM next_work), 9223372036854775807)
            ORDER BY id DESC LIMIT 4
        )
        SELECT * FROM requests UNION ALL SELECT * FROM replies ORDER BY id
    """, (parent, scope, scope, parent, kind, sid, kind, sid, parent))

    def excerpt(later: bool) -> str:
        return bounded_text("\n".join(f"#{rid} {text}" for rid, text, after in rows if bool(after) == later), 800)

    return excerpt(False), excerpt(True)
