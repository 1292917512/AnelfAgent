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
