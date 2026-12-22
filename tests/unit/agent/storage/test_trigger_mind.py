"""触发标记、逐条确认与旧库升级。"""

from __future__ import annotations

import pytest

from agent.messages.everything import Everything
from agent.storage.data_center import ConversationData
from agent.storage.sqlite_backend import SqliteBackend
from agent.storage.storage_router import StorageRouter


class TestTriggerMindColumn:
    async def test_append_marks_trigger_mind_false(self, sqlite: SqliteBackend) -> None:
        """trigger_mind=False 的消息入库后可被恢复扫描识别。"""
        await sqlite.append_conversation(
            scope_type="group",
            scope_id="qq:390320020",
            role="user",
            content="[time:2026-08-08 10:00:00][uid:123] 群里闲聊",
            adapter_key="qq",
            trigger_mind=False,
        )
        rows = await sqlite.pending_replies(0)
        assert not rows

    async def test_default_trigger_mind_true(self, sqlite: SqliteBackend) -> None:
        """默认 append（assistant/system/普通用户消息）视为触发思考。"""
        await sqlite.append_conversation(
            scope_type="user",
            scope_id="qq:123",
            role="user",
            content="[time:2026-08-08 10:00:00][uid:123] 你好",
            adapter_key="qq",
        )
        rows = await sqlite.pending_replies(0)
        assert len(rows) == 1

    async def test_chatter_does_not_mask_pending_mention(self, sqlite: SqliteBackend) -> None:
        """后来的闲聊不触发思考，也不会清除先前的 @。"""
        base = dict(scope_type="group", scope_id="qq:1", role="user", adapter_key="qq")
        await sqlite.append_conversation(**base, content="[time:t1][uid:1] 闲聊", ts_ns=100, trigger_mind=False)
        await sqlite.append_conversation(**base, content="[time:t2][uid:1] @bot 在吗", ts_ns=200, trigger_mind=True)
        rows = await sqlite.pending_replies(0)
        assert len(rows) == 1

        await sqlite.append_conversation(
            **base, content="[time:t3][uid:1] 又没 @ 的闲聊", ts_ns=300, trigger_mind=False
        )
        rows = await sqlite.pending_replies(0)
        assert [r["ts_ns"] for r in rows] == [200]
        assert rows == await sqlite.pending_replies(0)
        await sqlite.acknowledge_inputs("group_qq:other", frozenset({rows[0]["id"]}))
        assert rows == await sqlite.pending_replies(0)
        await sqlite.acknowledge_inputs("group_qq:1", frozenset({rows[0]["id"]}))
        assert not await sqlite.pending_replies(0)

    async def test_bulk_confirmation_keeps_other_scope_and_missing_inputs(self, sqlite: SqliteBackend) -> None:
        db = await sqlite._get_db()
        await db.executemany(
            "INSERT INTO conversation_messages(scope_type,scope_id,role,content,ts_ns,reply_pending) "
            "VALUES ('user',?,'user','[uid:1] 请求',?,1)",
            [("qq:1" if n != 42 else "telegram:1", n) for n in range(1, 1002)],
        )
        await db.commit()
        rows = await sqlite.pending_replies(0)
        ids = frozenset(r["id"] for r in rows if r["ts_ns"] not in {77, 1001})
        updates: list[str] = []
        await db.set_trace_callback(lambda sql: updates.append(sql) if sql.lstrip().startswith("UPDATE") else None)
        try:
            await sqlite.acknowledge_inputs("user_qq:1", ids)
        finally:
            await db.set_trace_callback(None)
        assert [r["ts_ns"] for r in await sqlite.pending_replies(0)] == [42, 77, 1001]
        assert len(updates) == 1
        plan = await db.execute_fetchall("EXPLAIN QUERY PLAN " + updates[0])
        assert any("INTEGER PRIMARY KEY" in r[3] for r in plan)

    async def test_fresh_db_schema_complete(self, sqlite: SqliteBackend) -> None:
        """新库建表即含全部列（schema 一次到位，无懒迁移）。"""
        db = await sqlite._get_db()
        cursor = await db.execute("PRAGMA table_info(conversation_messages)")
        cols = {row[1] for row in await cursor.fetchall()}
        assert {
            "id",
            "scope_type",
            "scope_id",
            "role",
            "content",
            "ts_ns",
            "adapter_key",
            "trigger_mind",
            "reply_pending",
            "embedding_blob",
        } <= cols


class TestDataCenterPassthrough:
    async def test_everything_trigger_mind_persisted(self, tmp_path) -> None:
        """data_center 入库链路把 Everything.trigger_mind 透传到存储层。"""
        sqlite = SqliteBackend(db_path=str(tmp_path / "agent.sqlite3"))
        try:
            conv = ConversationData(StorageRouter(sqlite=sqlite))
            await conv.add_conversation_record_by_everything(
                Everything(uid=123, adapter_key="qq", content="在吗", trigger_mind=False)
            )
            rows = await sqlite.pending_replies(0)
            assert not rows
            db = await sqlite._get_db()
            assert (await (await db.execute("SELECT trigger_mind FROM conversation_messages")).fetchone())[0] == 0
        finally:
            await sqlite.close()


@pytest.mark.parametrize("has_trigger", [True, False])
async def test_upgrade_only_restores_legacy_tail_and_never_reopens_confirmed_input(tmp_path, has_trigger: bool) -> None:
    import sqlite3

    path = tmp_path / "old.sqlite3"
    db = sqlite3.connect(path)
    db.execute("""CREATE TABLE conversation_messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT, scope_type TEXT, scope_id TEXT, role TEXT, content TEXT,
        ts_ns INTEGER, adapter_key TEXT)""")
    db.executemany("INSERT INTO conversation_messages VALUES(NULL,'user',?,?,'[uid:1] hello',100,'qq')",
                   [("qq:1", "user"), ("qq:1", "assistant"), ("qq:2", "user"), ("qq:3", "system")])
    if has_trigger:
        db.execute("ALTER TABLE conversation_messages ADD COLUMN trigger_mind INTEGER DEFAULT 1")
        db.execute("ALTER TABLE conversation_messages ADD COLUMN embedding_blob BLOB")
    db.commit()
    db.close()
    for attempt in range(2):
        backend = SqliteBackend(db_path=str(path))
        try:
            assert await backend.count_conversation(scope_type="user", scope_id="qq:1") == 2
            conn = await backend._get_db()
            indexes = await conn.execute_fetchall("PRAGMA index_list(conversation_messages)")
            assert {"idx_conversation_scope_row", "idx_embedding_queue"} <= {r[1] for r in indexes}
            assert await backend.count_pending_conversation_embeddings(max_age_days=0) == 3
            rows = await backend.pending_replies(0)
            if has_trigger and attempt == 0:
                assert [r["scope_id"] for r in rows] == ["qq:2"]
                await backend.acknowledge_inputs("user_qq:2", frozenset({rows[0]["id"]}))
            else:
                assert not rows
        finally:
            await backend.close()


async def test_receipt_and_input_acknowledgement_commit_together(sqlite: SqliteBackend) -> None:
    import sqlite3

    from agent.storage.work_history import WorkReceipt

    scope = "user_webui:1#session"
    source = dict(scope_type="user", scope_id="webui:1#session")
    for text in ("先到", "后到"):
        await sqlite.append_conversation(**source, role="user", content=f"[time:t][uid:1] {text}")
    await sqlite.record_reply_checkpoint(scope, adapter_key="webui", phase="reply")
    rows = await sqlite.pending_replies(0)
    work = WorkReceipt(scope, "工作已完成", input_ids=frozenset({rows[0]["id"]}))
    db = await sqlite._get_db()
    await db.execute("""
        CREATE TEMP TRIGGER fail_settlement BEFORE UPDATE OF phase ON reply_checkpoints
        BEGIN SELECT RAISE(ABORT, 'fault'); END
    """)
    with pytest.raises(sqlite3.IntegrityError, match="fault"):
        await sqlite.insert_conversation(**source, role="system", content="回执", work=work)
    assert await sqlite.pending_replies(0) == rows
    assert not await sqlite.recent_work(scope)
    await db.execute("DROP TRIGGER fail_settlement")
    await sqlite.insert_conversation(**source, role="system", content="回执", work=work)
    assert await sqlite.pending_replies(0) == rows[1:]
    assert (await sqlite.recent_work(scope))[0].summary == work.summary
