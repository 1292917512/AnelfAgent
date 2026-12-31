"""工作回溯覆盖当前卷、原会话和父消息的完整生命周期。"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from agent.memory import conversation_tools
from agent.messages.execution_summary import compact_summary_for_history, parse_execution_summary
from agent.mind.execution.operation_preview import build_execution_report
from agent.mind.execution.recovery import recover_interrupted_replies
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
                                        role="system", content=compact_summary_for_history(summary),
                                        work=WorkReceipt(scope, summary))


def test_history_compact() -> None:
    assert compact_summary_for_history(_full_summary(5)) == _full_summary(5)
    full = _full_summary(25)
    compact = compact_summary_for_history(full).splitlines()
    assert len(compact) == 6 and "get_execution_log" in compact[0] and "此前 20 条已省略" in compact[0]
    assert compact[1:] == full.splitlines()[-5:]


def _operations(*receipts: tuple[str, str]) -> list[dict]:
    return [
        {"role": "assistant", "tool_calls": [
            {"id": str(i), "function": {"name": name, "arguments": json.dumps({"query": "a → b\nc"})}}
            for i, (name, _) in enumerate(receipts)
        ]},
        *({"role": "tool", "tool_call_id": str(i), "content": text} for i, (_, text) in enumerate(receipts)),
    ]


def test_feedback_batch_and_write_acknowledgement_survive_pairing() -> None:
    pending = '{"status":"needs_decision","written":false}'
    chain = _operations(("inspect", "ok"), ("inspect", '{"error":"missing"}'))
    chain += _operations(("inspect", "ok"), ("create_skill", pending))
    report = build_execution_report(chain, [])
    assert [item["batch"] for item in report.facts] == [1, 1, 2, 2]
    assert report.facts[-1]["written"] is False


def test_history_counts_operations_instead_of_output_lines() -> None:
    chain = _operations(*[(f"op{i}", "first\nsecond → result\n" * 6) for i in range(9)])
    chain += [dict(chain[-1], content="duplicate"), {"role": "tool", "tool_call_id": "lost", "content": "orphan"}]
    full = build_execution_report(chain, []).summary
    assert "duplicate" not in full and "orphan" not in full
    compact = compact_summary_for_history(full)
    parsed = parse_execution_summary(compact)
    assert parsed and parsed["count"] == 9 and "此前 4 条" in compact
    assert [item["call"].partition("(")[0] for item in parsed["entries"]] == [f"op{i}" for i in range(4, 9)]
    assert all("second → result" in item["result"] for item in parsed["entries"])


def test_large_summary_reports_actual_omissions_after_both_limits() -> None:
    chain = _operations(*[("read", "记录" * 250) for _ in range(120)])
    compact = compact_summary_for_history(build_execution_report(chain, []).summary)
    assert "此前 115 条已省略" in compact
    assert len(compact.splitlines()) == 6 and "#116 " in compact and "#120 " in compact


@pytest.mark.parametrize("name", ["get_execution_log", "get_conversation_diagnostics", "navigate_memory"])
def test_lookup_preview_distinguishes_failure_from_success(name: str) -> None:
    chain = _operations((name, '{"error":"对象不存在"}'), (name, '{"ok":true,"body":"old log"}'))
    summary = build_execution_report(chain, []).summary
    assert "对象不存在" in summary
    assert summary.count("已查阅") == 1 and "old log" not in summary


async def test_log_without_scope_is_a_state_error() -> None:
    token = bind_scope("")
    try:
        result = await get_execution_log()
    finally:
        reset_scope(token)
    assert json.loads(result)["cause"] == "state"
    report = build_execution_report(_operations(("get_execution_log", result)), [])
    assert report.facts[0]["success"] is False and "已查阅" not in report.summary


def test_deferred_receipts_preserve_pending_work_without_counting_failure_or_experience() -> None:
    from agent.operation_results import review_operations
    from agent.skills.background_review import needs_review

    revised = '{"code":"INPUT_REVISED","error":"原话变更"}'
    waiting = '{"code":"WAIT_DEFERRED","outcome":"deferred","task_id":"job","done":false}'
    chain = _operations(("write_file", revised), ("get_skill", revised), ("wait_background_tasks", waiting))
    report = build_execution_report(chain, [])
    assert all(item["status"] == "deferred" and item["success"] is None for item in report.facts)
    assert "暂缓未执行" in report.summary and "执行失败" not in report.summary
    assert "暂缓等待任务 job" in report.summary and "共执行 0 次工具，另暂缓 3 次" in report.summary
    compact = compact_summary_for_history(build_execution_report(chain * 3, []).summary)
    assert "此前 4 条已省略" in compact
    parsed = parse_execution_summary(compact)
    assert parsed and parsed["count"] == 0 and parsed["deferred_count"] == 9
    assert not needs_review({"messages": chain, "executed_tools": report.facts})
    assert review_operations(chain).unresolved and not review_operations(chain).receipt_count
    completed = '{"reason":"completed","done":true,"task_id":"job","task_success":true,"completion_ready":true}'
    assert not review_operations([*chain, *_operations(("wait_background_tasks", completed))]).unresolved


def test_query_success_does_not_hide_task_failure_or_running_state() -> None:
    chain = _operations(
        ("check_background_tasks", '{"ok":true,"task_id":"a","done":true,"task_success":false}'),
        ("check_background_tasks", '{"ok":true,"task_id":"b","done":false,"task_success":null}'),
    )
    report = build_execution_report(chain, [])
    assert all(item["success"] is True for item in report.facts)
    assert "任务 a 已结束但执行失败" in report.summary and "任务 b 仍在执行" in report.summary


@pytest.mark.parametrize(("result", "expected", "label"), [
    ({"reason": "timeout", "done": False}, None, "等待超时"),
    ({"reason": "alert", "done": False}, None, "进度提醒"),
    ({"reason": "interrupted", "done": False}, None, "等待中断"),
    ({"reason": "completed", "done": True, "task_success": False}, False, "执行失败"),
    ({"reason": "completed", "done": True, "task_success": True, "completion_ready": False}, None, "未满足完成条件"),
])
def test_wait_recovers_the_task_outcome_instead_of_the_query_status(result: dict, expected: bool | None, label: str):
    payload = {"task_id": "job9", "ok": True, **result}
    report = build_execution_report(_operations(("wait_background_tasks", json.dumps(payload))), [])
    assert report.facts[0]["success"] is expected
    assert label in report.summary


def test_confirmed_ok_receipt_agrees_with_delivery_preview() -> None:
    from agent.channel.delivery import delivery_tags
    from agent.messages import build_entity_scope

    scope = build_entity_scope("group", "qqbot", "delivery-test")
    payload = {"ok": True, "delivery": delivery_tags("channel", "sent", scope)}
    report = build_execution_report(_operations(("send_message", json.dumps(payload))), [])
    assert report.facts == [{"name": "send_message", "batch": 1, "success": True}]
    assert "已发送" in report.summary and "未确认送达" not in report.summary


def test_unconfirmed_send_never_leaks_body_or_claims_delivery() -> None:
    chain = _operations(("send_message", "private body"))
    chain[0]["tool_calls"][0]["function"]["arguments"] = '{"content":"private body"'
    report = build_execution_report(chain, [])
    assert "private body" not in report.summary and "未确认送达" in report.summary
    assert report.facts == [{"name": "send_message", "batch": 1, "success": None, "status": "unknown"}]


@pytest.mark.parametrize(("payload", "status", "label"), [
    ({"success": True, "status": "accepted", "task_id": "job42"}, "accepted", "已受理"),
    ({"ok": True, "mode": "background", "delegation_ids": ["job42"]}, "accepted", "已受理"),
    ({"ok": True, "mode": "completed", "completion_ready": False}, "incomplete", "未满足完成条件"),
    ({"outcome": "unknown"}, "unknown", "结果未确认"),
])
def test_unsettled_operation_never_certifies_success(payload: dict, status: str, label: str) -> None:
    chain = _operations(("worker", json.dumps({"details": "x" * 420, **payload})))
    assert build_execution_report(chain, []).facts == [{"name": "worker", "batch": 1, "status": status, "success": None}]
    summary = build_execution_report(chain, []).summary
    assert label in summary
    if status == "accepted":
        assert "job42" in summary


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
