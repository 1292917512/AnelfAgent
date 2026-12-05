"""工作流 journal — SQLite 断点恢复的唯一事实源。

写入纪律（对齐成熟 journal 设计，是断点恢复正确性的全部前提）：

- **准入与派发分离**：步骤先落 pending，工具通过权限检查后持久化 dispatched
  再调用；无终态回执的 dispatched/unknown 不代表工具未执行。
- **终态一笔写**：run 的终态与结算袋（stop_reason/failure/result/
  finished_at）一条 UPDATE 写完——分两条会开出「completed 但无 result」
  的崩溃窗口；翻回非终态（resume）同笔清空结算袋。
- **事件单调序**：sequence 在写锁内从 0 起递增；run-settled 与运行终态在同一事务提交。

恢复语义（engine 消费）：

- 同 run 续跑（resume）：completed 行以 input_hash 防御性比对后缓存
  结算（不重付费）；running 行按派发事实恢复；failed 行复现失败。
- 修订运行读取每步最新尝试，不能用早先的成功掩盖后续失败或未知效果。
  完整结果与展示预览分离；脱敏结果不得冒充可恢复的完整回执。
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Dict, List, Optional

import aiosqlite

from core.log import log
from core.path import ConfigPaths
from core.sqlite_utils import required_row

RUNNING = "running"
COMPLETED = "completed"
FAILED = "failed"
STOPPED = "stopped"
TERMINAL_RUN_STATUSES = (COMPLETED, FAILED, STOPPED)

NODE_RUNNING = "running"
NODE_COMPLETED = "completed"
NODE_FAILED = "failed"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS workflow_definition (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    spec_json TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS workflow_run (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    spec_json TEXT NOT NULL,
    spec_hash TEXT NOT NULL,
    scope TEXT NOT NULL DEFAULT '',
    parent_run_id TEXT,
    status TEXT NOT NULL CHECK(status IN ('running','completed','failed','stopped')),
    stop_reason TEXT,
    failure_json TEXT,
    result_json TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    finished_at REAL
);
CREATE INDEX IF NOT EXISTS workflow_run_updated_idx ON workflow_run(updated_at DESC);

CREATE TABLE IF NOT EXISTS workflow_node (
    run_id TEXT NOT NULL,
    step_key TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('ask','tool','repair')),
    status TEXT NOT NULL CHECK(status IN ('running','completed','failed')),
    input_hash TEXT NOT NULL,
    input_json TEXT,
    result_text TEXT,
    error_text TEXT,
    delegation_id TEXT,
    usage_json TEXT,
    dispatch_state TEXT NOT NULL DEFAULT 'unknown',
    replay_safe INTEGER NOT NULL DEFAULT 0,
    result_complete INTEGER NOT NULL DEFAULT 0,
    result_origin TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (run_id, step_key, ordinal)
);

CREATE TABLE IF NOT EXISTS workflow_event (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    ts REAL NOT NULL,
    UNIQUE (run_id, sequence)
);
"""


def _row_to_dict(row: aiosqlite.Row) -> Dict[str, Any]:
    return {key: row[key] for key in row.keys()}


class WorkflowJournal:
    """工作流 journal（单连接 + 写锁；WAL；测试可用 db_path 覆盖）。"""

    def __init__(self, db_path: Optional[str] = None) -> None:
        self._db_path = db_path or ConfigPaths.WORKFLOW_DB
        self._conn: Optional[aiosqlite.Connection] = None
        self._conn_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._closed = False

    async def _get_db(self) -> aiosqlite.Connection:
        if self._closed:
            raise RuntimeError("工作流 journal 已关闭")
        async with self._conn_lock:
            if self._closed:
                raise RuntimeError("工作流 journal 已关闭")
            if self._conn is not None:
                return self._conn
            import os

            os.makedirs(os.path.dirname(os.path.abspath(self._db_path)) or ".", exist_ok=True)
            db = await aiosqlite.connect(self._db_path)
            try:
                await db.execute("PRAGMA journal_mode=WAL;")
                await db.execute("PRAGMA synchronous=FULL;")
                await db.execute("PRAGMA busy_timeout=5000;")
                db.row_factory = aiosqlite.Row
                await db.executescript(_SCHEMA)
                await self._migrate_nodes(db)
                await self._repair_settlement_events(db)
                await db.commit()
            except BaseException:
                await db.close()
                raise
            self._conn = db
            return db

    @staticmethod
    async def _repair_settlement_events(db: aiosqlite.Connection) -> None:
        """按已落盘的终态和时间补齐旧运行缺失的末事件，不触发执行或通知。"""
        await db.execute(
            "INSERT INTO workflow_event (run_id, sequence, type, payload_json, ts)"
            " SELECT r.id, COALESCE(e.sequence, -1) + 1, 'run-settled',"
            " CASE WHEN r.stop_reason IS NULL THEN json_object('status', r.status)"
            " ELSE json_object('status', r.status, 'stop_reason', r.stop_reason) END,"
            " COALESCE(r.finished_at, r.updated_at)"
            " FROM workflow_run r LEFT JOIN workflow_event e ON e.id = ("
            " SELECT id FROM workflow_event WHERE run_id = r.id ORDER BY sequence DESC LIMIT 1)"
            " WHERE r.status != 'running' AND (e.type IS NOT 'run-settled' OR e.ts < r.finished_at"
            " OR CASE WHEN json_valid(e.payload_json) THEN"
            " json_extract(e.payload_json, '$.status') IS NOT r.status OR"
            " NULLIF(json_extract(e.payload_json, '$.stop_reason'), '') IS NOT NULLIF(r.stop_reason, '')"
            " ELSE 1 END)")

    @staticmethod
    async def _migrate_nodes(db: aiosqlite.Connection) -> None:
        """保留旧回执；旧格式未记录派发事实，不能推断为尚未执行。"""
        async with db.execute("PRAGMA table_info(workflow_node)") as cursor:
            columns = {str(row["name"]) for row in await cursor.fetchall()}
        additions = {
            "dispatch_state": "TEXT NOT NULL DEFAULT 'unknown'",
            "replay_safe": "INTEGER NOT NULL DEFAULT 0",
            "result_complete": "INTEGER NOT NULL DEFAULT 0",
            "result_origin": "TEXT",
        }
        for name, definition in additions.items():
            if name not in columns:
                await db.execute(f"ALTER TABLE workflow_node ADD COLUMN {name} {definition}")
        if "result_complete" not in columns:
            # 旧格式原文最多 16000 字符，超长值含截断标记，不可恢复原 JSON。
            await db.execute(
                "UPDATE workflow_node SET result_complete = 1"
                " WHERE result_text IS NOT NULL AND length(result_text) <= 16000")

    async def aclose(self) -> None:
        async with self._conn_lock:
            self._closed = True
            if self._conn is not None:
                await self._conn.close()
                self._conn = None

    # ------------------------------------------------------------------
    # 可复用定义（运行保存独立规格快照）
    # ------------------------------------------------------------------

    async def save_definition(self, workflow_id: str, name: str, spec_json: str,
                              *, create: bool) -> None:
        db = await self._get_db()
        now = time.time()
        async with self._write_lock:
            if create:
                await db.execute(
                    "INSERT INTO workflow_definition (id, name, spec_json, created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (workflow_id, name, spec_json, now, now),
                )
            else:
                cur = await db.execute(
                    "UPDATE workflow_definition SET name = ?, spec_json = ?, updated_at = ? WHERE id = ?",
                    (name, spec_json, now, workflow_id),
                )
                if not cur.rowcount:
                    await db.rollback()
                    raise ValueError(f"工作流定义不存在: {workflow_id}")
            await db.commit()

    async def get_definition(self, workflow_id: str) -> Dict[str, Any]:
        db = await self._get_db()
        async with db.execute("SELECT * FROM workflow_definition WHERE id = ?", (workflow_id,)) as cur:
            row = await cur.fetchone()
        if row is None:
            raise ValueError(f"工作流定义不存在: {workflow_id}")
        item = _row_to_dict(row)
        item["workflow_id"] = item.pop("id")
        item["spec"] = json.loads(item.pop("spec_json"))
        return item

    async def list_definitions(self, limit: int = 30, offset: int = 0) -> List[Dict[str, Any]]:
        db = await self._get_db()
        async with db.execute(
                "SELECT id AS workflow_id, name, created_at, updated_at FROM workflow_definition"
                " ORDER BY updated_at DESC, id LIMIT ? OFFSET ?", (limit, offset)) as cur:
            return [_row_to_dict(row) for row in await cur.fetchall()]

    async def delete_definition(self, workflow_id: str) -> None:
        db = await self._get_db()
        async with self._write_lock:
            cur = await db.execute("DELETE FROM workflow_definition WHERE id = ?", (workflow_id,))
            await db.commit()
            if not cur.rowcount:
                raise ValueError(f"工作流定义不存在: {workflow_id}")

    # ------------------------------------------------------------------
    # run
    # ------------------------------------------------------------------

    async def create_run(
            self, run_id: str, name: str, spec_json: str, spec_hash: str,
            scope: str, parent_run_id: str = "",
    ) -> None:
        db = await self._get_db()
        now = time.time()
        async with self._write_lock:
            await db.execute(
                "INSERT INTO workflow_run (id, name, spec_json, spec_hash, scope,"
                " parent_run_id, status, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (run_id, name, spec_json, spec_hash, scope,
                 parent_run_id or None, RUNNING, now, now),
            )
            await db.commit()

    async def get_run(self, run_id: str) -> Optional[Dict[str, Any]]:
        db = await self._get_db()
        async with self._write_lock, db.execute("SELECT * FROM workflow_run WHERE id = ?", (run_id,)) as cur:
            row = await cur.fetchone()
        return _row_to_dict(row) if row is not None else None

    async def settle_run(
            self, run_id: str, status: str, *, stop_reason: str = "",
            failure: Optional[Dict[str, Any]] = None,
            result: Optional[Dict[str, Any]] = None,
            event_detail: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """仅结算仍在运行的 run；运行表与末事件在同一事务提交。"""
        if status not in TERMINAL_RUN_STATUSES:
            raise ValueError(f"非法 run 终态: {status}")
        db = await self._get_db()
        async with self._write_lock:
            now = time.time()
            try:
                cur = await db.execute(
                    "UPDATE workflow_run SET status = ?, stop_reason = ?, failure_json = ?,"
                    " result_json = ?, finished_at = ?, updated_at = ? WHERE id = ? AND status = ?",
                    (status, stop_reason or None,
                     json.dumps(failure, ensure_ascii=False) if failure is not None else None,
                     json.dumps(result, ensure_ascii=False) if result is not None else None,
                     now, now, run_id, RUNNING))
                if cur.rowcount:
                    payload = {**(event_detail or {}), "status": status}
                    if stop_reason:
                        payload["stop_reason"] = stop_reason
                    await self._insert_event(db, run_id, "run-settled", payload, now)
                await db.commit()
                return cur.rowcount > 0
            except BaseException:
                await db.rollback()
                raise

    async def reopen_run(self, run_id: str) -> bool:
        """续跑开账：翻回 running 并同笔清空结算袋（缺一即出脏终态）。"""
        db = await self._get_db()
        async with self._write_lock:
            cur = await db.execute(
                "UPDATE workflow_run SET status = ?, stop_reason = NULL, failure_json = NULL,"
                " result_json = NULL, finished_at = NULL, updated_at = ?"
                " WHERE id = ? AND status = ?",
                (RUNNING, time.time(), run_id, STOPPED),
            )
            await db.commit()
            return cur.rowcount > 0

    async def list_runs(self, limit: int = 30, offset: int = 0) -> List[Dict[str, Any]]:
        db = await self._get_db()
        sql = "SELECT id, name, status, stop_reason, scope, parent_run_id, spec_hash," \
              " created_at, updated_at, finished_at FROM workflow_run" \
              " ORDER BY updated_at DESC, id LIMIT ? OFFSET ?"
        async with self._write_lock, db.execute(sql, (max(1, limit), max(0, offset))) as cur:
            rows = await cur.fetchall()
        return [_row_to_dict(r) for r in rows]

    async def list_non_terminal_runs(self) -> List[Dict[str, Any]]:
        """崩溃残留（永远停在 running 的 run）；启动收敛用。"""
        db = await self._get_db()
        async with self._write_lock, db.execute(
                "SELECT * FROM workflow_run WHERE status = 'running'") as cur:
            rows = await cur.fetchall()
        return [_row_to_dict(r) for r in rows]

    # ------------------------------------------------------------------
    # node
    # ------------------------------------------------------------------

    async def admit_node(
            self, run_id: str, step_key: str, ordinal: int, kind: str,
            input_hash: str, input_json: str = "",
    ) -> None:
        """步骤准入（先落 running 再派发；已存在则更新 input 与时间）。"""
        db = await self._get_db()
        now = time.time()
        async with self._write_lock:
            await db.execute(
                "INSERT INTO workflow_node (run_id, step_key, ordinal, kind, status,"
                " input_hash, input_json, dispatch_state, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, 'running', ?, ?, 'pending', ?, ?)"
                " ON CONFLICT(run_id, step_key, ordinal) DO UPDATE SET"
                " input_hash = excluded.input_hash, input_json = excluded.input_json,"
                " updated_at = excluded.updated_at",
                (run_id, step_key, ordinal, kind, input_hash, input_json, now, now),
            )
            await db.commit()

    async def mark_dispatched(self, run_id: str, step_key: str, ordinal: int, *, replay_safe: bool) -> None:
        """工具调用前提交派发意图和重放策略；提交失败时不得执行工具。"""
        db = await self._get_db()
        async with self._write_lock:
            cursor = await db.execute(
                "UPDATE workflow_node SET dispatch_state = 'dispatched', replay_safe = ?, updated_at = ?"
                " WHERE run_id = ? AND step_key = ? AND ordinal = ? AND status = 'running'",
                (int(replay_safe), time.time(), run_id, step_key, ordinal),
            )
            if cursor.rowcount != 1:
                await db.rollback()
                raise ValueError(f"工作流工具派发缺少在途节点: {run_id}/{step_key}/{ordinal}")
            await db.commit()

    async def mark_accepted(self, run_id: str, step_key: str, ordinal: int, receipt: str, *, complete: bool) -> None:
        """保留受理回执供等待或续接；节点仍在运行，后续步骤尚不可使用其结果。"""
        db = await self._get_db()
        async with self._write_lock:
            cursor = await db.execute(
                "UPDATE workflow_node SET dispatch_state='accepted', result_text=?, result_complete=?, updated_at=?"
                " WHERE run_id=? AND step_key=? AND ordinal=? AND status='running'",
                (receipt, int(complete), time.time(), run_id, step_key, ordinal),
            )
            if cursor.rowcount != 1:
                await db.rollback()
                raise ValueError(f"工具受理回执缺少在途节点: {run_id}/{step_key}/{ordinal}")
            await db.commit()

    async def settle_node(
            self, run_id: str, step_key: str, ordinal: int, *,
            result_text: str = "", error_text: str = "",
            delegation_id: str = "", usage: Optional[Dict[str, Any]] = None,
            result_complete: bool = True, outcome_unknown: bool = False,
            result_origin: str = "",
    ) -> None:
        """步骤终态（completed/error 二选一由 error_text 是否非空决定）。"""
        db = await self._get_db()
        status = NODE_FAILED if error_text else NODE_COMPLETED
        async with self._write_lock:
            await db.execute(
                "UPDATE workflow_node SET status = ?, result_text = ?, error_text = ?,"
                " delegation_id = ?, usage_json = ?, result_complete = ?, dispatch_state = ?, result_origin = ?, updated_at = ?"
                " WHERE run_id = ? AND step_key = ? AND ordinal = ?",
                (status, result_text, error_text or None, delegation_id or None,
                 json.dumps(usage, ensure_ascii=False) if usage else None,
                 int(result_complete), "unknown" if outcome_unknown else "settled",
                 result_origin or f"{run_id}/{step_key}/{ordinal}",
                 time.time(), run_id, step_key, ordinal),
            )
            await db.commit()

    async def get_node(self, run_id: str, step_key: str, ordinal: int) -> Optional[Dict[str, Any]]:
        db = await self._get_db()
        async with db.execute(
                "SELECT * FROM workflow_node WHERE run_id = ? AND step_key = ? AND ordinal = ?",
                (run_id, step_key, ordinal)) as cur:
            row = await cur.fetchone()
        return _row_to_dict(row) if row is not None else None

    async def latest_nodes(self, run_id: str) -> Dict[str, Dict[str, Any]]:
        """每 step_key 的最大 ordinal 行（同 run 续跑的重放事实源）。"""
        db = await self._get_db()
        async with db.execute(
                "SELECT n.* FROM workflow_node n JOIN ("
                "  SELECT step_key, MAX(ordinal) AS mo FROM workflow_node"
                "  WHERE run_id = ? GROUP BY step_key"
                ") m ON n.run_id = ? AND n.step_key = m.step_key AND n.ordinal = m.mo",
                (run_id, run_id)) as cur:
            rows = await cur.fetchall()
        return {_row_to_dict(r)["step_key"]: _row_to_dict(r) for r in rows}

    async def next_ordinal(self, run_id: str, step_key: str) -> int:
        """该步骤的下一个执行序号（重试/门控轮次各占一档）。"""
        db = await self._get_db()
        async with db.execute(
                "SELECT COALESCE(MAX(ordinal), 0) AS mo FROM workflow_node"
                " WHERE run_id = ? AND step_key = ?", (run_id, step_key)) as cur:
            row = await cur.fetchone()
        return int(row["mo"]) + 1 if row is not None else 0

    async def nodes_of_run(self, run_id: str) -> List[Dict[str, Any]]:
        """run 全部节点（按 key、ordinal 排序；详情页数据源）。"""
        db = await self._get_db()
        async with db.execute(
                "SELECT * FROM workflow_node WHERE run_id = ?"
                " ORDER BY step_key, ordinal", (run_id,)) as cur:
            rows = await cur.fetchall()
        return [_row_to_dict(r) for r in rows]

    # ------------------------------------------------------------------
    # event
    # ------------------------------------------------------------------

    async def append_event(self, run_id: str, event_type: str,
                           payload: Optional[Dict[str, Any]] = None) -> int:
        """追加事件（写锁内 max+1 分配单调序；返回 sequence）。"""
        db = await self._get_db()
        async with self._write_lock:
            try:
                sequence = await self._insert_event(db, run_id, event_type, payload or {}, time.time())
                await db.commit()
                return sequence
            except BaseException:
                await db.rollback()
                raise

    @staticmethod
    async def _insert_event(db: aiosqlite.Connection, run_id: str, event_type: str,
                            payload: Dict[str, Any], ts: float) -> int:
        cur = await db.execute(
            "INSERT INTO workflow_event (run_id, sequence, type, payload_json, ts)"
            " SELECT ?, COALESCE(MAX(sequence), -1) + 1, ?, ?, ? FROM workflow_event"
            " WHERE run_id = ?",
            (run_id, event_type, json.dumps(payload, ensure_ascii=False), ts, run_id))
        async with db.execute("SELECT sequence FROM workflow_event WHERE id = ?", (cur.lastrowid,)) as inserted:
            return int(required_row(await inserted.fetchone())[0])

    async def list_events(self, run_id: str, after_sequence: int = -1,
                          limit: int = 200, *, latest: bool = False) -> List[Dict[str, Any]]:
        db = await self._get_db()
        order = "DESC" if latest else "ASC"
        async with self._write_lock, db.execute(
                "SELECT sequence, type, payload_json, ts FROM workflow_event"
                f" WHERE run_id = ? AND sequence > ? ORDER BY sequence {order} LIMIT ?",
                (run_id, after_sequence, max(1, limit))) as cur:
            rows = await cur.fetchall()
        events: List[Dict[str, Any]] = []
        for row in rows:
            item = _row_to_dict(row)
            try:
                item["payload"] = json.loads(item.pop("payload_json") or "{}")
            except ValueError:
                item["payload"] = {}
            events.append(item)
        return list(reversed(events)) if latest else events

    # ------------------------------------------------------------------
    # retention
    # ------------------------------------------------------------------

    async def purge_expired(self, days: int, *, protected_ids: List[str] | None = None) -> int:
        """清理超期终态 run（连带节点与事件；幂等）。"""
        if days <= 0:
            return 0
        return await self.cleanup_runs(days, include_stopped=True, protected_ids=protected_ids)

    async def delete_run(self, run_id: str) -> None:
        """删除终态运行及其节点、事件；仍被运行/续跑引用的源运行拒绝删除。"""
        db = await self._get_db()
        async with self._write_lock:
            async with db.execute("SELECT status FROM workflow_run WHERE id = ?", (run_id,)) as cur:
                run = await cur.fetchone()
            if run is None:
                raise ValueError(f"工作流运行不存在: {run_id}")
            if run["status"] == RUNNING:
                raise ValueError("运行中的工作流不能删除，请先停止并等待结算")
            async with db.execute(
                    "SELECT id FROM workflow_run WHERE parent_run_id = ?"
                    " AND status IN ('running', 'stopped') LIMIT 1", (run_id,)) as cur:
                if await cur.fetchone() is not None:
                    raise ValueError("该运行仍被运行中或可续跑的修订引用，请先处理这些修订")
            await self._delete_run_rows(db, [run_id])

    async def cleanup_runs(self, days: int = 30, *, include_stopped: bool = False,
                           protected_ids: List[str] | None = None) -> int:
        """清理指定天数以前的终态运行；0 表示全部，默认保留可续跑记录。"""
        if days < 0:
            raise ValueError("保留天数不能为负数")
        db = await self._get_db()
        cutoff = float("inf") if days == 0 else time.time() - days * 86400
        protected = protected_ids or []
        placeholders = ",".join("?" for _ in protected) or "NULL"
        async with self._write_lock:
            async with db.execute(
                    "WITH RECURSIVE protected(id) AS ("
                    " SELECT id FROM workflow_run WHERE status = 'running'"
                    f" OR id IN ({placeholders})"
                    " OR (status = 'stopped' AND (? = 0 OR finished_at IS NULL OR finished_at >= ?))"
                    " UNION SELECT r.parent_run_id FROM workflow_run r JOIN protected p ON r.id = p.id"
                    " WHERE r.parent_run_id IS NOT NULL)"
                    " SELECT id FROM workflow_run WHERE status != 'running'"
                    " AND (? OR status != 'stopped') AND finished_at < ?"
                    " AND id NOT IN (SELECT id FROM protected)",
                    (*protected, include_stopped, cutoff, include_stopped, cutoff)) as cur:
                ids = [str(row["id"]) for row in await cur.fetchall()]
            await self._delete_run_rows(db, ids)
        if ids:
            log(f"工作流 journal 清理: {len(ids)} 个 run", "DEBUG", tag="工作流")
        return len(ids)

    async def _delete_run_rows(self, db: aiosqlite.Connection, run_ids: List[str]) -> None:
        """调用方持有写锁，三表在同一事务中清理，失败或取消时回滚。"""
        try:
            params = [(run_id,) for run_id in run_ids]
            await db.executemany("DELETE FROM workflow_node WHERE run_id = ?", params)
            await db.executemany("DELETE FROM workflow_event WHERE run_id = ?", params)
            await db.executemany("DELETE FROM workflow_run WHERE id = ?", params)
            await db.commit()
        except BaseException:
            await db.rollback()
            raise
