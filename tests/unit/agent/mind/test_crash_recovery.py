"""崩溃尾部修复（agent.mind.execution.recovery）单元测试。

覆盖：检查点表的写/清/加载、崩溃残留扫描注入中断元消息、非法 scope 处理、
注入失败保留行（at-least-once）、崩溃上下文随元消息注入。
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiosqlite
import pytest

from agent.mind.execution.recovery import (
    INTERRUPTED_NOTICE,
    build_interrupted_notice,
    collect_crash_context,
    recover_interrupted_replies,
)
from agent.storage.data_center import ConversationData
from agent.storage.sqlite_backend import SqliteBackend
from agent.storage.storage_router import StorageRouter
from core import crash_report


@pytest.fixture()
async def conv_data(tmp_path):
    sqlite = SqliteBackend(db_path=str(tmp_path / "crash.sqlite3"))
    data = ConversationData(StorageRouter(sqlite=sqlite))
    await data.router.sqlite._ensure_init()
    yield data
    await sqlite.close()


@pytest.mark.parametrize("cancel", [False, True])
async def test_profile_claim_survives_failure_and_cancellation(conv_data, monkeypatch, cancel):
    from agent.messages import EntityData
    from agent.mind.prefrontal_cortex import PrefrontalCortex
    from core.config import ConfigManager

    ConfigManager.set("pfc_persist_enabled", True)
    db = conv_data.router.sqlite
    entered = asyncio.Event()
    release = asyncio.Event()

    async def load(_group, uid, _adapter):
        if uid == "first":
            entered.set()
            await release.wait()
            raise OSError("资料暂不可用")
        return EntityData(uid=uid, group_id=_group, adapter_key=_adapter)

    pending = []
    monkeypatch.setattr("agent.mind.prefrontal_cortex.spawn",
                        lambda coro, *, name: pending.append(asyncio.create_task(coro, name=name)))
    pfc = PrefrontalCortex(SimpleNamespace(get_anything=load), conv_data)
    for uid in ("first", "second"):
        pfc.requeue_analysis(0, uid, "qq")
    await asyncio.gather(*pending)
    before = await db.load_pending_tasks()
    assert len(before) == 2
    taking = asyncio.create_task(pfc.pop_analysis_task())
    await asyncio.wait_for(entered.wait(), 2)
    pfc.requeue_analysis(0, "first", "qq")
    if cancel:
        taking.cancel()
    else:
        release.set()
    with pytest.raises(asyncio.CancelledError if cancel else OSError):
        await taking
    await asyncio.gather(*pending)
    assert await db.load_pending_tasks() == before
    assert (await pfc.pop_analysis_task()).uid == "second"
    await asyncio.gather(*pending)
    cached = EntityData(uid="first", group_id="previous", adapter_key="qq")
    restored = PrefrontalCortex(SimpleNamespace(get_anything=AsyncMock(return_value=cached)), conv_data)
    assert restored.restore_persisted_tasks(await db.load_pending_tasks()) == 1
    task = await restored.pop_analysis_task()
    assert task.uid == "first" and task.group_id == 0 and cached.group_id == "previous"
    assert task.personality is cached.personality
    assert await restored.pop_analysis_task() is None
    await asyncio.gather(*pending)
    assert not await db.load_pending_tasks()


class TestReplyCheckpoints:
    async def test_record_and_load(self, conv_data) -> None:
        sqlite = conv_data.router.sqlite
        await sqlite.record_reply_checkpoint("user_qq:123", adapter_key="qq", phase="reply")
        rows = await sqlite.load_reply_checkpoints()
        assert len(rows) == 1
        assert rows[0]["scope_key"] == "user_qq:123"
        assert rows[0]["adapter_key"] == "qq"
        assert rows[0]["phase"] == "reply"

    async def test_clear_removes_row(self, conv_data) -> None:
        sqlite = conv_data.router.sqlite
        await sqlite.record_reply_checkpoint("user_qq:123")
        await sqlite.clear_reply_checkpoint("user_qq:123")
        assert await sqlite.load_reply_checkpoints() == []

    async def test_record_replaces_same_scope(self, conv_data) -> None:
        sqlite = conv_data.router.sqlite
        await sqlite.record_reply_checkpoint("user_qq:1", iteration=1)
        await sqlite.record_reply_checkpoint("user_qq:1", iteration=5)
        rows = await sqlite.load_reply_checkpoints()
        assert len(rows) == 1
        assert rows[0]["iteration"] == 5


class TestRecoverInterrupted:
    async def test_injects_notice_and_clears(self, conv_data) -> None:
        sqlite = conv_data.router.sqlite
        await sqlite.record_reply_checkpoint("user_qq:123", adapter_key="qq")
        recovered = await recover_interrupted_replies(conv_data.router)
        assert recovered == 1
        # 检查点已清除
        assert await sqlite.load_reply_checkpoints() == []
        # 中断元消息已写入对话历史
        msgs = await sqlite.fetch_conversation(scope_type="user", scope_id="qq:123", limit=10)
        assert any(m["content"] == INTERRUPTED_NOTICE and m["role"] == "system" for m in msgs)

    async def test_group_scope_injects(self, conv_data) -> None:
        sqlite = conv_data.router.sqlite
        await sqlite.record_reply_checkpoint("group_feishu:456", adapter_key="feishu")
        recovered = await recover_interrupted_replies(conv_data.router)
        assert recovered == 1
        msgs = await sqlite.fetch_conversation(scope_type="group", scope_id="feishu:456", limit=10)
        assert any(m["content"] == INTERRUPTED_NOTICE for m in msgs)

    async def test_invalid_scope_cleared_without_injection(self, conv_data) -> None:
        sqlite = conv_data.router.sqlite
        # 非法 scope（非 user/group 前缀）：直接清除，不注入
        await sqlite.record_reply_checkpoint("bogus_scope_x")
        recovered = await recover_interrupted_replies(conv_data.router)
        assert recovered == 0
        assert await sqlite.load_reply_checkpoints() == []

    async def test_no_checkpoints_noop(self, conv_data) -> None:
        assert await recover_interrupted_replies(conv_data.router) == 0

    async def test_injected_notice_does_not_trigger_mind(self, conv_data) -> None:
        """中断元消息 trigger_mind=False，不触发新一轮思考（直接查库验证）。"""
        sqlite = conv_data.router.sqlite
        await sqlite.record_reply_checkpoint("user_qq:123")
        await recover_interrupted_replies(conv_data.router)
        db = await sqlite._get_db()
        cursor = await db.execute(
            "SELECT trigger_mind FROM conversation_messages WHERE content=?",
            (INTERRUPTED_NOTICE,),
        )
        row = await cursor.fetchone()
        assert row is not None
        assert row[0] == 0

    async def test_crash_context_attached_to_notice(self, conv_data) -> None:
        """有崩溃上下文时，元消息附带崩溃信息。"""
        sqlite = conv_data.router.sqlite
        await sqlite.record_reply_checkpoint("user_qq:123", adapter_key="qq")
        context = "上一次进程崩溃：SIGSEGV（ladybug 段错误）"
        recovered = await recover_interrupted_replies(conv_data.router, context)
        assert recovered == 1
        msgs = await sqlite.fetch_conversation(scope_type="user", scope_id="qq:123", limit=10)
        injected = [m["content"] for m in msgs if m["role"] == "system"]
        assert len(injected) == 1
        assert injected[0].startswith(INTERRUPTED_NOTICE)
        assert context in injected[0]


class TestCrashContext:
    def test_notice_without_context_unchanged(self) -> None:
        assert build_interrupted_notice() == INTERRUPTED_NOTICE
        assert build_interrupted_notice("") == INTERRUPTED_NOTICE

    def test_notice_with_context_appends(self) -> None:
        notice = build_interrupted_notice("崩溃摘要")
        assert notice.startswith(INTERRUPTED_NOTICE)
        assert "崩溃摘要" in notice

    async def test_collect_context_consumes_state(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        state_path = tmp_path / "crash_state.json"
        state_path.write_text(json.dumps({
            "exit_code": 139,
            "signal": "SIGSEGV",
            "crashed_at": "2026-08-16T08:08:00+0800",
            "crash_count": 1,
        }), encoding="utf-8")
        monkeypatch.setattr(crash_report, "CRASH_STATE_PATH", state_path)
        monkeypatch.setattr(crash_report, "_diagnostic_report_dirs", lambda: [])

        context = collect_crash_context()
        assert "SIGSEGV" in context
        assert "139" in context
        # 收集不再提前标记（恢复失败不丢上下文）；标记后重复收集返回空串
        assert collect_crash_context() != ""
        crash_report.mark_crash_reported()
        assert collect_crash_context() == ""

    def test_collect_context_no_state(self, tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            crash_report, "CRASH_STATE_PATH", tmp_path / "absent.json",
        )
        assert collect_crash_context() == ""


class TestReplyToolJournal:
    """主回复工具日志：回合存取/渲染截断、崩溃恢复注入操作清单。"""

    @pytest.mark.parametrize("conflict", [False, True])
    async def test_duplicate_call_id_has_one_effect_and_one_paired_receipt(self, conv_data, monkeypatch, conflict):
        from agent.llm import ChatResult
        from agent.llm.response_parsing import _parse_tool_calls
        from agent.mind.execution import tool_execution as execution
        from agent.mind.execution.reply_journal import ReplyToolJournal
        from agent.mind.guardrails import GuardrailController
        from core.entity import EntityRegistry
        from core.tool_schema import extract_tool_params

        counts = []

        def counter(value: int) -> str:
            counts.append(value)
            return '{"ok":true}'

        name = "test_batch_counter"
        EntityRegistry.register_tool(name=name, func=counter, params=extract_tool_params(counter), group="tests")
        monkeypatch.setattr(execution, "check_tool_permission", AsyncMock(return_value=None))
        mind = SimpleNamespace(model_invoker=SimpleNamespace(get_context_length=lambda: 0),
                               set_phase=lambda phase: None, memory_store=None)
        raw = [{"id": key, "type": "function", "function": {"name": name, "arguments": args}} for key, args in
               [("a", '{"value":1}'), ("a", '{ "value": 2 }' if conflict else '{ "value": 1 }'), ("b", '{"value":1}')]]
        calls = _parse_tool_calls(raw)
        chain = []
        sqlite = conv_data.router.sqlite
        try:
            await execution.execute_tool_calls(mind, chain, ChatResult(content="", tool_calls=calls), calls, 0,
                guardrail=GuardrailController(), available_tool_names={name}, journal=ReplyToolJournal(sqlite, "scope"))
        finally:
            EntityRegistry.unregister(name)
        assert counts == ([1] if conflict else [1, 1])
        assert [call["id"] for call in chain[0]["tool_calls"]] == ["a", "b"]
        assert [message["tool_call_id"] for message in chain[1:]] == ["a", "b"]
        assert ("CONFLICTING_TOOL_CALL_ID" in chain[1]["content"]) is conflict
        assert [row["status"] for row in await sqlite.load_reply_tool_journal("scope")] == [
            "blocked" if conflict else "ok", "ok"]

    @pytest.mark.parametrize("outcome", ["accepted", "interrupted", "denied", "pending_approval", "storage_error"])
    async def test_dispatch_and_receipt_share_a_durable_row(self, conv_data, monkeypatch, outcome):
        from agent.llm import ChatResult, ToolCall
        from agent.mind.execution import tool_execution as execution
        from agent.mind.execution.reply_journal import ReplyToolJournal

        sqlite = conv_data.router.sqlite
        journal = ReplyToolJournal(sqlite, "user_qq:1")
        arrived, release, abort = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def persisted():
            async with aiosqlite.connect(sqlite.db_path) as reader:
                async with reader.execute("SELECT id, status FROM reply_tool_journal WHERE scope_key=?", ("user_qq:1",)) as cursor:
                    return list(await cursor.fetchall())

        async def device(_tc):
            arrived.set()
            await release.wait()
            return '{"success":true,"status":"accepted"}'

        denied = '{"error":"permission denied"}' if outcome == "denied" else None
        async def permission(*args):
            if outcome == "pending_approval":
                arrived.set()
                await release.wait()
            return denied
        monkeypatch.setattr(execution, "check_tool_permission", permission)
        execute = AsyncMock(side_effect=device)
        monkeypatch.setattr(execution.EntityRegistry, "execute_tool_call", execute)
        if outcome == "storage_error":
            monkeypatch.setattr(journal, "mark_dispatched", AsyncMock(side_effect=OSError("full")))
        mind = SimpleNamespace(model_invoker=SimpleNamespace(get_context_length=lambda: 0),
                               set_phase=lambda phase: None, memory_store=None)
        chain = []
        task = asyncio.create_task(execution.execute_tool_calls(
            mind, chain, ChatResult(content=""), [ToolCall("c0", "update_device", "{}")], 1,
            available_tool_names={"update_device"}, journal=journal, abort_event=abort,
        ))
        dispatch_id = None
        if outcome == "pending_approval":
            await asyncio.wait_for(arrived.wait(), 3)
            assert await sqlite.load_reply_tool_journal("user_qq:1") == []
            abort.set()
        elif outcome in ("accepted", "interrupted"):
            try:
                await asyncio.wait_for(arrived.wait(), 3)
                [(dispatch_id, status)] = await persisted()
                assert status == "dispatched"
                assert "先核对实际状态" in await ReplyToolJournal(sqlite, "user_qq:1").render()
            finally:
                if outcome == "interrupted":
                    abort.set()
                else:
                    release.set()
        await asyncio.wait_for(task, 3)
        [(row_id, status)] = await persisted()
        if dispatch_id is not None:
            assert row_id == dispatch_id
        assert status == {"interrupted": "unknown", "accepted": "accepted"}.get(outcome, "not_started")
        if outcome == "accepted":
            assert "已受理，最终状态待核对" in await journal.render()
        if outcome in ("denied", "pending_approval", "storage_error"):
            execute.assert_not_awaited()
        if outcome == "storage_error":
            assert "工具未执行" in chain[-1]["content"]

    async def test_journal_roundtrip_and_render(self, conv_data) -> None:
        from agent.mind.execution.reply_journal import ReplyToolJournal

        sqlite = conv_data.router.sqlite
        journal = ReplyToolJournal(sqlite, "user_qq:123")
        await journal.record("read_file", '{"path": "a.txt"}', "文件内容", status="ok")
        await journal.record("send_message", '{"text": "hi"}', '{"error": "x"}', status="error")
        rows = await sqlite.load_reply_tool_journal("user_qq:123")
        assert [r["tool_name"] for r in rows] == ["read_file", "send_message"]
        assert rows[0]["status"] == "ok" and rows[1]["status"] == "error"

        text = await journal.render()
        assert "read_file" in text
        assert "send_message" in text and "error" in text

        await journal.clear()
        assert await sqlite.load_reply_tool_journal("user_qq:123") == []
        assert await journal.render() == ""

    async def test_recover_injects_journal_ops(self, conv_data) -> None:
        """崩溃残留的账本行随中断元消息注入，模型看到"上次执行到哪"。"""
        from agent.mind.execution.reply_journal import ReplyToolJournal

        sqlite = conv_data.router.sqlite
        await sqlite.append_reply_tool_row(
            "user_qq:123", "send_message", '{"text": "hi"}', '{"ok": true}', "ok",
        )
        await sqlite.append_reply_tool_row(
            "user_qq:123", "run_command", '{"cmd": "ls"}', '{"error": "timeout"}', "error",
        )
        await ReplyToolJournal(sqlite, "user_qq:123").mark_dispatched("send_message", '{"content":"私密正文"}')
        await sqlite.record_reply_checkpoint("user_qq:123", adapter_key="qq")
        recovered = await recover_interrupted_replies(conv_data.router)
        assert recovered == 1
        msgs = await sqlite.fetch_conversation(scope_type="user", scope_id="qq:123", limit=10)
        ops_msgs = [m for m in msgs if "中断前本轮已执行的操作" in m["content"]]
        assert len(ops_msgs) == 1
        assert "send_message" in ops_msgs[0]["content"]
        assert "run_command" in ops_msgs[0]["content"] and "error" in ops_msgs[0]["content"]
        assert "已登记派发，结果未确认" in ops_msgs[0]["content"] and "私密正文" not in ops_msgs[0]["content"]
        # 注入后账本随检查点一并清除
        assert await sqlite.load_reply_tool_journal("user_qq:123") == []
        assert await sqlite.load_reply_checkpoints() == []

    async def test_render_caps_at_max_rows(self, conv_data) -> None:
        from agent.mind.execution.reply_journal import ReplyToolJournal

        sqlite = conv_data.router.sqlite
        journal = ReplyToolJournal(sqlite, "user_qq:1")
        for i in range(15):
            await journal.record("read_file", f'{{"i": {i}}}', "ok", status="ok")
        text = await journal.render()
        assert "另有 3 个操作未列出" in text
        assert text.count("read_file") == 12

        await journal.mark_dispatched("update_device", "{}")
        await journal.record("legacy_device", "{}", '{"success":true,"status":"accepted"}', status="ok")
        for _ in range(12):
            await journal.record("read_file", "{}", "ok")
        text = await journal.render()
        assert "update_device({}) → 已登记派发" in text
        assert "legacy_device({}) → accepted" in text

    async def test_replay_prioritizes_pending_handles_and_incomplete_results(self, conv_data) -> None:
        from agent.mind.execution.reply_journal import ReplyToolJournal

        store = conv_data.router.sqlite
        journal = ReplyToolJournal(store, "user_qq:1")
        await store.append_reply_tool_row("user_qq:1", "old", "{}", '{"status":"accepted"}', "ok")
        await store.append_reply_tool_row("user_qq:1", "wait_background_tasks", "{}",
                                          '{"ok":true,"reason":"completed","task_success":false}', "ok")
        await journal.record("delegate", "{}", '{"mode":"background","ok":false,"delegation_ids":["a","b"],'
                             '"pending_ids":["b"],"failed":1}')
        await journal.record("evaluate", "{}", '{"ok":true,"mode":"completed","completion_ready":false}')
        for _ in range(12):
            await journal.record("read_file", "{}", "ok")
        text = await journal.render()
        assert "old({}) → accepted" in text and "未满足完成条件" in text
        assert "wait_background_tasks({}) → error" in text
        assert "部分失败" in text and "任务 b" in text and "任务 a" not in text

    async def test_build_journal_none_without_storage(self) -> None:
        from agent.mind.execution.reply_journal import build_reply_journal

        assert build_reply_journal(SimpleNamespace(), "s") is None
        assert build_reply_journal(SimpleNamespace(conversation_data=None), "") is None


async def test_restarting_twice_before_reply_keeps_mention_without_duplicate_history(conv_data, monkeypatch):
    from agent.messages import MessageGroupUser
    from agent.mind.execution.recovery import restore_inbox
    from agent.mind.prefrontal_cortex import PrefrontalCortex

    monkeypatch.setattr("agent.mind.execution.recovery.collect_crash_context", lambda: "")
    db = conv_data.router.sqlite
    mention = MessageGroupUser(uid="1", group_id="2", adapter_key="qq", to_me=True, text_content="请查报告")
    chatter = MessageGroupUser(uid="3", group_id="2", adapter_key="qq", text_content="收到", trigger_mind=False)
    for message in (mention, chatter):
        await conv_data.add_conversation_record_by_everything(message)
    await db.record_reply_checkpoint(mention.entity_scope, adapter_key="qq", phase="reply")
    for _ in range(2):
        mind = SimpleNamespace(conversation_data=conv_data, pfc=PrefrontalCortex(SimpleNamespace(), conv_data))
        await restore_inbox(mind)
        assert mind.pfc.get_unread_count(mention.entity_scope) == 1
        assert mind.pfc.get_pending_signal(mention.entity_scope).to_me
        assert mind.pfc.get_pending_signal(mention.entity_scope).recovered
        assert await db.count_conversation(scope_type="group", scope_id=mention.scope_id) == 3
    await mind.pfc.acknowledge_delivery(mention.entity_scope, frozenset({mention._conversation_row_id}))
    await restore_inbox(mind)
    assert not mind.pfc.has_pending_tasks()


@pytest.mark.parametrize(("reason", "closing", "settled"), [
    ("completed", False, {1}),
    ("interrupted", False, {1, 2}),
    ("interrupted", True, set()),
    ("failed", False, set()),
    ("budget_exhausted", False, set()),
])
def test_input_settlement_distinguishes_stop_from_restart(reason, closing, settled):
    from agent.mind.execution.reply_finalize import _settled_inputs

    mind = SimpleNamespace(interrupts=SimpleNamespace(closing=closing))
    target = SimpleNamespace(_reply_input_ids=frozenset({2}))
    assert _settled_inputs(mind, target, {"observed_inputs": {1}, "reason": reason}) == settled
