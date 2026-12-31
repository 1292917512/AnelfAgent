from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, AsyncIterator, NotRequired, Optional, TypedDict, Unpack

import aiosqlite

from agent.messages import build_entity_scope
from agent.messages.media import MediaMessage
from agent.messages.revision import MessageRevision
from agent.storage.session_state import SessionState, accept_message, init_session_state
from agent.vector_space import VectorIndex, VectorSource, vector_sizes
from core.log import log
from core.sqlite_utils import escape_like
from core.tags import etag_all, get_time_tag, tag_label

from . import conversation_maintenance, message_index
from .conversation_search import ConversationSearch
from .conversation_visibility import (
    CANCELLED,
    PENDING_RECEIPT,
    VISIBLE_MESSAGE,
    fetch_window,
    invalidate_summary,
    redirect_material,
    window_count,
)
from .profile_store import ProfileStore, init_profile_operations, profile_revision
from .work_history import (
    WorkReceipt,
    WorkRecord,
    accept_settlement,
    acknowledge_inputs,
    attach_receipt,
    consume_checkpoint,
    init_work_history,
    recent_work,
)

if TYPE_CHECKING:
    from agent.memory.embedding import Embedder

# 连接健康检查节流间隔（秒）：避免每次 _get_db 都执行 SELECT 1
_HEALTH_CHECK_INTERVAL = 30.0
_LIVE_SCOPES = 128
_LIVE_MESSAGES = 256
_LIVE_CHARS = 256_000


def _without_arrival_time(content: str, ts_ns: int) -> str:
    """只移除可信前缀中与入库时间对应的到达和延迟时间标签，保留正文里的所有标签。"""
    offset = 0
    tags = etag_all(content, prefix_only=True)
    for index, (key, value) in enumerate(tags):
        label = tag_label(key, value)
        if key == "time":
            if label == get_time_tag(ts_ns):
                end = offset + len(label)
                # 重投时才超过迟到阈值的原事件仍是同一条来信。
                if index + 1 < len(tags) and tags[index + 1][0] == "sent_at":
                    end += len(tag_label(*tags[index + 1]))
                return content[:offset] + content[end:]
            break
        offset += len(label)
    return content


class ConversationRow(TypedDict):
    id: int
    role: str
    content: str
    ts_ns: int


class _ConversationInsert(TypedDict):
    scope_type: str
    scope_id: str
    role: str
    content: str
    ts_ns: NotRequired[int | None]
    adapter_key: NotRequired[str]
    trigger_mind: NotRequired[bool]
    message_id: NotRequired[str]
    message_ids: NotRequired[tuple[str, ...]]
    reply_to: NotRequired[str]
    source_ts_ns: NotRequired[int]
    revision: NotRequired[MessageRevision | None]
    media: NotRequired[MediaMessage | None]
    work: NotRequired[WorkReceipt | None]
    deduplicate_notice: NotRequired[bool]


@dataclass
class _ConversationWindow:
    rows: list[ConversationRow]
    floor_id: int = 0
    floor_ts: int = 0

    def trim(self) -> None:
        """限制记录数与文本体积，保留被淘汰记录的水位供落后读者补读。"""
        chars = 0
        start = len(self.rows)
        for row in reversed(self.rows):
            if len(self.rows) - start >= _LIVE_MESSAGES or chars + len(row["content"]) > _LIVE_CHARS:
                break
            chars += len(row["content"])
            start -= 1
        if start:
            self.floor_id = max(self.floor_id, self.rows[start - 1]["id"])
            self.floor_ts = max(self.floor_ts, *(row["ts_ns"] for row in self.rows[:start]))
            del self.rows[:start]


def _register_volume() -> None:
    from core.storage_volume import VolumeDescriptor, VolumeKind, main_sqlite_path, register_volume

    register_volume(VolumeDescriptor(
        volume_id="agent",
        name="会话主库",
        description="会话消息 / 实体画像 / 身份别名 / 待办任务",
        kind=VolumeKind.SQLITE,
        default_path=main_sqlite_path,
        env_override="ANELF_BOT_SQLITE_PATH",
    ))


_register_volume()


class SqliteBackend:
    """SQLite 后端（异步，持久连接）。"""

    def __init__(self, db_path: Optional[str] = None, *, embedder: VectorSource | None = None) -> None:
        from core.storage_volume import get_volume_registry

        self.db_path = db_path or get_volume_registry().resolve_path("agent")
        get_volume_registry().mark_active("agent", self.db_path)
        self._db: Optional[aiosqlite.Connection] = None
        self._initialized = False
        self._scope_migrated = False
        self._scope_migrate_retry_after = 0.0
        self._conn_lock = asyncio.Lock()
        self._scope_migrate_attempts = 0
        # 写串行锁：单连接所有写共享一个事务上下文——无锁时一条路径的
        # commit/rollback 会连坐其他路径的半成品（迁移 rollback 吞在途消息、
        # 并发 commit 截断多语句删除）。所有写路径统一经 _write_tx 持锁
        self._write_lock = asyncio.Lock()
        self._conversation_windows: OrderedDict[tuple[str, str], _ConversationWindow] = OrderedDict()
        self._conversation_generation = 0
        self._last_health_check = 0.0
        self._vectors = VectorIndex(embedder)
        self._search = ConversationSearch(self._get_db)
        self.sessions = SessionState(self._get_db, self._write_tx, self.invalidate_conversation_windows)
        self.profiles = ProfileStore(self._get_db, self._write_tx)
        self._register_embedding_backlog()

    def _register_embedding_backlog(self) -> None:
        """向 embedding worker 挂接对话消息 backlog（worker 未就绪时挂起，不影响构造）。"""
        try:
            from agent.memory.embedding import register_embedding_backlog
            register_embedding_backlog("conversations", self._conversation_backfill)
        except Exception as exc:
            log(f"对话 embedding backlog 注册失败: {exc}", "DEBUG")

    async def _conversation_backfill(self, embedder: Embedder, batch_size: int) -> int:
        """EmbeddingWorker backlog 处理器：按配置批量回填对话消息向量。"""
        from core.config import get_config_int
        conv_batch = get_config_int("conv_recall_backfill_batch", batch_size)
        max_age_days = get_config_int("conv_embed_backfill_days", 30)
        return await self.backfill_conversation_embeddings(
            embedder,
            batch_size=conv_batch,
            max_age_days=max_age_days,
        )

    _SCOPE_MIGRATE_MAX_ATTEMPTS = 5

    async def _retry_scope_migration(self, db: aiosqlite.Connection) -> None:
        """scope 迁移尝试：失败不置完成标志，60s 退避后在后续周期重试。

        避免迁移失败（如备份磁盘满）后旧格式数据在本进程内永久不可见、
        必须重启才能恢复。自身不抛异常。重试有上限：PK 冲突类数据异常
        （新旧格式行并存）不会自愈，超限后停止循环并响亮报错，
        指引人工处理（自动合并有数据丢失风险，不做）。
        """
        if self._scope_migrated or time.monotonic() < self._scope_migrate_retry_after:
            return
        from agent.storage.scope_migrate import get_legacy_adapter, migrate_main_db_scopes
        try:
            # 迁移在共享活动连接上执行且失败时整体 rollback——必须持写锁，
            # 保证没有其他协程的写事务在途，否则 rollback 会连坐正常流量
            async with self._write_lock:
                await migrate_main_db_scopes(db, self.db_path, get_legacy_adapter())
                self.invalidate_conversation_windows()
            self._scope_migrated = True
        except Exception as exc:
            self._scope_migrate_attempts += 1
            if self._scope_migrate_attempts >= self._SCOPE_MIGRATE_MAX_ATTEMPTS:
                log(
                    f"scope 迁移连续 {self._scope_migrate_attempts} 次失败，停止重试: {exc}。"
                    "旧格式数据当前不可见，请检查 .pre-scope-migration.bak 备份并人工处理",
                    "ERROR",
                )
                self._scope_migrate_retry_after = float("inf")
                return
            log(f"scope 迁移失败（60s 后重试，备份可恢复）: {exc}", "ERROR")
            self._scope_migrate_retry_after = time.monotonic() + 60.0

    async def _get_db(self) -> aiosqlite.Connection:
        """获取持久连接，首次调用时创建并初始化表结构。

        用 asyncio.Lock 包裹 check-and-connect，避免并发调用时重复建连竞态；
        健康检查（SELECT 1）按 30s 节流，避免每次调用都探测。
        """
        async with self._conn_lock:
            if self._db is not None:
                now = time.monotonic()
                if now - self._last_health_check < _HEALTH_CHECK_INTERVAL:
                    return self._db
                try:
                    await self._db.execute("SELECT 1")
                    self._last_health_check = now
                except Exception:
                    self.invalidate_conversation_windows()
                    try:
                        await self._db.close()
                    except Exception:
                        log("_get_db 异常已忽略", "DEBUG")
                    self._db = None
                else:
                    await self._retry_scope_migration(self._db)
                    return self._db

            path = Path(self.db_path)
            path.parent.mkdir(parents=True, exist_ok=True)

            db = await aiosqlite.connect(self.db_path)
            try:
                await self._initialize_connection(db)
            except BaseException:
                await db.close()
                raise

            self._db = db
            self._last_health_check = time.monotonic()
            return db

    async def _initialize_connection(self, db: aiosqlite.Connection) -> None:
        """准备连接、创建表并完成迁移；成功后由调用方发布为可用连接。"""
        await db.execute("PRAGMA journal_mode=WAL;")
        await db.execute("PRAGMA synchronous=NORMAL;")
        await db.execute("PRAGMA busy_timeout=5000;")
        await init_profile_operations(db)

        if not self._initialized:
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS conversation_messages (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  scope_type TEXT NOT NULL,
                  scope_id TEXT NOT NULL,
                  role TEXT NOT NULL,
                  content TEXT NOT NULL,
                  ts_ns INTEGER NOT NULL,
                  adapter_key TEXT NOT NULL DEFAULT '',
                  trigger_mind INTEGER NOT NULL DEFAULT 1,
                  reply_pending INTEGER NOT NULL DEFAULT 0,
                  embedding_blob BLOB
                );
                """
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_conversation_scope_ts "
                "ON conversation_messages(scope_type, scope_id, ts_ns);"
            )
            # SQLite 二级索引末尾隐含 rowid。按入库序读取时不能在它之前夹入时间列。
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_conversation_scope_row "
                "ON conversation_messages(scope_type, scope_id);"
            )
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS entity_profile (
                  scope_type TEXT NOT NULL,
                  scope_id TEXT NOT NULL,
                  personality TEXT,
                  updated_ts_ns INTEGER NOT NULL DEFAULT 0,
                  conv_num INTEGER NOT NULL DEFAULT 0,
                  conv_update_num INTEGER NOT NULL DEFAULT 0,
                  PRIMARY KEY(scope_type, scope_id)
                );
                """
            )
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS entity_alias (
                  scope_type TEXT NOT NULL,
                  scope_id TEXT NOT NULL,
                  primary_scope_type TEXT NOT NULL,
                  primary_scope_id TEXT NOT NULL,
                  created_ts_ns INTEGER NOT NULL DEFAULT 0,
                  PRIMARY KEY(scope_type, scope_id)
                );
                """
            )
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS pending_tasks (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  scope TEXT NOT NULL,
                  kind TEXT NOT NULL,
                  payload_json TEXT NOT NULL DEFAULT '{}',
                  ts_ns INTEGER NOT NULL
                );
                """
            )
            # 回复检查点（崩溃尾部修复）：think_loop 进行中按 scope 写一行，
            # 正常/协作中断结束在 finally 清除；进程崩溃/SIGKILL 残留的行，
            # 下次启动由 recover_interrupted 扫描并向会话注入"上次被中断"元消息
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS reply_checkpoints (
                  scope_key TEXT PRIMARY KEY,
                  adapter_key TEXT NOT NULL DEFAULT '',
                  phase TEXT NOT NULL DEFAULT '',
                  iteration INTEGER NOT NULL DEFAULT 0,
                  started_ns INTEGER NOT NULL
                );
                """
            )
            # 主回复工具日志（崩溃尾部账本）：REPLY 模式逐调用追加，
            # 收束清除；崩溃残留的行随检查点恢复一并渲染注入——
            # 模型据此知道上次执行到哪，不再对已发生的副作用盲试
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS reply_tool_journal (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  scope_key TEXT NOT NULL,
                  tool_name TEXT NOT NULL,
                  arguments TEXT NOT NULL DEFAULT '',
                  result_head TEXT NOT NULL DEFAULT '',
                  status TEXT NOT NULL DEFAULT 'ok',
                  recorded_ns INTEGER NOT NULL
                );
                """
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_reply_tool_journal_scope "
                "ON reply_tool_journal(scope_key, id)"
            )
            await init_work_history(db)
            # 会话级用量统计（增量累加账本）：per-scope 累计 LLM 调用与 token
            # 用量，complete_reply / 每 N 次调用经 upsert_scope_usage 累加写入
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS scope_usage (
                  scope_key TEXT PRIMARY KEY,
                  turns INTEGER NOT NULL DEFAULT 0,
                  llm_calls INTEGER NOT NULL DEFAULT 0,
                  prompt_tokens INTEGER NOT NULL DEFAULT 0,
                  completion_tokens INTEGER NOT NULL DEFAULT 0,
                  total_tokens INTEGER NOT NULL DEFAULT 0,
                  cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                  updated_ns INTEGER NOT NULL DEFAULT 0
                );
                """
            )
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS conversation_summary (
                  scope_type TEXT NOT NULL,
                  scope_id TEXT NOT NULL,
                  summary TEXT NOT NULL DEFAULT '',
                  watermarks_json TEXT NOT NULL DEFAULT '{}',
                  folded_count INTEGER NOT NULL DEFAULT 0,
                  dropped_count INTEGER NOT NULL DEFAULT 0,
                  updated_ts_ns INTEGER NOT NULL DEFAULT 0,
                  PRIMARY KEY(scope_type, scope_id)
                );
                """
            )
            # 权限与 AI 评审的持久裁决账本。
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS approval_audit (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  ts_ns INTEGER NOT NULL,
                  tool_name TEXT NOT NULL,
                  outcome TEXT NOT NULL,
                  decided_by TEXT NOT NULL DEFAULT '',
                  reason TEXT NOT NULL DEFAULT '',
                  channel_id TEXT NOT NULL DEFAULT '',
                  chat_id TEXT NOT NULL DEFAULT '',
                  user_id TEXT NOT NULL DEFAULT '',
                  risk_level TEXT NOT NULL DEFAULT '',
                  matched_rule TEXT NOT NULL DEFAULT '',
                  args_json TEXT NOT NULL DEFAULT ''
                );
                """
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_approval_audit_tool_user "
                "ON approval_audit(tool_name, user_id, outcome);"
            )
            cursor = await db.execute("PRAGMA table_info(conversation_messages)")
            message_cols = {row[1] for row in await cursor.fetchall()}
            await init_session_state(db, message_cols)
            await conversation_maintenance.init_message_indexes(db, message_cols)
            await message_index.initialize(db)
            # id 水位线列：同 ts_ns 并列的消息靠 id 决胜，避免边界消息永久不可见
            cursor = await db.execute("PRAGMA table_info(conversation_summary)")
            summary_cols = {row[1] for row in await cursor.fetchall()}
            if "watermark_ids_json" not in summary_cols:
                await db.execute(
                    "ALTER TABLE conversation_summary "
                    "ADD COLUMN watermark_ids_json TEXT NOT NULL DEFAULT '{}'"
                )
            # 换向折叠：用户从某条消息换方向后，其后的消息段标记为折叠——
            # 装配上下文时过滤（可检索不回放），DB 保留可恢复；
            # active=0 即恢复（消息重新进入上下文）
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS conversation_folds (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  scope_type TEXT NOT NULL,
                  scope_id TEXT NOT NULL,
                  from_msg_id INTEGER NOT NULL,
                  to_msg_id INTEGER NOT NULL,
                  summary TEXT NOT NULL DEFAULT '',
                  folded_count INTEGER NOT NULL DEFAULT 0,
                  active INTEGER NOT NULL DEFAULT 1,
                  created_ns INTEGER NOT NULL
                );
                """
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_conversation_folds_scope "
                "ON conversation_folds(scope_type, scope_id, active);"
            )
            await self._vectors.load(db, vector_sizes("conversation_messages", "embedding_blob"))
            await db.commit()
            self._initialized = True

        # scope 迁移（user_version 幂等）：旧格式键统一回填 adapter 维度
        await self.sessions.load(db)
        await self._retry_scope_migration(db)

    async def close(self) -> None:
        """关闭持久连接（与 _get_db 的健康检查/重建互斥，防关闭途中被复用）。"""
        async with self._conn_lock:
            self.invalidate_conversation_windows()
            if self._db:
                await self._db.close()
                self._db = None

    async def _ensure_init(self) -> None:
        await self._get_db()

    @contextlib.asynccontextmanager
    async def _write_tx(self) -> AsyncIterator[aiosqlite.Connection]:
        """写事务：取连接后持写锁，串行化共享连接上的全部写路径。

        锁必须在 _get_db 之外获取——_get_db 内部的 scope 迁移自身持锁，
        顺序颠倒（先持锁再取连接）会让迁移在同一协程二次取锁死锁。
        """
        db = await self._get_db()
        async with self._write_lock:
            before = self._vectors.stored
            try:
                yield db
            except BaseException:
                self._vectors.stored = before
                self.invalidate_conversation_windows()
                await db.rollback()
                raise

    # ------------------------------------------------------------------
    # 会话记录
    # ------------------------------------------------------------------

    def invalidate_conversation_windows(self) -> None:
        """外部编辑或连接生命周期变化后，清除运行时会话窗口。"""
        self._conversation_windows.clear()
        self._conversation_generation += 1

    async def _conversation_window(self, scope_type: str, scope_id: str) -> _ConversationWindow:
        """首次访问恢复有界窗口；已加载窗口由提交入口同步维护。"""
        key = (scope_type, scope_id)
        window = self._conversation_windows.get(key)
        if window is not None:
            self._conversation_windows.move_to_end(key)
            return window
        db = await self._get_db()
        async with self._write_lock:
            window = self._conversation_windows.get(key)
            while window is None:
                generation = self._conversation_generation
                cursor = await db.execute(
                    "SELECT id, role, content, ts_ns FROM conversation_messages AS m "
                    f"WHERE scope_type=? AND scope_id=? AND {VISIBLE_MESSAGE} ORDER BY id DESC LIMIT ?",
                    (scope_type, scope_id, _LIVE_MESSAGES + 1),
                )
                records = list(reversed(list(await cursor.fetchall())))
                if generation != self._conversation_generation:
                    continue
                window = _ConversationWindow([
                    {"id": r[0], "role": r[1], "content": r[2], "ts_ns": r[3]}
                    for r in records
                ])
                window.trim()
                if window.floor_id:
                    cursor = await db.execute(
                        "SELECT MAX(ts_ns) FROM conversation_messages "
                        "WHERE scope_type=? AND scope_id=? AND id<=?",
                        (scope_type, scope_id, window.floor_id),
                    )
                    row = await cursor.fetchone()
                    window.floor_ts = int(row[0] or 0) if row else 0
                    if generation != self._conversation_generation:
                        window = None
                        continue
                self._conversation_windows[key] = window
                while len(self._conversation_windows) > _LIVE_SCOPES:
                    self._conversation_windows.popitem(last=False)
            self._conversation_windows.move_to_end(key)
            return window

    async def fetch_live_conversation(
        self, *, scope_type: str, scope_id: str, limit: Optional[int],
        after_id: Optional[int] = None, after_ts: int = 0,
    ) -> list[ConversationRow]:
        """读取实时收发快照；仅冷启动、淘汰或积压超窗时补读数据库。

        after_id=None 返回最近到达的消息；否则按本轮已读水位返回新增消息。
        limit=None 一次读取该快照内全部新增消息，不将积压拆成多个模型轮次。
        快照独立于窗口，调用方修改消息不会污染其他会话或正在发送的请求。
        """
        if limit is not None and limit <= 0:
            return []
        window = await self._conversation_window(scope_type, scope_id)
        if after_id is None:
            if window.floor_id == 0 or (limit is not None and len(window.rows) >= limit):
                rows = window.rows if limit is None else window.rows[-limit:]
                return [row.copy() for row in rows]
            predicate, params, order = "", [], "id DESC"
        elif after_id >= window.floor_id or (not after_id and after_ts >= window.floor_ts):
            rows = [row for row in window.rows
                    if row["role"] in {"user", "assistant", "system"}
                    and (row["id"] > after_id if after_id else row["ts_ns"] > after_ts)]
            if not after_id:
                rows.sort(key=lambda row: (row["ts_ns"], row["id"]))
            return [row.copy() for row in rows[:limit]]
        elif after_id:
            predicate, params, order = " AND id > ?", [after_id], "id ASC"
        else:
            predicate, params, order = " AND ts_ns > ?", [after_ts], "ts_ns ASC, id ASC"
        if after_id is not None:
            predicate += " AND role IN ('user', 'assistant', 'system')"
        db = await self._get_db()
        cursor = await db.execute(
            "SELECT id, role, content, ts_ns FROM conversation_messages AS m "
            f"WHERE scope_type=? AND scope_id=?{predicate} AND {VISIBLE_MESSAGE} ORDER BY {order} LIMIT ?",
            (scope_type, scope_id, *params, limit if limit is not None else -1),
        )
        records = list(await cursor.fetchall())
        if after_id is None:
            records.reverse()
        return [{"id": r[0], "role": r[1], "content": r[2], "ts_ns": r[3]} for r in records]

    async def fetch_live_inputs(
        self, *, scope_type: str, scope_id: str, row_ids: tuple[int, ...], max_chars: int, limit: int,
    ) -> list[ConversationRow]:
        """按调用方优先级读取指定输入。多留一个字符，使超长原文只能作为预览。"""
        if not row_ids or max_chars <= 0 or limit <= 0:
            return []
        window = await self._conversation_window(scope_type, scope_id)
        excluded = await self.sessions.excluded(row_ids)
        row_ids = tuple(key for key in row_ids if key not in excluded)
        by_id = {row["id"]: row for row in window.rows if row["role"] == "user"}
        result: list[ConversationRow] = []
        remaining = max_chars
        page_size = 16
        for offset in range(0, len(row_ids), page_size):
            page = row_ids[offset:offset + page_size]
            evicted = [key for key in page if key <= window.floor_id]
            if evicted:
                db = await self._get_db()
                records = await db.execute_fetchall(
                    "SELECT id, CASE WHEN length(content)>? THEN substr(content,1,?) ELSE content END, ts_ns "
                    "FROM conversation_messages AS m NOT INDEXED "
                    "WHERE id IN (SELECT value FROM json_each(?)) AND scope_type=? AND scope_id=? "
                    f"AND role='user' AND {VISIBLE_MESSAGE}",
                    (max_chars, max_chars + 1, json.dumps(evicted), scope_type, scope_id),
                )
                for key, body, ts in records:
                    by_id[key] = {"id": key, "role": "user", "content": body, "ts_ns": ts}
            for key in page:
                if row := by_id.get(key):
                    result.append({**row, "content": row["content"][:max_chars + 1]})
                    remaining -= len(row["content"])
                    if remaining <= 0 or len(result) >= limit:
                        return result
        return result

    def peek_live_conversation(self, *, scope_type: str, scope_id: str, limit: int = 8) -> tuple[list[ConversationRow], bool]:
        """只读已加载内存窗口；不补读数据库、不推进水位、不改变淘汰顺序。"""
        window = self._conversation_windows.get((scope_type, scope_id))
        if window is None:
            return [], False
        return [row.copy() for row in window.rows[-max(1, min(limit, 20)):]], True

    async def append_conversation(self, **record: Unpack[_ConversationInsert]) -> bool:
        """追加会话记录并返回是否写入，重复投递和已失效的检查点返回 False。"""
        return await self.insert_conversation(**record) is not None

    async def insert_conversation(
        self,
        *,
        scope_type: str,
        scope_id: str,
        role: str,
        content: str,
        ts_ns: Optional[int] = None,
        adapter_key: str = "",
        trigger_mind: bool = True,
        message_id: str = "",
        message_ids: tuple[str, ...] = (),
        reply_to: str = "",
        source_ts_ns: int = 0,
        revision: MessageRevision | None = None,
        media: MediaMessage | None = None,
        work: WorkReceipt | None = None,
        deduplicate_notice: bool = False,
    ) -> int | None:
        """在同一写锁内判重并追加，返回持久化行号；未插入时返回 None。"""
        from agent.context.message_schema import is_genuine_user_message

        ts_ns = ts_ns or time.time_ns()
        from agent.session_memory import effective_mode

        origin_scope = build_entity_scope(scope_type, "", scope_id)
        mode = effective_mode(origin_scope)
        excluded = 2 if mode == "off" else int(mode != "normal")
        pending = trigger_mind and is_genuine_user_message({"role": role, "content": content})
        async with self._write_tx() as db:
            # 可重放的系统事实有固定的发生时间。使用会话时间索引核对，不占用原生消息 ID。
            if deduplicate_notice and role == "system" and await db.execute_fetchall(
                "SELECT 1 FROM conversation_messages WHERE scope_type=? AND scope_id=? AND ts_ns=? "
                "AND role='system' AND content=? LIMIT 1", (scope_type, scope_id, ts_ns, content),
            ):
                return None
            if work is not None:
                if role != "system" or work.scope != build_entity_scope(scope_type, "", scope_id):
                    raise ValueError("工作回执必须属于原会话的系统消息")
                if not await accept_settlement(db, work):
                    if work.checkpoint_ns:
                        await self._discard_recovered_checkpoint(db, work)
                    return None
                # 恢复记录可能在新进程生成，不能只靠本轮任务上下文继承原文限制。
                if self.sessions.has_exclusions and (work.input_ids or work.checkpoint_ns):
                    source, = await db.execute_fetchall(
                        "SELECT MAX(memory_excluded) FROM conversation_messages WHERE scope_type=? AND scope_id=? "
                        "AND reply_pending=1 AND (? OR id IN (SELECT value FROM json_each(?)))",
                        (scope_type, scope_id, bool(work.checkpoint_ns), json.dumps(list(work.input_ids))),
                    )
                    excluded = max(excluded, source[0] or 0)
            if adapter_key == "webui" and role == "user" and message_id and await db.execute_fetchall(
                "SELECT 1 FROM chat_receipts WHERE scope=? AND cid=? AND status='cancelled'", (origin_scope, message_id),
            ):
                return None
            if revision:
                if role != "user" or not message_id or message_id == revision.event_id:
                    raise ValueError("修订必须带有原消息 ID 和独立的事件 ID")
                if await message_index.seen_revision(db, scope_type, scope_id, message_id, revision):
                    return None
            elif message_id and await self._conversation_has_duplicate(
                db, scope_type, scope_id, role, message_id, content, ts_ns, source_ts_ns=source_ts_ns,
            ):
                return None
            cursor = await db.execute(
                "INSERT INTO conversation_messages(scope_type, scope_id, role, content, ts_ns, adapter_key, "
                "trigger_mind, media_json, reply_pending, memory_excluded) "
                "VALUES(?,?,?,?,?,?,?,?,?,MAX(?,COALESCE((SELECT CASE mode WHEN 'off' THEN 2 ELSE 1 END "
                "FROM session_memory WHERE scope=?),0)))",
                (scope_type, scope_id, role, content, int(ts_ns), adapter_key or "", int(trigger_mind),
                 media.model_dump_json() if media else "", int(pending),
                 excluded, origin_scope),
            )
            row_id = cursor.lastrowid
            assert row_id is not None
            await message_index.attach(db, row_id, role, content, message_id, message_ids, reply_to, source_ts_ns, revision)
            if excluded or self.sessions.known_mode(origin_scope) != "normal":
                self.sessions.has_exclusions = True
            if adapter_key == "webui" and message_id and role == "user":
                await accept_message(db, scope_type, scope_id, message_id, row_id)
            if work is not None:
                await attach_receipt(db, row_id, work)
            await db.commit()
            window = self._conversation_windows.get((scope_type, scope_id))
            if window is not None:
                window.rows.append({"id": row_id, "role": role,
                                    "content": content, "ts_ns": int(ts_ns)})
                window.trim()
            return row_id

    async def recent_work(self, scope: str, turns: int = 1, *, row_id: int = 0) -> list[WorkRecord]:
        db = await self._get_db()
        async with self._write_lock:
            return await recent_work(db, scope, turns, row_id=row_id)

    @staticmethod
    async def _discard_recovered_checkpoint(db: aiosqlite.Connection, work: WorkReceipt) -> None:
        row = await (await db.execute(
            "SELECT 1 FROM reply_checkpoints WHERE scope_key=? AND started_ns=? AND phase IN (\'settled\',\'history_cleared\')",
            (work.scope, work.checkpoint_ns),
        )).fetchone()
        if row:
            await consume_checkpoint(db, work.scope)
            await db.commit()

    async def _conversation_has_duplicate(
        self,
        db: aiosqlite.Connection,
        scope_type: str,
        scope_id: str,
        role: str,
        message_id: str,
        content: str,
        ts_ns: int,
        *,
        source_ts_ns: int = 0,
        window_seconds: int = 86400,
    ) -> bool:
        """入站去重：同 scope 时间窗内是否已有同 message_id 且同内容的消息。

        来源时间相同的原始事件即使重启超过时间窗也可核对。保留正文标签、编辑和不同 ID。
        查询失败向上抛出，不能绕过去重后继续执行有副作用的请求。
        """
        message_id = (message_id or "").strip()
        if not message_id:
            return False
        # CROSS JOIN 固定从稀疏的消息 ID 开始查找，避免优化器先扫描整个会话时间窗。
        stable_content = _without_arrival_time(content, ts_ns)
        async with db.execute(
            "SELECT m.content,m.ts_ns FROM conversation_message_ids i CROSS JOIN conversation_messages m ON m.id=i.row_id "
            "WHERE i.message_id=? AND m.scope_type=? AND m.scope_id=? AND m.role=? "
            "AND (m.ts_ns>? OR (i.source_ts_ns>0 AND i.source_ts_ns=?))",
            (message_id, scope_type, scope_id, role, int(time.time_ns() - window_seconds * 1e9), source_ts_ns),
        ) as cursor:
            async for row in cursor:
                if _without_arrival_time(row[0] or "", row[1]) == stable_content:
                    return True
        return False

    async def pending_window(self, kind: str, sid: str) -> list[dict]:
        """只补本会话仍有效的未结算原文，不受摘要水位和窗口条数限制。"""
        db = await self._get_db()
        rows = await db.execute_fetchall(f"""
            SELECT id, role, content, ts_ns FROM conversation_messages AS m
            WHERE reply_pending=1 AND scope_type=? AND scope_id=? AND {VISIBLE_MESSAGE} LIMIT ?
        """, (kind, sid, _LIVE_MESSAGES + 1))
        rows = list(rows)
        if len(rows) > _LIVE_MESSAGES or sum(len(r[2]) for r in rows) > _LIVE_CHARS:
            raise ValueError("待回复原文超出会话容量，已保留待办，请核对后缩小处理范围")
        return [dict(id=r[0], role=r[1], content=r[2], ts_ns=r[3]) for r in rows]

    @property
    def conversation_generation(self) -> int:
        """历史改写使在途折叠失效，正常追加保留版本。"""
        return self._conversation_generation

    async def pending_replies(self, cutoff_ns: int) -> list[dict]:
        """保留仍需处理的原始输入，排除已折叠的分支。读取本身不确认。"""
        db = await self._get_db()
        async with self._write_lock, db.execute(f"""
            SELECT id, scope_type, scope_id, adapter_key, ts_ns, substr(content, 1, 600), memory_excluded
            FROM conversation_messages AS m
            WHERE reply_pending=1 AND ts_ns >= ? AND {VISIBLE_MESSAGE}
            ORDER BY ts_ns, id
        """, (cutoff_ns,)) as cursor:
            return [dict(id=r[0], scope_type=r[1], scope_id=r[2], adapter_key=r[3], ts_ns=r[4], content=r[5], memory_excluded=bool(r[6]))
                    for r in await cursor.fetchall()]

    async def acknowledge_inputs(
        self, scope: str, row_ids: frozenset[int], *, turn_id: str = "", delivered: frozenset[int] = frozenset(),
        interrupted: bool = False,
    ) -> None:
        """按原会话和本轮实际覆盖的行号幂等确认，同一上下文里的关联会话独立结算。"""
        if not row_ids:
            return
        async with self._write_tx() as db:
            await acknowledge_inputs(db, scope, row_ids, turn_id=turn_id, delivered=delivered, interrupted=interrupted)
            await db.commit()

    async def fetch_conversation(
        self, *, scope_type: str, scope_id: str, limit: int, role: str | None = None,
    ) -> list[dict]:
        db = await self._get_db()
        role_filter = "AND role=?" if role is not None else ""
        params = (scope_type, scope_id, role, int(limit)) if role is not None else (scope_type, scope_id, int(limit))
        cursor = await db.execute(
            f"""
            SELECT id, role, content, ts_ns
            FROM conversation_messages AS m
            WHERE scope_type=? AND scope_id=? {role_filter} AND {VISIBLE_MESSAGE}
            ORDER BY ts_ns DESC, id DESC
            LIMIT ?
            """,
            params,
        )
        rows = list(await cursor.fetchall())
        rows.reverse()
        # 角色按存储原样返回（主流 OpenAI 格式：system/user/assistant/tool），
        # 不做 system→assistant 等特殊映射；ts_ns 由调用方用于时序水位，入库时间即消息到达时间。
        # 按列位置手工构造 dict，避免修改共享连接的 row_factory 引发并发竞态。
        return [{"id": r[0], "role": r[1], "content": r[2], "ts_ns": r[3]} for r in rows]

    async def fetch_conversation_multi(
        self, *, scopes: list[tuple[str, str]], limit: int
    ) -> list[dict]:
        """按别名归并模型可见的历史，不设摘要水位。"""
        return await fetch_window(await self._get_db(), scopes, None, None, limit)

    async def get_conversation_summary(
        self, *, scope_type: str, scope_id: str, members: list[tuple[str, str]] | None = None,
    ) -> Optional[dict]:
        """读取摘要、来源水位和提交版本，供下一次折叠核对。"""
        db = await self._get_db()
        cursor = await db.execute(
            "SELECT summary, watermarks_json, watermark_ids_json, folded_count, dropped_count, updated_ts_ns "
            "FROM conversation_summary "
            "WHERE scope_type=? AND scope_id=?",
            (scope_type, scope_id),
        )
        row = await cursor.fetchone()
        if not row:
            return None
        import json as _json

        def _parse_marks(raw: object) -> dict:
            if not isinstance(raw, (str, bytes, bytearray)):
                return {}
            try:
                marks = _json.loads(raw or "{}")
                if not isinstance(marks, dict):
                    return {}
            except (ValueError, TypeError):
                return {}
            return {str(k): int(v) for k, v in marks.items()}

        marks, ids = _parse_marks(row[1]), _parse_marks(row[2])
        if members is not None and (marks.keys() | ids.keys()) - {f"{kind}:{sid}" for kind, sid in members}:
            # 解绑或关闭别名合并后，从仍属于当前会话的原文重建。保留版本用于条件提交。
            return {
                "summary": "", "watermarks": {}, "watermark_ids": {},
                "folded_count": 0, "dropped_count": 0, "updated_ts_ns": int(row[5]),
            }
        return {
            "summary": row[0] or "",
            "watermarks": marks,
            "watermark_ids": ids,
            "folded_count": int(row[3] or 0),
            "dropped_count": int(row[4] or 0),
            "updated_ts_ns": int(row[5]),
        }

    async def upsert_conversation_summary(
        self,
        *,
        scope_type: str,
        scope_id: str,
        summary: str,
        watermarks: dict,
        folded_count: int,
        dropped_count: int = 0,
        watermark_ids: Optional[dict] = None,
        expected_generation: int | None = None,
        expected_version: int | None = None,
        expected_idle: tuple[list[tuple[str, str]], int] | None = None,
    ) -> bool:
        """写入/更新对话摘要行（摘要 + 各成员 scope 水位线 + 折叠/丢弃计数）。"""
        import json as _json
        async with self._write_tx() as db:
            if expected_generation is not None and expected_generation != self._conversation_generation:
                return False
            if expected_idle is not None:
                scopes, expected_user_id = expected_idle
                if await self._latest_user_row(db, scopes) != expected_user_id:
                    return False
            cursor = await db.execute(
                """
                INSERT INTO conversation_summary(
                    scope_type, scope_id, summary, watermarks_json, watermark_ids_json,
                    folded_count, dropped_count, updated_ts_ns
                ) SELECT ?,?,?,?,?,?,?,?
                WHERE ? IS NULL OR COALESCE((
                    SELECT updated_ts_ns FROM conversation_summary WHERE scope_type=? AND scope_id=?
                ), -1)=?
                ON CONFLICT(scope_type, scope_id) DO UPDATE SET
                  summary=excluded.summary,
                  watermarks_json=excluded.watermarks_json,
                  watermark_ids_json=excluded.watermark_ids_json,
                  folded_count=excluded.folded_count,
                  dropped_count=excluded.dropped_count,
                  updated_ts_ns=MAX(conversation_summary.updated_ts_ns+1,excluded.updated_ts_ns)
                """,
                (
                    scope_type, scope_id, summary,
                    _json.dumps(watermarks, ensure_ascii=False),
                    _json.dumps(watermark_ids or {}, ensure_ascii=False),
                    int(folded_count), int(dropped_count), time.time_ns(),
                    expected_version, scope_type, scope_id, expected_version,
                ),
            )
            await db.commit()
            return cursor.rowcount == 1

    # ------------------------------------------------------------------
    # 换向折叠（conversation_folds）
    # ------------------------------------------------------------------

    async def redirect_material(self, kind: str, sid: str, anchor: int) -> list[dict]:
        """获取换向摘要素材，生成摘要时不持有数据库锁。"""
        db = await self._get_db()
        async with self._write_lock:
            return await redirect_material(db, kind, sid, anchor)

    async def create_conversation_fold(
        self,
        *,
        scope_type: str,
        scope_id: str,
        from_msg_id: int,
        to_msg_id: int,
        summary: str,
        folded_count: int,
        expected: list[dict] | None = None,
    ) -> int:
        """登记一次换向折叠（from_msg_id 之后、to_msg_id 及之前的消息段），返回 fold id。"""
        async with self._write_tx() as db:
            if expected is not None:
                await db.execute("BEGIN IMMEDIATE")
                current = await redirect_material(db, scope_type, scope_id, from_msg_id, through_id=to_msg_id)
                if current != expected:
                    raise ValueError("折叠范围内的原文发生变化，请重新确认")
            cursor = await db.execute(
                """
                INSERT INTO conversation_folds(
                    scope_type, scope_id, from_msg_id, to_msg_id,
                    summary, folded_count, active, created_ns
                ) VALUES(?,?,?,?,?,?,1,?)
                """,
                (scope_type, scope_id, int(from_msg_id), int(to_msg_id),
                 summary, int(folded_count), time.time_ns()),
            )
            await invalidate_summary(db, scope_type, scope_id)
            self.invalidate_conversation_windows()
            await db.commit()
            return int(cursor.lastrowid or 0)

    async def list_conversation_folds(
        self, scope_type: str, scope_id: str, *, active_only: bool = True
    ) -> list[dict]:
        """列出某 scope 的折叠段（默认仅生效中的；按创建顺序升序）。"""
        db = await self._get_db()
        where = "WHERE scope_type=? AND scope_id=?"
        params: list = [scope_type, scope_id]
        if active_only:
            where += " AND active=1"
        cursor = await db.execute(
            f"""
            SELECT id, from_msg_id, to_msg_id, summary, folded_count, active, created_ns
            FROM conversation_folds {where} ORDER BY id ASC
            """,
            params,
        )
        return [
            {
                "id": int(r[0]), "from_msg_id": int(r[1]), "to_msg_id": int(r[2]),
                "summary": r[3] or "", "folded_count": int(r[4] or 0),
                "active": bool(r[5]), "created_ns": int(r[6] or 0),
            }
            for r in await cursor.fetchall()
        ]

    async def fetch_conversation_fold(self, fold_id: int) -> Optional[dict]:
        """按 id 取折叠段行（scope 归属查询，恢复路径登记合法断裂用）。"""
        db = await self._get_db()
        cursor = await db.execute(
            "SELECT id, scope_type, scope_id, active FROM conversation_folds WHERE id=?",
            (int(fold_id),),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        return {
            "id": int(row[0]), "scope_type": row[1] or "user",
            "scope_id": row[2] or "", "active": bool(row[3]),
        }

    async def deactivate_conversation_fold(self, fold_id: int) -> bool:
        """恢复折叠段（active=0，消息重新进入上下文），返回是否有行被更新。"""
        async with self._write_tx() as db:
            cursor = await db.execute(
                "UPDATE conversation_folds SET active=0 WHERE id=? AND active=1 RETURNING scope_type, scope_id",
                (int(fold_id),),
            )
            scope = await cursor.fetchone()
            if scope is not None:
                await invalidate_summary(db, scope[0], scope[1])
                self.invalidate_conversation_windows()
            await db.commit()
            return scope is not None

    async def fetch_conversation_from_id(
        self, scope_type: str, scope_id: str, from_id: int, *, limit: int = 2000
    ) -> list[dict]:
        """按行号升序读取原始记录，供指定来源核验。"""
        db = await self._get_db()
        cursor = await db.execute(
            "SELECT id, role, content, ts_ns FROM conversation_messages AS m "
            f"WHERE scope_type=? AND scope_id=? AND id >= ? AND NOT {CANCELLED} ORDER BY id ASC LIMIT ?",
            (scope_type, scope_id, int(from_id), int(limit)),
        )
        return [
            {"id": int(r[0]), "role": r[1], "content": r[2], "ts_ns": int(r[3] or 0)}
            for r in await cursor.fetchall()
        ]

    async def fetch_conversation_after_watermarks(
        self,
        *,
        scopes: list[tuple[str, str]],
        watermarks: Optional[dict],
        limit: int,
        watermark_ids: Optional[dict] = None,
    ) -> list[dict]:
        """取各成员 scope 水位线之后的消息，合并按时间取最近 limit 条（正序返回）。"""
        return await fetch_window(await self._get_db(), scopes, watermarks, watermark_ids, limit)

    async def fetch_oldest_after_watermarks(
        self,
        *,
        scopes: list[tuple[str, str]],
        watermarks: Optional[dict],
        limit: int,
        watermark_ids: Optional[dict] = None,
    ) -> list[dict]:
        """取各成员 scope 水位线之后的最旧 limit 条（折叠摘要用，正序返回）。"""
        return await fetch_window(await self._get_db(), scopes, watermarks, watermark_ids, limit, oldest=True)

    async def count_after_watermarks(
        self,
        *,
        scopes: list[tuple[str, str]],
        watermarks: Optional[dict],
        watermark_ids: Optional[dict] = None,
    ) -> int:
        """统计各成员 scope 水位线之后的消息总数（折叠触发判定用）。"""
        return await window_count(await self._get_db(), scopes, watermarks, watermark_ids)

    async def list_scope_activity(
        self, *, merge_aliases: bool, min_messages: int,
    ) -> list[tuple[str, str, int]]:
        """按摘要归属批量筛选可能达到阈值的会话，返回最近一条外部来信的行号。

        先聚合原始来源再关联别名。总量只作上界，精确积压仍由窗口可见性与水位决定。
        行号按入库顺序变化，同时间戳或迟到的来信也能重置空闲计数。
        """
        db = await self._get_db()
        rows = await db.execute_fetchall("""
            WITH activity AS (
                SELECT scope_type, scope_id, COUNT(*) AS total, MAX(CASE WHEN role='user' THEN id END) AS last_user
                FROM conversation_messages GROUP BY scope_type, scope_id
            ), members AS (
                SELECT COALESCE(a.primary_scope_type, s.scope_type) AS kind,
                       COALESCE(a.primary_scope_id, s.scope_id) AS sid,
                       s.scope_type || ':' || s.scope_id AS source, s.*
                FROM activity AS s LEFT JOIN entity_alias AS a
                  ON ? AND a.scope_type=s.scope_type AND a.scope_id=s.scope_id
            ), marks AS (
                SELECT c.scope_type AS kind, c.scope_id AS sid, j.key AS source, j.value AS through_id
                FROM conversation_summary AS c,
                     json_each(CASE WHEN json_valid(c.watermark_ids_json) THEN c.watermark_ids_json ELSE '{}' END) AS j
                WHERE j.type='integer' AND j.value>0
            ), changed AS (
                SELECT DISTINCT kind, sid FROM marks LEFT JOIN members USING(kind, sid, source)
                WHERE members.scope_id IS NULL
            )
            SELECT s.kind, s.sid, MAX(s.last_user)
            FROM members AS s LEFT JOIN marks AS w USING(kind, sid, source) LEFT JOIN changed AS x USING(kind, sid)
            GROUP BY s.kind, s.sid
            HAVING MAX(s.last_user) IS NOT NULL AND SUM(
                CASE WHEN w.through_id IS NULL OR x.sid IS NOT NULL THEN s.total
                     ELSE (SELECT COUNT(*) FROM conversation_messages m
                           WHERE m.scope_type=s.scope_type AND m.scope_id=s.scope_id AND m.id>w.through_id)
                END
            )>=?
            ORDER BY MAX(s.last_user) DESC
        """, (merge_aliases, min_messages))
        return [(kind, sid, int(row_id)) for kind, sid, row_id in rows]

    async def latest_user_row(self, scopes: list[tuple[str, str]]) -> int:
        """复核快照后是否有新的外部来信，不将任务与助手写入视作来信。"""
        return await self._latest_user_row(await self._get_db(), scopes)

    @staticmethod
    async def _latest_user_row(db: aiosqlite.Connection, scopes: list[tuple[str, str]]) -> int:
        if not scopes:
            return 0
        keys = " OR ".join("(scope_type=? AND scope_id=?)" for _ in scopes)
        rows = await db.execute_fetchall(
            f"SELECT MAX(id) FROM conversation_messages WHERE role='user' AND ({keys})",
            [value for scope in scopes for value in scope],
        )
        (row,) = rows
        return int(row[0] or 0)

    # ------------------------------------------------------------------
    # 实体画像
    # ------------------------------------------------------------------

    async def get_entity_personality(self, *, scope_type: str, scope_id: str) -> Optional[dict]:
        """返回 {personality, conv_num, conv_update_num} 或 None。"""
        db = await self._get_db()
        cursor = await db.execute(
            "SELECT personality, conv_num, conv_update_num FROM entity_profile "
            "WHERE scope_type=? AND scope_id=?",
            (scope_type, scope_id),
        )
        row = await cursor.fetchone()
        if not row:
            return None
        return {
            "personality": row[0],
            "conv_num": row[1] or 0,
            "conv_update_num": row[2] or 0,
        }

    async def set_entity_personality(
        self,
        *,
        scope_type: str,
        scope_id: str,
        personality: str,
        conv_num: int | None = None,
        conv_update_num: int | None = None,
    ) -> None:
        """存储导入入口；运行时画像决策使用 ProfileWriter 的显式基线与同步契约。"""
        async with self.profiles.lock:
            old = await self.get_entity_personality(scope_type=scope_type, scope_id=scope_id) or {}
            await self.profiles.commit(
                scope_type, scope_id, personality,
                expected_revision=profile_revision(scope_type, scope_id, old.get("personality") or ""),
                actor="storage", reason="画像导入或身份复制",
            )
            if conv_num is not None or conv_update_num is not None:
                await self.save_entity_counters(
                    scope_type=scope_type, scope_id=scope_id,
                    conv_num=conv_num if conv_num is not None else old.get("conv_num", 0),
                    conv_update_num=conv_update_num if conv_update_num is not None else old.get("conv_update_num", 0),
                )

    async def save_entity_counters(
        self,
        *,
        scope_type: str,
        scope_id: str,
        conv_num: int,
        conv_update_num: int,
    ) -> None:
        """仅更新对话计数（不覆盖 personality），若记录不存在则跳过。"""
        async with self._write_tx() as db:
            await db.execute(
                "UPDATE entity_profile SET conv_num=?, conv_update_num=? "
                "WHERE scope_type=? AND scope_id=?",
                (conv_num, conv_update_num, scope_type, scope_id),
            )
            await db.commit()

    async def save_entity_counters_batch(
        self, records: list[tuple[str, str, int, int]]
    ) -> int:
        """批量更新对话计数（单事务一次提交），返回更新的记录数。

        每条记录为 (scope_type, scope_id, conv_num, conv_update_num)。
        """
        if not records:
            return 0
        async with self._write_tx() as db:
            await db.executemany(
                "UPDATE entity_profile SET conv_num=?, conv_update_num=? "
                "WHERE scope_type=? AND scope_id=?",
                [(conv_num, conv_update_num, scope_type, scope_id)
                 for scope_type, scope_id, conv_num, conv_update_num in records],
            )
            await db.commit()
        return len(records)

    # ------------------------------------------------------------------
    # PFC 待办持久化（跨重启恢复用户托付的异步任务）
    # ------------------------------------------------------------------

    async def add_pending_task(self, *, scope: str, kind: str, payload_json: str) -> int:
        """写入一条待办，返回行 id。"""
        async with self._write_tx() as db:
            cursor = await db.execute(
                "INSERT INTO pending_tasks(scope, kind, payload_json, ts_ns) VALUES(?,?,?,?)",
                (scope, kind, payload_json, time.time_ns()),
            )
            await db.commit()
            return int(cursor.lastrowid or 0)

    async def delete_pending_task_by_key(self, task_key: str) -> None:
        """按 payload 中的 task_key 删除已消费的待办（PFC 侧以 uuid 关联）。"""
        if not task_key:
            return
        async with self._write_tx() as db:
            await db.execute(
                "DELETE FROM pending_tasks WHERE json_extract(payload_json, '$.task_key')=?",
                (task_key,),
            )
            await db.commit()

    async def load_pending_tasks(self) -> list[dict]:
        """加载全部未消费待办（启动 replay 用），按入库时间升序。"""
        db = await self._get_db()
        cursor = await db.execute(
            "SELECT id, scope, kind, payload_json, ts_ns FROM pending_tasks ORDER BY ts_ns ASC"
        )
        rows = list(await cursor.fetchall())
        return [
            {"id": r[0], "scope": r[1], "kind": r[2], "payload_json": r[3], "ts_ns": r[4]}
            for r in rows
        ]

    # ------------------------------------------------------------------
    # 回复检查点（崩溃尾部修复）
    # ------------------------------------------------------------------

    async def record_reply_checkpoint(
            self, scope_key: str, adapter_key: str = "",
            phase: str = "", iteration: int = 0,
    ) -> None:
        """登记/更新某 scope 的进行中回复检查点（INSERT OR REPLACE）。"""
        if not scope_key:
            return
        async with self._write_tx() as db:
            await db.execute("DELETE FROM reply_tool_journal WHERE scope_key=? AND EXISTS "
                             "(SELECT 1 FROM reply_checkpoints WHERE scope_key=? AND phase IN (\'settled\',\'history_cleared\'))",
                             (scope_key, scope_key))
            await db.execute(
                "INSERT OR REPLACE INTO reply_checkpoints"
                "(scope_key, adapter_key, phase, iteration, started_ns) VALUES(?,?,?,?,?)",
                (scope_key, adapter_key, phase, iteration, time.time_ns()),
            )
            await db.commit()

    async def clear_reply_checkpoint(self, scope_key: str) -> None:
        """回复正常/协作中断结束时清除检查点。"""
        if not scope_key:
            return
        async with self._write_tx() as db:
            await db.execute("DELETE FROM reply_checkpoints WHERE scope_key=?", (scope_key,))
            await db.commit()

    async def load_reply_checkpoints(self) -> list[dict]:
        """加载全部检查点。启动时调用——此时无任何进行中回复，存在的行
        必为上一次进程崩溃/SIGKILL 的残留（正常/协作中断结束已在 finally 清除）。"""
        db = await self._get_db()
        cursor = await db.execute(
            "SELECT scope_key, adapter_key, phase, iteration, started_ns "
            "FROM reply_checkpoints ORDER BY started_ns ASC"
        )
        rows = list(await cursor.fetchall())
        return [
            {"scope_key": r[0], "adapter_key": r[1], "phase": r[2],
             "iteration": r[3], "started_ns": r[4]}
            for r in rows
        ]

    # ------------------------------------------------------------------
    # 主回复工具日志（崩溃尾部账本，见 agent/mind/tools/reply_journal）
    # ------------------------------------------------------------------

    async def append_reply_tool_row(
            self, scope_key: str, tool_name: str,
            arguments: str, result_head: str, status: str,
    ) -> int:
        """提交一次调用的记录，返回可用于登记同一次调用回执的主键。"""
        if not scope_key:
            raise ValueError("工具日志缺少会话 scope")
        async with self._write_tx() as db:
            cursor = await db.execute(
                "INSERT INTO reply_tool_journal"
                "(scope_key, tool_name, arguments, result_head, status, recorded_ns) "
                "VALUES(?,?,?,?,?,?)",
                (scope_key, tool_name, arguments, result_head, status, time.time_ns()),
            )
            row_id = cursor.lastrowid
            if row_id is None:
                raise RuntimeError("无法取得工具日志主键")
            await db.commit()
            return row_id

    async def finish_reply_tool_row(self, scope_key: str, row_id: int, result_head: str, status: str) -> None:
        """用终态回执更新原派发行；已清理的检查点不会被重建。"""
        async with self._write_tx() as db:
            await db.execute(
                "UPDATE reply_tool_journal SET result_head=?, status=? WHERE scope_key=? AND id=? AND status='dispatched'",
                (result_head, status, scope_key, row_id),
            )
            await db.commit()

    async def load_reply_tool_journal(self, scope_key: str) -> list[dict]:
        """加载某 scope 的工具日志行（id 升序 = 执行序）。"""
        db = await self._get_db()
        cursor = await db.execute(
            "SELECT tool_name, arguments, result_head, status "
            "FROM reply_tool_journal WHERE scope_key=? ORDER BY id ASC",
            (scope_key,),
        )
        rows = list(await cursor.fetchall())
        return [
            {"tool_name": r[0], "arguments": r[1], "result_head": r[2], "status": r[3]}
            for r in rows
        ]

    async def clear_reply_tool_journal(self, scope_key: str) -> None:
        """回复正常/协作中断结束时清除该 scope 的日志行。"""
        if not scope_key:
            return
        async with self._write_tx() as db:
            await db.execute("DELETE FROM reply_tool_journal WHERE scope_key=?", (scope_key,))
            await db.commit()

    # ------------------------------------------------------------------
    # 会话级用量统计（增量累加账本）
    # ------------------------------------------------------------------

    async def upsert_scope_usage(self, batch: Mapping[str, Mapping[str, int]]) -> None:
        """每批会话用量在同一事务中增量提交。"""
        now = time.time_ns()
        rows = [
            (scope, delta.get("turns", 0), delta.get("llm_calls", 0), delta.get("prompt_tokens", 0),
             delta.get("completion_tokens", 0), delta.get("total_tokens", 0), delta.get("cache_read_tokens", 0), now)
            for scope, delta in batch.items() if scope
        ]
        if not rows:
            return
        async with self._write_tx() as db:
            await db.executemany(
                """
                INSERT INTO scope_usage(scope_key, turns, llm_calls, prompt_tokens,
                                        completion_tokens, total_tokens, cache_read_tokens, updated_ns)
                VALUES(?,?,?,?,?,?,?,?)
                ON CONFLICT(scope_key) DO UPDATE SET
                    turns = turns + excluded.turns,
                    llm_calls = llm_calls + excluded.llm_calls,
                    prompt_tokens = prompt_tokens + excluded.prompt_tokens,
                    completion_tokens = completion_tokens + excluded.completion_tokens,
                    total_tokens = total_tokens + excluded.total_tokens,
                    cache_read_tokens = cache_read_tokens + excluded.cache_read_tokens,
                    updated_ns = excluded.updated_ns
                """,
                rows,
            )
            await db.commit()

    async def scope_usage_totals(self) -> dict[str, int]:
        """汇总整张账表，独立于分会话排行榜的显示上限。"""
        db = await self._get_db()
        async with db.execute(
            "SELECT COUNT(*), SUM(turns), SUM(llm_calls), SUM(prompt_tokens), SUM(completion_tokens), "
            "SUM(total_tokens), SUM(cache_read_tokens) FROM scope_usage"
        ) as cursor:
            row = await cursor.fetchone()
        fields = ("scopes", "turns", "llm_calls", "prompt_tokens", "completion_tokens", "total_tokens", "cache_read_tokens")
        return {name: int(value or 0) for name, value in zip(fields, row or (), strict=True)}

    async def list_scope_usage(self, limit: int = 100) -> list[dict]:
        """按总 token 用量降序列出会话统计（API 用）。

        prompt_miss_tokens 为计算列（prompt_tokens - cache_read_tokens）：
        DeepSeek 口径 prompt_tokens 含缓存命中，消费方把两者相加会重复计。
        """
        db = await self._get_db()
        cursor = await db.execute(
            "SELECT scope_key, turns, llm_calls, prompt_tokens, completion_tokens, "
            "total_tokens, cache_read_tokens, updated_ns "
            "FROM scope_usage ORDER BY total_tokens DESC LIMIT ?",
            (max(1, int(limit)),),
        )
        rows = list(await cursor.fetchall())
        return [
            {"scope_key": r[0], "turns": r[1], "llm_calls": r[2],
             "prompt_tokens": r[3], "completion_tokens": r[4], "total_tokens": r[5],
             "cache_read_tokens": r[6], "updated_ns": r[7],
             "prompt_miss_tokens": max(0, r[3] - r[6])}
            for r in rows
        ]

    # ------------------------------------------------------------------
    # 审批审计（approval_audit）
    # ------------------------------------------------------------------

    async def append_approval_audit(self, record: dict) -> None:
        """追加一条审批决策审计记录（列缺失按空值兜底）。"""
        cols = (
            "ts_ns", "tool_name", "outcome", "decided_by", "reason",
            "channel_id", "chat_id", "user_id", "risk_level", "matched_rule",
            "args_json",
        )
        values = [record.get(c, "") for c in cols]
        values[0] = int(record.get("ts_ns") or time.time_ns())
        values[1] = str(values[1] or "")
        async with self._write_tx() as db:
            await db.execute(
                f"INSERT INTO approval_audit({', '.join(cols)}) "
                f"VALUES({', '.join('?' for _ in cols)})",
                values,
            )
            await db.commit()

    async def list_approval_audit(
        self, limit: int = 50, offset: int = 0, tool_name: str = "",
    ) -> list[dict]:
        """按时间倒序分页列出审批审计记录（可按工具名过滤）。"""
        db = await self._get_db()
        where = "WHERE tool_name = ? " if tool_name else ""
        args: list = [tool_name] if tool_name else []
        cursor = await db.execute(
            "SELECT id, ts_ns, tool_name, outcome, decided_by, reason, channel_id, "
            "chat_id, user_id, risk_level, matched_rule, args_json "
            f"FROM approval_audit {where}ORDER BY id DESC LIMIT ? OFFSET ?",
            (*args, max(1, int(limit)), max(0, int(offset))),
        )
        rows = list(await cursor.fetchall())
        return [
            {"id": r[0], "ts_ns": r[1], "tool_name": r[2], "outcome": r[3],
             "decided_by": r[4], "reason": r[5], "channel_id": r[6],
             "chat_id": r[7], "user_id": r[8], "risk_level": r[9],
             "matched_rule": r[10], "args_json": r[11]}
            for r in rows
        ]


    async def approval_audit_stats(self) -> dict:
        """按 outcome 聚合审计记录（统计页用）。"""
        db = await self._get_db()
        cursor = await db.execute(
            "SELECT outcome, COUNT(*) FROM approval_audit GROUP BY outcome"
        )
        rows = list(await cursor.fetchall())
        by_outcome = {r[0]: int(r[1]) for r in rows}
        return {"total": sum(by_outcome.values()), "by_outcome": by_outcome}

    # ------------------------------------------------------------------
    # 记忆管理扩展
    # ------------------------------------------------------------------

    async def list_conversation_scopes(
        self, *, keyword: str = "", limit: int | None = None, offset: int = 0,
    ) -> list[dict]:
        """按最近活动列出会话。分页目录附带最近匹配的摘录，计数与日期均基于筛选结果。"""
        db = await self._get_db()
        matches = "instr(lower(scope_id), lower(:q)) OR instr(lower(content), lower(:q))"
        where = f"WHERE {matches}" if keyword else ""
        order = "ORDER BY last_ts DESC, scope_type, scope_id"
        grouped = (
            "SELECT scope_type, scope_id, COUNT(*) AS count, MAX(ts_ns) AS last_ts "
            f"FROM conversation_messages {where} GROUP BY scope_type, scope_id "
            f"{order} LIMIT :limit OFFSET :offset"
        )
        sql = grouped
        if limit is not None:
            # 先从 scope/时间索引分页，再读取本页摘录。同一时刻取最后写入的匹配记录。
            match = f"AND ({matches})" if keyword else ""
            start = "max(1, instr(lower(content), lower(:q)) - 40)" if keyword else "1"
            sql = (
                f"WITH scopes AS ({grouped}) SELECT scopes.*, "
                f"(SELECT substr(content, {start}, 240) FROM conversation_messages AS m "
                "WHERE m.scope_type=scopes.scope_type AND m.scope_id=scopes.scope_id AND m.ts_ns=scopes.last_ts "
                f"{match} ORDER BY m.id DESC LIMIT 1) AS preview FROM scopes {order}"
            )
        cursor = await db.execute(
            sql,
            {"q": keyword, "limit": -1 if limit is None else limit, "offset": offset},
        )
        return [
            {"scope_type": r[0], "scope_id": r[1], "count": r[2], "last_ts": r[3],
             **({"preview": r[4]} if limit is not None else {})}
            for r in await cursor.fetchall()
        ]

    async def list_conversation_scope_keys(
        self, *, after: tuple[str, str] | None = None, limit: int = -1, recent: bool = False,
    ) -> list[dict]:
        """按会话键游标取页。近期候选只检查表尾固定数量的行。"""
        db = await self._get_db()
        if recent:
            rows = await db.execute_fetchall(
                "SELECT scope_type,scope_id FROM (SELECT scope_type,scope_id,id,memory_excluded "
                "FROM conversation_messages ORDER BY id DESC LIMIT ?) WHERE memory_excluded=0 "
                "GROUP BY scope_type,scope_id ORDER BY MAX(id) DESC LIMIT ?", (limit * 4, limit),
            )
        else:
            rows = await db.execute_fetchall(
                "SELECT DISTINCT scope_type,scope_id FROM conversation_messages "
                "WHERE (scope_type,scope_id)>(?,?) ORDER BY scope_type,scope_id LIMIT ?",
                (*(after or ("", "")), limit),
            )
        return [{"scope_type": r[0], "scope_id": r[1]} for r in rows]

    async def list_user_chat_sessions(self, user_id: str) -> list[dict]:
        """列出某用户的全部多会话（scope_id 为 user_id 或 user_id#chat_id）。

        返回 [{scope_id, last_ts, message_count, last_user_content}]；
        各会话标题取最近一条用户消息，整体两条 SQL 批量完成，避免逐会话查询。
        """
        db = await self._get_db()
        cursor = await db.execute(
            "SELECT scope_id, MAX(ts_ns) AS last_ts, COUNT(*) AS cnt "
            "FROM conversation_messages "
            "WHERE scope_type='user' AND (scope_id=? OR scope_id LIKE ?) "
            "GROUP BY scope_id ORDER BY last_ts DESC",
            (user_id, f"{user_id}#%"),
        )
        rows = list(await cursor.fetchall())
        title_cursor = await db.execute(
            "SELECT m.scope_id, m.content FROM conversation_messages m "
            "JOIN ("
            "  SELECT scope_id, MAX(ts_ns) AS max_ts FROM conversation_messages "
            "  WHERE scope_type='user' AND role='user' AND (scope_id=? OR scope_id LIKE ?) "
            "  GROUP BY scope_id"
            ") t ON m.scope_id = t.scope_id AND m.ts_ns = t.max_ts "
            "WHERE m.scope_type='user' AND m.role='user'",
            (user_id, f"{user_id}#%"),
        )
        titles = {r[0]: r[1] for r in await title_cursor.fetchall()}
        return [
            {
                "scope_id": r[0],
                "last_ts": r[1],
                "message_count": r[2],
                "last_user_content": titles.get(r[0]),
            }
            for r in rows
        ]

    async def fetch_conversation_with_id(
        self, *, scope_type: str, scope_id: str, limit: int = 100,
        before_id: int | None = None,
        after_id: int | None = None,
        ts_from_ns: int | None = None,
        ts_to_ns: int | None = None,
        keyword: str = "",
        before_ts_ns: int | None = None,
        for_memory: bool = False,
        visible_only: bool = False,
        row_id: int = 0,
        include_message_id: bool = False,
    ) -> list[dict]:
        """获取会话记录（含 row id，用于定向删除与翻页/增量拉取）。

        before_id：分页游标，仅取 id 早于该值的消息（"加载更早"场景）。
        after_id：增量游标，仅取 id 晚于该值的消息并按 id 升序返回
        （自动捕获等按游标逐批消费场景，不会因窗口截断漏消息）。
        ts_from_ns / ts_to_ns：可选时间范围过滤（含边界），与游标可叠加。
        before_ts_ns 与 before_id 构成时间顺序游标，适用于补录及同时间戳的历史。
        include_message_id 仅在一行对应唯一原生 ID 时附带，供展示端与实时消息对齐。
        """
        db = await self._get_db()
        where = ["scope_type=?", "scope_id=?"]
        params: list = [scope_type, scope_id]
        if row_id:
            where.append("m.id=?")
            params.append(row_id)
        if visible_only and not for_memory:
            where.append(VISIBLE_MESSAGE)
        fields = "id, role, content, ts_ns, media_json"
        if for_memory:
            where.append(message_index.MEMORY_SOURCE)
            fields += ", EXISTS(SELECT 1 FROM reply_work_history w WHERE w.message_row=m.id)"
            if after_id is not None:
                fields += f", ({PENDING_RECEIPT})"
            else:
                where.append(f"NOT ({PENDING_RECEIPT})")
        elif not visible_only:
            fields += f", {CANCELLED}"
        if include_message_id:
            fields += (", (SELECT MIN(i.message_id) FROM conversation_message_ids i "
                       "WHERE i.row_id=m.id HAVING COUNT(*)=1)")

        def result_row(row: aiosqlite.Row) -> dict[str, Any]:
            result = {"id": row[0], "role": row[1], "content": row[2], "ts_ns": row[3]}
            if row[4]:
                result["media"] = json.loads(row[4])
            if for_memory and row[5]:
                result["work_receipt"] = True
            elif not for_memory and not visible_only and row[5]:
                result["cancelled"] = True
            if include_message_id and row[-1]:
                result["message_id"] = row[-1]
            return result

        if keyword:
            where.append("instr(lower(content), lower(?)) > 0")
            params.append(keyword)
        if ts_from_ns is not None:
            where.append("ts_ns>=?")
            params.append(int(ts_from_ns))
        if ts_to_ns is not None:
            where.append("ts_ns<=?")
            params.append(int(ts_to_ns))
        if after_id is not None:
            where.append("id>?")
            params.append(int(after_id))
        elif before_id is not None and before_ts_ns is not None:
            where.append("(ts_ns, id) < (?, ?)")
            params.extend((before_ts_ns, before_id))
        elif before_id is not None:
            where.append("id<?")
            params.append(int(before_id))
        order = "id ASC" if after_id is not None else "ts_ns DESC, id DESC"
        sql = f"SELECT {fields} FROM conversation_messages AS m WHERE {' AND '.join(where)} ORDER BY {order} LIMIT ?"
        if for_memory and after_id is not None:
            # 共享连接须读到消息和回执同时入库的快照。捕获游标停在可撤回的第一行之前。
            async with self._write_lock:
                rows = await db.execute_fetchall(sql, (*params, int(limit)))
            page = []
            for row in rows:
                if row[6]:
                    break
                page.append(result_row(row))
            return page
        records = list(await db.execute_fetchall(sql, (*params, int(limit))))
        if after_id is None:
            records.reverse()
        return [result_row(row) for row in records]

    async def count_conversation(self, *, scope_type: str, scope_id: str) -> int:
        """统计该 scope 的对话消息总数（含窗口外历史，溢出提示感知用）。"""
        db = await self._get_db()
        cursor = await db.execute(
            "SELECT COUNT(*) FROM conversation_messages WHERE scope_type=? AND scope_id=?",
            (scope_type, scope_id),
        )
        row = await cursor.fetchone()
        return int(row[0]) if row else 0

    async def conversation_has_user_message(self, *, scope_type: str, scope_id: str) -> bool:
        """该会话是否收到过用户侧消息（user 角色）——空会话判定的事实源。"""
        db = await self._get_db()
        cursor = await db.execute(
            "SELECT 1 FROM conversation_messages "
            "WHERE scope_type=? AND scope_id=? AND role='user' LIMIT 1",
            (scope_type, scope_id),
        )
        return await cursor.fetchone() is not None

    async def search_conversation_global(self, keyword: str, *, limit: int = 20) -> list[dict]:
        """按字面关键词跨会话查询，同一时间优先返回后写入的消息。"""
        if not keyword or limit <= 0:
            return []
        db = await self._get_db()
        cursor = await db.execute(
            "SELECT id, scope_type, scope_id, role, content, ts_ns FROM conversation_messages "
            "WHERE content LIKE ? ESCAPE '\\' ORDER BY ts_ns DESC, id DESC LIMIT ?",
            (f"%{escape_like(keyword)}%", int(limit)),
        )
        rows = list(await cursor.fetchall())
        return [
            {
                "id": r[0], "scope_type": r[1], "scope_id": r[2],
                "role": r[3], "content": r[4], "ts_ns": r[5],
            }
            for r in rows
        ]

    async def inputs_revised(
        self, scope_type: str, scope_id: str, row_ids: frozenset[int], *, after_id: int,
    ) -> bool:
        """只核对本轮实际看到的原话是否在读取后收到平台修订。"""
        if not row_ids:
            return False
        db = await self._get_db()
        return bool(await db.execute_fetchall(
            "SELECT 1 FROM conversation_message_ids c "
            "JOIN conversation_messages m ON m.id=c.row_id "
            "JOIN conversation_message_ids o ON o.message_id=c.message_id "
            "JOIN conversation_messages old ON old.id=o.row_id AND old.scope_type=m.scope_type AND old.scope_id=m.scope_id "
            "WHERE c.row_id>? AND c.revision IN ('edit','recall') AND m.scope_type=? AND m.scope_id=? "
            "AND o.row_id IN (SELECT value FROM json_each(?)) LIMIT 1",
            (after_id, scope_type, scope_id, json.dumps(list(row_ids))),
        ))

    async def reply_message_id(
        self, scope_type: str, scope_id: str, *, row_id: int = 0, message_id: str = "",
    ) -> str:
        """按原文行号或平台 ID 精确核对目标，拒绝撤回、过期版本和多义引用。"""
        return await message_index.reply_message_id(
            await self._get_db(), scope_type, scope_id, row_id=row_id, message_id=message_id,
        )

    async def find_conversation_by_message_id(
        self,
        message_id: str,
        *,
        scope_type: str = "",
        scope_id: str = "",
        limit: int = 5,
        candidate_limit: int = 50,
    ) -> list[dict]:
        """按原生 ID 索引定位未取消的历史行。候选上限只作用于已经精确匹配的记录。"""
        message_id = (message_id or "").strip()
        if not message_id:
            return []
        db = await self._get_db()
        conditions = ["i.message_id=?", f"NOT {CANCELLED}"]
        params: list[str | int] = [message_id]
        if scope_type:
            conditions.append("m.scope_type=?")
            params.append(scope_type)
        if scope_id:
            conditions.append("m.scope_id=?")
            params.append(scope_id)
        params.append(max(1, min(int(limit), int(candidate_limit))))
        # 仅在同一来源内比较版本。撤回优先于迟到的原文或编辑，编辑按平台时间排序。
        order = message_index.REVISION_ORDER if scope_type and scope_id else ""
        rows = await db.execute_fetchall(
            "SELECT m.id,m.scope_type,m.scope_id,m.role,m.content,m.ts_ns,i.reply_to,i.source_ts_ns,i.revision "
            "FROM conversation_message_ids i CROSS JOIN conversation_messages m ON m.id=i.row_id "
            f"WHERE {' AND '.join(conditions)} ORDER BY {order}m.ts_ns DESC,m.id DESC LIMIT ?", params,
        )
        return [
            {"id": r[0], "scope_type": r[1], "scope_id": r[2], "role": r[3], "content": r[4],
             "ts_ns": r[5], "message_id": message_id, "reply_to": r[6], "source_ts_ns": r[7], "revision": r[8]}
            for r in rows
        ]

    async def fetch_conversation_around(
        self,
        *,
        scope_type: str,
        scope_id: str,
        center_ts_ns: int | None = None,
        center_id: int,
        before: int = 2,
        after: int = 2,
    ) -> list[dict]:
        """取指定消息前后若干条同 scope 对话（按时间正序，含中心消息）。"""
        db = await self._get_db()
        before = max(0, int(before))
        after = max(0, int(after))
        columns = "id, scope_type, scope_id, role, content, ts_ns, media_json"
        cursor = await db.execute(
            f"SELECT {columns} FROM conversation_messages WHERE scope_type=? AND scope_id=? AND id=?",
            (scope_type, scope_id, center_id),
        )
        center_row = await cursor.fetchone()
        if not center_row or (center_ts_ns is not None and center_row[5] != center_ts_ns):
            return []
        center_ts_ns = center_row[5]

        older: list[aiosqlite.Row] = []
        if before > 0:
            cursor = await db.execute(
                f"SELECT {columns} FROM conversation_messages "
                "WHERE scope_type=? AND scope_id=? AND (ts_ns, id) < (?, ?) "
                "ORDER BY ts_ns DESC, id DESC LIMIT ?",
                (scope_type, scope_id, center_ts_ns, center_id, before),
            )
            older = list(reversed(list(await cursor.fetchall())))

        newer: list[aiosqlite.Row] = []
        if after > 0:
            cursor = await db.execute(
                f"SELECT {columns} FROM conversation_messages "
                "WHERE scope_type=? AND scope_id=? AND (ts_ns, id) > (?, ?) "
                "ORDER BY ts_ns ASC, id ASC LIMIT ?",
                (scope_type, scope_id, center_ts_ns, center_id, after),
            )
            newer = list(await cursor.fetchall())

        def _row(r: aiosqlite.Row) -> dict:
            return {
                "id": r[0],
                "scope_type": r[1],
                "scope_id": r[2],
                "role": r[3],
                "content": r[4],
                "ts_ns": r[5],
                **({"media": json.loads(r[6])} if r[6] else {}),
            }

        return [_row(r) for r in older] + [_row(center_row)] + [_row(r) for r in newer]

    async def count_pending_conversation_embeddings(self, max_age_days: int = 30) -> int:
        """统计时间窗内待回填向量的对话消息数（统计口径与回填条件一致）。"""
        db = await self._get_db()
        where, params = conversation_maintenance.embedding_filter(max_age_days)
        async with self._write_lock:
            row, = await db.execute_fetchall(f"SELECT COUNT(*) FROM conversation_messages AS m WHERE {where}", params)
        return int(row[0])

    @property
    def can_search_vectors(self) -> bool:
        """未打开时不提前排除语义检索。加载后对话卷独立判断兼容性。"""
        return self._db is None or self._vectors.usable

    async def conversation_embedding_status(self) -> dict[str, object]:
        await self._get_db()
        return self._vectors.status()

    async def reuse_conversation_embeddings(self, revision: str) -> int:
        """用户确认模型未变时核对全量对话向量，保留超出回填时间窗的历史。"""
        async with self._write_tx() as db:
            dims = await self._vectors.reuse(db, revision)
            await db.commit()
            return dims

    async def clear_conversation_embeddings(self, *, only_if_blocked: bool = False) -> int:
        """清空全部对话消息向量（切换 embedding 模型后由后台 worker 重建）。"""
        async with self._write_tx() as db:
            await self._vectors.clear(db, only_if_blocked=only_if_blocked)
            cursor = await db.execute(
                "UPDATE conversation_messages SET embedding_blob=NULL "
                "WHERE embedding_blob IS NOT NULL"
            )
            await db.commit()
            return cursor.rowcount

    async def backfill_conversation_embeddings(
        self,
        embedder: Embedder,
        *,
        scope_type: str = "",
        scope_id: str = "",
        batch_size: int = 32,
        max_age_days: int = 30,
    ) -> int:
        """批量为对话记录中缺少 embedding 的条目补充向量（单次 API 调用处理一批）。

        仅处理 user/assistant 角色的消息（系统消息不需要检索），
        支持限定 scope 加速局部回填；max_age_days>0 时只回填最近时间窗内的
        消息，避免为远古消息浪费 embedding 额度。
        """
        db = await self._get_db()

        batch = self._vectors.prepare(embedder)
        if batch is None:
            return 0
        where, params = conversation_maintenance.embedding_filter(max_age_days, scope_type, scope_id)
        async with self._write_lock:
            rows = list(await db.execute_fetchall(
                f"SELECT id, content FROM conversation_messages AS m WHERE {where} ORDER BY ts_ns, id LIMIT ?",
                (*params, batch_size),
            ))
        if not rows:
            return 0

        vecs = await embedder.embed_text([row[1] for row in rows])
        if len(vecs) != len(rows) or any(len(v) != len(vecs[0]) for v in vecs):
            return 0
        async with self._write_tx() as db:
            if not self._vectors.writable(batch, len(vecs[0])):
                return 0
            count = await conversation_maintenance.save_embeddings(db, [(r[0], r[1]) for r in rows], vecs)
            if count:
                await self._vectors.bind(db, batch, len(vecs[0]))
            await db.commit()
        return count

    async def search_conversation_vector(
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
        """按原窗口语义检索对话向量；评分与证据筛选由检索子模块负责。"""
        await self._get_db()
        if not self._vectors.accepts(query_vec):
            return []
        rows = await self._search.search_vector(
            scope_type, scope_id, query_vec, limit=limit, skip_recent=skip_recent,
            min_score=min_score, scan_limit=scan_limit, visible_only=visible_only, exclude_ids=exclude_ids,
        )
        return rows if self._vectors.accepts(query_vec) else []

    async def search_conversation_keyword(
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
        """在指定会话的历史范围内执行关键词或指定原文检索。"""
        return await self._search.search_keyword(
            scope_type, scope_id, keywords, limit=limit, skip_recent=skip_recent,
            scan_limit=scan_limit, visible_only=visible_only, exclude_ids=exclude_ids, row_id=row_id,
        )

    async def delete_conversation_by_id(self, row_id: int) -> None:
        """按 id 删除单条会话记录。"""
        async with self._write_tx() as db:
            deleted = await db.execute("DELETE FROM conversation_messages WHERE id=? RETURNING scope_type,scope_id", (row_id,))
            if scope := await deleted.fetchone():
                await invalidate_summary(db, scope[0], scope[1], changed_id=row_id)
            await db.commit()
            self.invalidate_conversation_windows()

    async def update_conversation_message(self, row_id: int, new_content: str) -> bool:
        """更新单条会话消息内容（存储层正式 API）。

        改写 content 的同时将 embedding_blob 置 NULL（内容变更使旧向量失效），
        提交后唤醒 embedding worker 异步重建向量。

        Returns:
            True 表示命中并更新了消息；False 表示 row_id 不存在。
        """
        async with self._write_tx() as db:
            cursor = await db.execute(
                "UPDATE conversation_messages SET content=?, embedding_blob=NULL WHERE id=? RETURNING scope_type,scope_id",
                (new_content, row_id),
            )
            scope = await cursor.fetchone()
            if scope is None:
                # 未命中也要提交：UPDATE 已隐式开启事务，挂着不交会污染
                # 共享连接上的后续操作（如迁移的 VACUUM INTO 会因事务中报错）
                await db.commit()
                return False
            await invalidate_summary(db, scope[0], scope[1], changed_id=row_id)
            await db.commit()
            self.invalidate_conversation_windows()
        from agent.memory.embedding import wake_embedding_worker
        wake_embedding_worker()
        return True

    async def clear_conversation(self, *, scope_type: str, scope_id: str) -> int:
        """清空指定 scope 的全部会话记录，返回删除数量。"""
        async with self._write_tx() as db:
            await db.execute("UPDATE reply_checkpoints SET phase=\'history_cleared\' WHERE scope_key=?",
                             (build_entity_scope(scope_type, "", scope_id),))
            cursor = await db.execute(
                "DELETE FROM conversation_messages WHERE scope_type=? AND scope_id=?",
                (scope_type, scope_id),
            )
            await invalidate_summary(db, scope_type, scope_id)
            self.invalidate_conversation_windows()
            await db.commit()
            return cursor.rowcount

    async def sweep_empty_conversations(self, *, min_age_seconds: int = 3600) -> dict[str, int]:
        """仅清理整个会话都已过期、从未出现用户发言的历史及关联记录。"""
        cutoff_ns = time.time_ns() - int(max(0, min_age_seconds) * 1e9)
        async with self._write_tx() as db:
            scopes, report = await conversation_maintenance.sweep_empty(db, cutoff_ns)
            await db.commit()
            if scopes:
                self.invalidate_conversation_windows()
        return report

    async def list_entity_profiles(self) -> list[dict]:
        """列出所有实体画像（含对话计数）。"""
        db = await self._get_db()
        cursor = await db.execute(
            "SELECT scope_type, scope_id, personality, updated_ts_ns, conv_num, conv_update_num "
            "FROM entity_profile ORDER BY updated_ts_ns DESC"
        )
        rows = list(await cursor.fetchall())
        return [
            {
                "scope_type": r[0], "scope_id": r[1], "personality": r[2],
                "updated_ts_ns": r[3], "conv_num": r[4] or 0, "conv_update_num": r[5] or 0,
            }
            for r in rows
        ]

    async def delete_entity_profile(self, *, scope_type: str, scope_id: str) -> None:
        """存储删除入口，保留正文回执供同步恢复。"""
        async with self.profiles.lock:
            old = await self.get_entity_personality(scope_type=scope_type, scope_id=scope_id) or {}
            await self.profiles.commit(
                scope_type, scope_id, "", delete=True, actor="storage",
                expected_revision=profile_revision(scope_type, scope_id, old.get("personality") or ""),
            )

    # ------------------------------------------------------------------
    # 实体别名（跨平台身份关联）
    # ------------------------------------------------------------------

    async def resolve_alias(
        self, scope_type: str, scope_id: str,
    ) -> Optional[tuple[str, str]]:
        """解析别名，返回 (primary_type, primary_id)；无别名时返回 None。"""
        db = await self._get_db()
        cursor = await db.execute(
            "SELECT primary_scope_type, primary_scope_id FROM entity_alias "
            "WHERE scope_type=? AND scope_id=?",
            (scope_type, scope_id),
        )
        row = await cursor.fetchone()
        if not row:
            return None
        return (row[0], row[1])

    async def set_alias(
        self,
        *,
        scope_type: str,
        scope_id: str,
        primary_scope_type: str,
        primary_scope_id: str,
    ) -> None:
        """设置别名映射（source → primary）。"""
        now = time.time_ns()
        async with self.profiles.lock, self._write_tx() as db:
            await db.execute(
                """
                INSERT INTO entity_alias(scope_type, scope_id, primary_scope_type, primary_scope_id, created_ts_ns)
                VALUES(?,?,?,?,?)
                ON CONFLICT(scope_type, scope_id) DO UPDATE SET
                  primary_scope_type=excluded.primary_scope_type,
                  primary_scope_id=excluded.primary_scope_id,
                  created_ts_ns=excluded.created_ts_ns
                """,
                (scope_type, scope_id, primary_scope_type, primary_scope_id, int(now)),
            )
            self.invalidate_conversation_windows()
            await db.commit()

    async def remove_alias(self, *, scope_type: str, scope_id: str) -> bool:
        """移除别名，返回是否有记录被删除。"""
        async with self.profiles.lock, self._write_tx() as db:
            cursor = await db.execute(
                "DELETE FROM entity_alias WHERE scope_type=? AND scope_id=?",
                (scope_type, scope_id),
            )
            if cursor.rowcount:
                self.invalidate_conversation_windows()
            await db.commit()
            return cursor.rowcount > 0

    async def list_aliases(self) -> list[dict]:
        """列出所有别名关系。"""
        db = await self._get_db()
        cursor = await db.execute(
            "SELECT scope_type, scope_id, primary_scope_type, primary_scope_id, created_ts_ns "
            "FROM entity_alias ORDER BY created_ts_ns DESC"
        )
        rows = list(await cursor.fetchall())
        return [
            {
                "scope_type": r[0], "scope_id": r[1],
                "primary_scope_type": r[2], "primary_scope_id": r[3],
                "created_ts_ns": r[4],
            }
            for r in rows
        ]

    async def get_aliases_for_primary(
        self, scope_type: str, scope_id: str,
    ) -> list[dict]:
        """获取某个 primary 下的所有别名。"""
        db = await self._get_db()
        cursor = await db.execute(
            "SELECT scope_type, scope_id FROM entity_alias "
            "WHERE primary_scope_type=? AND primary_scope_id=?",
            (scope_type, scope_id),
        )
        rows = list(await cursor.fetchall())
        return [{"scope_type": r[0], "scope_id": r[1]} for r in rows]
