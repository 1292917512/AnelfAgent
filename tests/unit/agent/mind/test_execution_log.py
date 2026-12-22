"""工作回溯覆盖当前卷、原会话和父消息的完整生命周期。"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from agent.memory import conversation_tools
from agent.mind.execution.recovery import recover_interrupted_replies
from agent.mind.execution.reply_finalize import _compact_summary_for_history
from agent.mind.tools.execution_log import get_execution_log
from agent.mind.tools.ports import mind_port
from agent.storage.sqlite_backend import SqliteBackend
from agent.storage.storage_router import StorageRouter
from agent.storage.work_history import HISTORY_DEPTH, WorkReceipt
from core.conversation_scope import bind_scope, reset_scope


def _full_summary(n: int) -> str:
    lines = [f"  #{i} tool_{i}(arg={i}) → ok" for i in range(1, n + 1)]
    return f"[已执行操作摘要] 本轮共执行 {n} 次工具\n" + "\n".join(lines)


async def _append(db: SqliteBackend, suffix: str, summary: str) -> bool:
    from agent.messages import build_entity_scope, build_scope_id
    scope = build_entity_scope("user", "webui", "anelf", suffix)
    return await db.append_conversation(scope_type="user", scope_id=build_scope_id("webui", "anelf", "#" + suffix),
                                        role="system", content=_compact_summary_for_history(summary),
                                        work=WorkReceipt(scope, summary))


def test_history_compact() -> None:
    assert _compact_summary_for_history(_full_summary(5)) == _full_summary(5)
    full = _full_summary(25)
    compact = _compact_summary_for_history(full).splitlines()
    assert len(compact) == 6 and "get_execution_log" in compact[0] and "此前 20 条已省略" in compact[0]
    assert compact[1:] == full.splitlines()[-5:]


async def test_work_survives_restart_and_parent_controls_visibility(tmp_path, monkeypatch) -> None:
    path = str(tmp_path / "main.db")
    scope = "user_webui:anelf#a"
    db = SqliteBackend(db_path=path)
    try:
        for i in range(HISTORY_DEPTH + 2):
            await _append(db, "a", _full_summary(i + 5))
        await _append(db, "b", _full_summary(2))
    finally:
        await db.close()
    db = SqliteBackend(db_path=path)
    token = bind_scope(scope)
    monkeypatch.setattr(mind_port, "_box", [SimpleNamespace(conversation_data=SimpleNamespace(router=StorageRouter(db)))])
    try:
        rows = await db.recent_work(scope, 99)
        assert len(rows) == HISTORY_DEPTH
        monkeypatch.setattr(conversation_tools, "_get_sqlite", lambda: db)
        same = json.loads(await conversation_tools.get_conversation("user", scope))["messages"]
        assert json.loads(await conversation_tools.get_conversation())["messages"] == same
        original = json.loads(await conversation_tools.get_conversation(row_id=same[0]["id"]))["messages"]
        assert len(original) == 1 and original[0]["content"] == same[0]["content"]
        parent = json.loads(await conversation_tools.get_conversation("user", "webui:anelf"))
        assert parent["messages"] == [] and "hint" in parent
        previews = [item["work_receipt"] for item in same if "work_receipt" in item]
        assert len(previews) == 2 and "#1 tool_1" in previews[0]["excerpt"]
        assert all(len(item["excerpt"].encode()) <= 800 for item in previews)
        other = json.loads(await conversation_tools.get_conversation("user", "webui:anelf#b"))["messages"]
        assert other and all("work_receipt" not in item for item in other)
        assert "#1 tool_1" in (await get_execution_log()) and "#14 tool_14" in rows[0].summary
        await db.update_conversation_message(rows[0].row_id, "edited")
        await db.delete_conversation_by_id(rows[1].row_id)
        assert not await db.recent_work(scope, row_id=rows[0].row_id)
        assert not await db.recent_work(scope, row_id=rows[1].row_id)
        await db.clear_conversation(scope_type="user", scope_id="webui:anelf#a")
        assert "暂无执行日志" in await get_execution_log(3)
        assert len(await db.recent_work("user_webui:anelf#b")) == 1
        tok = bind_scope("reflect:unowned")
        try:
            assert "无会话上下文" in await get_execution_log()
        finally:
            reset_scope(tok)
    finally:
        reset_scope(token)
        await db.close()


@pytest.mark.parametrize("cleared", [False, True])
async def test_recovery_consumes_once_and_respects_clear(tmp_path, cleared) -> None:
    db = SqliteBackend(db_path=str(tmp_path / "recover.db"))
    router = StorageRouter(db)
    scope = "user_webui:anelf#a"
    try:
        await db.record_reply_checkpoint(scope, "webui")
        epoch = (await db.load_reply_checkpoints())[0]["started_ns"]
        for i in range(14):
            await db.append_reply_tool_row(scope, "checked", str(i), "ack", "ok")
        if cleared:
            await db.clear_conversation(scope_type="user", scope_id="webui:anelf#a")
            assert not await _append(db, "a", _full_summary(14))
        assert await recover_interrupted_replies(router) == int(not cleared)
        assert not await db.append_conversation(scope_type="user", scope_id="webui:anelf#a", role="system",
                                                 content="late recovery", work=WorkReceipt(scope, "", checkpoint_ns=epoch))
        assert await recover_interrupted_replies(router) == 0 and not await db.load_reply_checkpoints()
        rows = await db.recent_work(scope)
        if cleared:
            assert not rows
        else:
            assert "已登记 14 条" in rows[0].summary and "#14 checked" in rows[0].summary
    finally:
        await db.close()
