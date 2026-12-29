"""lookup_message：按 [message_id:xxx] 精确查找会话（含窗口外）。"""

from __future__ import annotations

import json
import time
from unittest.mock import patch

from agent.memory import conversation_tools as memory_tools
from agent.storage.sqlite_backend import SqliteBackend
from core.tags import tag_label


def _msg(message_id: str, body: str, *, reply_to: str = "") -> str:
    parts = [
        tag_label("time", "2026年01月01日12时00分00秒"),
        tag_label("message_id", message_id),
    ]
    if reply_to:
        parts.append(tag_label("reply_to", reply_to) + "被引用预览")
    return "".join(parts) + "\n" + body


class TestFindByMessageId:
    async def test_exact_match_ignores_prefix_collision(self, sqlite: SqliteBackend) -> None:
        """``12`` 不得误命中 ``123``。"""
        t0 = time.time_ns()
        await sqlite.append_conversation(
            scope_type="group", scope_id="g1", role="user",
            content=_msg("123", "长 ID"), ts_ns=t0,
        )
        await sqlite.append_conversation(
            scope_type="group", scope_id="g1", role="user",
            content=_msg("12", "短 ID"), ts_ns=t0 + 1,
        )

        hits_12 = await sqlite.find_conversation_by_message_id(
            "12", scope_type="group", scope_id="g1",
        )
        hits_123 = await sqlite.find_conversation_by_message_id(
            "123", scope_type="group", scope_id="g1",
        )

        assert len(hits_12) == 1 and "短 ID" in hits_12[0]["content"]
        assert len(hits_123) == 1 and "长 ID" in hits_123[0]["content"]

    async def test_neighbors_around_target(self, sqlite: SqliteBackend) -> None:
        t0 = time.time_ns()
        for i, mid in enumerate(("a", "b", "c", "d", "e")):
            await sqlite.append_conversation(
                scope_type="user", scope_id="u1", role="user",
                content=_msg(mid, f"正文{mid}"), ts_ns=t0 + i,
            )

        hits = await sqlite.find_conversation_by_message_id(
            "c", scope_type="user", scope_id="u1",
        )
        assert len(hits) == 1
        around = await sqlite.fetch_conversation_around(
            scope_type="user",
            scope_id="u1",
            center_ts_ns=hits[0]["ts_ns"],
            center_id=hits[0]["id"],
            before=1,
            after=1,
        )
        bodies = [r["content"] for r in around]
        assert any("正文b" in c for c in bodies)
        assert any("正文c" in c for c in bodies)
        assert any("正文d" in c for c in bodies)
        assert not any("正文a" in c for c in bodies)
        assert not any("正文e" in c for c in bodies)


class TestLookupMessageTool:
    async def test_lookup_by_reply_to_id(self, sqlite: SqliteBackend) -> None:
        t0 = time.time_ns()
        await sqlite.append_conversation(
            scope_type="group", scope_id="99", role="user",
            content=_msg("orig-1", "原始完整内容"), ts_ns=t0,
        )
        await sqlite.append_conversation(
            scope_type="group", scope_id="99", role="user",
            content=_msg("cur-2", "引用回复", reply_to="orig-1"), ts_ns=t0 + 1,
        )

        with patch.object(memory_tools, "_get_sqlite", return_value=sqlite):
            with patch.object(
                memory_tools, "_resolve_lookup_scope", return_value=("group", "99"),
            ):
                raw = await memory_tools.lookup_message(message_id="orig-1")

        data = json.loads(raw)
        assert data["found"] is True
        assert data["message_id"] == "orig-1"
        assert "原始完整内容" in data["target"]["content"]
        assert any(item.get("is_target") for item in data["context"])

    async def test_not_found(self, sqlite: SqliteBackend) -> None:
        with patch.object(memory_tools, "_get_sqlite", return_value=sqlite):
            with patch.object(
                memory_tools, "_resolve_lookup_scope", return_value=("user", "1"),
            ):
                raw = await memory_tools.lookup_message(message_id="missing")

        data = json.loads(raw)
        assert data["found"] is False
        assert "未找到" in data["message"]


async def test_same_number_elsewhere_is_a_candidate_only(sqlite: SqliteBackend) -> None:
    await sqlite.append_conversation(scope_type="group", scope_id="telegram:-2", role="user",
                                     content=_msg("42", "预算 700"))
    with patch.object(memory_tools, "_get_sqlite", return_value=sqlite), patch.object(
        memory_tools, "current_scope", return_value="group_telegram:-1",
    ):
        data = json.loads(await memory_tools.lookup_message("42"))
        assert data["searched_global"] and not data["found"] and "target" not in data
        assert data["candidates"][0]["preview"] == "预算 700"
        assert data["candidates"][0]["scope"] == "group_telegram:-2"
        explicit = json.loads(await memory_tools.lookup_message("42", scope_id="group_telegram:-1"))
        assert not explicit["found"] and not explicit["searched_global"]
        chosen = json.loads(await memory_tools.lookup_message("42", scope_id=data["candidates"][0]["scope"]))
        assert chosen["found"] and not chosen["searched_global"]
        assert "预算 700" in chosen["target"]["content"]


async def test_upgrade_indexes_only_incoming_headers_and_deletes_aliases(tmp_path) -> None:
    import sqlite3

    path = tmp_path / "history.sqlite"
    message_id = "42_%[x]"
    key = {"scope_type": "group", "scope_id": "telegram:-2"}
    db = SqliteBackend(db_path=str(path))
    await db._get_db()
    await db.close()
    conn = sqlite3.connect(path)
    try:
        conn.execute("DROP TRIGGER delete_message_ids")
        conn.execute("DROP TABLE conversation_message_ids")
        original = _msg(message_id, "最早的原话", reply_to="other")
        entries = [("user", original), ("assistant", _msg("not-real", "旧助手"))]
        entries.extend(("user", _msg(str(i), "引用 " + original)) for i in range(60))
        conn.executemany(
            "INSERT INTO conversation_messages(scope_type,scope_id,role,content,ts_ns) VALUES('group','telegram:-2',?,?,?)",
            ((role, body, i + 1) for i, (role, body) in enumerate(entries)),
        )
        conn.commit()
    finally:
        conn.close()
    db = SqliteBackend(db_path=str(path))
    try:
        hits = await db.find_conversation_by_message_id(message_id, **key, candidate_limit=1)
        assert len(hits) == 1 and hits[0]["reply_to"] == "other"
        assert not await db.find_conversation_by_message_id("not-real")
        row = await db.insert_conversation(**key, role="assistant", content="回答",
                                           message_ids=("x", "y", "x"), reply_to=message_id)
        assert row
        assert (await db.find_conversation_by_message_id("y"))[0]["reply_to"] == message_id
        await db.delete_conversation_by_id(row)
        sql = await db._get_db()
        assert not await sql.execute_fetchall("SELECT 1 FROM conversation_message_ids WHERE row_id=?", (row,))
    finally:
        await db.close()


async def test_revision_order_and_thread_root_lookup_keep_other_room_separate(sqlite: SqliteBackend) -> None:
    from agent.messages import MessageGroupUser, build_entity_scope
    from agent.messages.revision import MessageRevision
    from agent.storage.data_center import ConversationData
    from agent.storage.storage_router import StorageRouter
    from core.conversation_scope import bind_scope, reset_scope
    from core.tags import strip_message_meta_tags

    data = ConversationData(StorageRouter(sqlite=sqlite))
    original = MessageGroupUser(uid="U1", group_id="C1", adapter_key="slack", adapter_message_id="100.1",
                                text_content="周三", to_me=True)
    assert await data.add_conversation_record_by_everything(original)

    async def change(action, event_id, second, text, room="C1"):
        return await data.add_conversation_record_by_everything(MessageGroupUser(
            uid="U1", group_id=room, adapter_key="slack", adapter_message_id="100.1",
            message_kind="event", revision=MessageRevision(action=action, event_id=event_id),
            text_content=text, source_ts_ns=second * 10**9, trigger_mind=False,
        ))

    async def lookup(key="100.1"):
        token = bind_scope(build_entity_scope("group", "slack", "C1", "thread:100.1"))
        try:
            with patch.object(memory_tools, "_get_sqlite", return_value=sqlite):
                return json.loads(await memory_tools.lookup_message(key, context_after=0, context_before=0))
        finally:
            reset_scope(token)

    ids = frozenset([original._conversation_row_id])
    assert await change("edit", "e2", 20, "周五", "C2")
    assert not await sqlite.inputs_revised("group", original.scope_id, ids, after_id=original._conversation_row_id)
    assert await change("edit", "e2", 20, "周五")
    assert not await change("edit", "e2", 20, "周五，重复送达时预览不同")
    assert await change("edit", "e1", 15, "周四")
    assert await sqlite.inputs_revised("group", original.scope_id, ids, after_id=original._conversation_row_id)
    current = await lookup()
    assert current["target"]["event_id"] == "e2" and current["target"]["revision"] == "edit"
    assert "周五" in current["target"]["content"] and not current["searched_global"]
    assert await change("recall", "e3", 30, "取消")
    assert await change("edit", "late", 25, "周六")
    latest = await lookup()
    assert latest["target"]["revision"] == "recall" and latest["target"]["event_id"] == "e3"
    assert latest["scope"] == "group:slack:C1" and "撤回" in latest["hint"]
    assert strip_message_meta_tags(latest["target"]["content"]).strip() == "取消"
    event, = await sqlite.find_conversation_by_message_id("e1", scope_type="group", scope_id=original.scope_id)
    assert "周四" in event["content"]
    rows = await sqlite.fetch_live_conversation(scope_type="group", scope_id=original.scope_id, limit=10)
    assert len(rows) == 5 and "周三" in rows[0]["content"]


async def test_read_by_row_uses_returned_address_and_same_visibility_as_page(sqlite: SqliteBackend) -> None:
    from agent.messages import build_entity_scope, build_session_scope_id

    target = build_entity_scope("user", "webui", "member", "thread:1")
    sid = build_session_scope_id("webui", "member", "thread:1")
    visible = await sqlite.insert_conversation(scope_type="user", scope_id=sid, role="user", content="原话")
    with patch("agent.session_memory.effective_mode", return_value="off"):
        excluded = await sqlite.insert_conversation(scope_type="user", scope_id=sid, role="user", content="不可跨域")
    await sqlite.sessions.reserve(target, "withdraw", "payload")
    cancelled = await sqlite.insert_conversation(
        scope_type="user", scope_id=sid, role="user", content="已撤销", adapter_key="webui", message_id="withdraw",
    )
    assert (await sqlite.sessions.cancel_queued(target, "withdraw"))["status"] == "cancelled"
    assert visible and excluded and cancelled
    read = memory_tools.get_conversation
    with patch.object(memory_tools, "_get_sqlite", return_value=sqlite), patch.object(
        memory_tools, "current_scope", return_value="_global",
    ):
        page = json.loads(await read(scope_id=target))
        assert [r["id"] for r in page["messages"]] == [visible]
        by_id = json.loads(await read(page["scope_type"], page["scope_id"], row_id=visible))
        assert by_id == page == json.loads(await read(scope_id=page["scope"], row_id=visible))
        assert json.loads(await read("group", target, row_id=visible))["cause"] == "param"
        assert json.loads(await read(row_id=visible))["cause"] == "param"
        assert not json.loads(await read("user", "webui:member#thread:2", row_id=visible))["messages"]
        for hidden in (excluded, cancelled):
            assert not json.loads(await read(scope_id=target, row_id=hidden))["messages"]
            assert "error" in json.loads(await read(scope_id=target, before_id=hidden))
        assert "error" in json.loads(await read(scope_id=target, row_id=visible, before_id=visible))
        assert "error" in json.loads(await read(scope_id=target, offset=1))
