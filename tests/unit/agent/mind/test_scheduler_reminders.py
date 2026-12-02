"""定时提醒（schedule_reminder）单元测试。"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agent.mind.prefrontal_cortex import PrefrontalCortex
from agent.mind.tools import scheduler
from agent.mind.tools.ports import mind_port
from core.conversation_scope import bind_scope, reset_scope


def _wire_mind(mind: object) -> None:
    """将 fake mind 施绑到端口（端口类型为 Mind，测试替身经此注入）。"""
    mind_port.set(mind)  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def _reminders_file(tmp_path, monkeypatch: pytest.MonkeyPatch):
    path = tmp_path / "reminders.json"
    monkeypatch.setattr(scheduler, "_reminders_path", lambda: path)
    return path


def test_parse_run_at_full_datetime() -> None:
    ts = scheduler._parse_run_at("2026-07-21 08:00")
    assert ts == datetime(2026, 7, 21, 8, 0).timestamp()


def test_parse_run_at_hm_only_rolls_to_tomorrow() -> None:
    past = (datetime.now() - timedelta(hours=1)).strftime("%H:%M")
    ts = scheduler._parse_run_at(past)
    assert ts is not None
    assert ts > time.time()
    assert 80000 < ts - time.time() < 86400  # 约为 23 小时后


def test_parse_run_at_invalid() -> None:
    assert scheduler._parse_run_at("明天早上") is None
    assert scheduler._parse_run_at("") is None


async def test_cancel_scope_reminders_preserves_other_conversations() -> None:
    for scope in ("group_minecraft:local", "user_minecraft:local/Alice", "group_minecraft:other", "user_qq:123"):
        await scheduler.add_reminder("待办", time.time() + 600, scope)
    assert await scheduler.remove_scope_reminders({"group_minecraft:local", "user_minecraft:local/Alice"}) == 2
    assert {r["scope"] for r in scheduler._load_reminders()} == {"group_minecraft:other", "user_qq:123"}


async def test_failed_storage_neither_confirms_nor_dispatches_until_recovery(monkeypatch, _reminders_file):
    scope = "user_qq:123"
    pfc = SimpleNamespace(enqueue_reply=AsyncMock(), get_adapter_key=lambda _: "qq")
    driver = SimpleNamespace(request_cycle=Mock())
    _wire_mind(SimpleNamespace(pfc=pfc, driver=driver))
    try:
        due = await scheduler.add_reminder("已到期", time.time() - 1, scope)
        original = _reminders_file.read_bytes()

        def fail(*args):
            raise PermissionError("storage read only")

        with monkeypatch.context() as patch:
            patch.setattr(scheduler.reminder_store, "atomic_write_text", fail)
            assert "error" in json.loads(await scheduler.schedule_reminder("新提醒", delay_seconds=60, scope=scope))
            assert "error" in json.loads(await scheduler.cancel_reminder(due["id"]))
            with pytest.raises(PermissionError):
                await scheduler.check_due_reminders()
            pfc.enqueue_reply.assert_not_awaited()
            assert _reminders_file.read_bytes() == original
        assert await scheduler.check_due_reminders() == 1
        assert await scheduler.check_due_reminders() == 0
        pfc.enqueue_reply.assert_awaited_once()
        driver.request_cycle.assert_called_once()
    finally:
        mind_port.unbind()


async def test_cancelled_tick_finishes_claimed_handoff_and_preserves_other_due_items():
    entered, release = asyncio.Event(), asyncio.Event()

    async def enqueue(*args):
        entered.set()
        await release.wait()

    _wire_mind(SimpleNamespace(pfc=SimpleNamespace(enqueue_reply=enqueue), driver=SimpleNamespace(request_cycle=Mock())))
    try:
        for note in ("first", "second"):
            await scheduler.add_reminder(note, time.time() - 1, "user_qq:123")
        tick = asyncio.create_task(scheduler.check_due_reminders())
        async with asyncio.timeout(3):
            await entered.wait()
            tick.cancel()
            await asyncio.sleep(0)
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await tick
        assert [r["note"] for r in scheduler._load_reminders()] == ["second"]
        assert await scheduler.check_due_reminders() == 1
    finally:
        release.set()
        mind_port.unbind()


@pytest.mark.asyncio
async def test_schedule_reminder_persists_and_lists() -> None:
    class FakeMind:
        pfc = PrefrontalCortex(SimpleNamespace())
        _active_scopes = {"user_qq:123"}
        _reply_adapter_key = "qq"

    _wire_mind(FakeMind())
    token = bind_scope("user_qq:123")
    try:
        result = json.loads(await scheduler.schedule_reminder(
            note="搜索比分并告诉主人", run_at="2099-01-01 08:00",
        ))
        assert result["ok"] is True
        assert result["scope"] == "user_qq:123"

        listed = json.loads(await scheduler.list_reminders())
        assert listed["total"] == 1
        assert listed["reminders"][0]["note"] == "搜索比分并告诉主人"

        rid = result["reminder_id"]
        cancelled = json.loads(await scheduler.cancel_reminder(rid))
        assert cancelled["ok"] is True
        assert json.loads(await scheduler.list_reminders())["total"] == 0
    finally:
        reset_scope(token)
        mind_port.unbind()


@pytest.mark.asyncio
async def test_schedule_reminder_rejects_past_time() -> None:
    class FakeMind:
        pfc = PrefrontalCortex(SimpleNamespace())
        _active_scopes = {"user_qq:123"}
        _reply_adapter_key = ""

    _wire_mind(FakeMind())
    try:
        result = json.loads(await scheduler.schedule_reminder(
            note="过去的时间", run_at="2020-01-01 08:00",
        ))
        assert "error" in result

        result = json.loads(await scheduler.schedule_reminder(note="无时间"))
        assert "error" in result
    finally:
        mind_port.unbind()


@pytest.mark.asyncio
async def test_schedule_reminder_explicit_scope_without_conversation() -> None:
    """任务/反思上下文（无活跃会话）经显式 scope 设定提醒。

    回归 2026-09-15 晨报事故：旧实现回退遍历 _active_scopes（仅回复周期
    进行中非空），深夜无会话时非确定性地报「无法确定回复目标」。
    """
    class FakeMind:
        pfc = PrefrontalCortex(SimpleNamespace())
        _active_scopes: set = set()

    _wire_mind(FakeMind())
    try:
        result = json.loads(await scheduler.schedule_reminder(
            note="晨报", run_at="2099-01-01 08:00", scope="user_qq:1292917512",
        ))
        assert result["ok"] is True
        assert result["scope"] == "user_qq:1292917512"
        # 无 PFC 登记时投递频道从 scope 的 adapter 段派生
        assert result["channel"] == "qq"

        listed = json.loads(await scheduler.list_reminders())
        assert listed["reminders"][0]["scope"] == "user_qq:1292917512"
    finally:
        mind_port.unbind()


@pytest.mark.asyncio
async def test_schedule_reminder_invalid_scope_rejected() -> None:
    """显式 scope 非法（非会话域）报 PARAM 错误，不静默回退上下文推断。"""
    class FakePFC:
        pass

    class FakeMind:
        pfc = FakePFC()
        _active_scopes = {"user_123"}

    _wire_mind(FakeMind())
    try:
        for bad in ("reflect:task001", "_global", "随便写的"):
            result = json.loads(await scheduler.schedule_reminder(
                note="x", run_at="2099-01-01 08:00", scope=bad,
            ))
            assert result["cause"] == "param", bad
    finally:
        mind_port.unbind()


@pytest.mark.asyncio
async def test_schedule_reminder_no_target_reports_clearly() -> None:
    """无显式 scope 且上下文推不出目标：明确报错并提示显式传参。"""
    class FakePFC:
        pass

    class FakeMind:
        pfc = FakePFC()
        _active_scopes: set = set()

    _wire_mind(FakeMind())
    try:
        result = json.loads(await scheduler.schedule_reminder(
            note="x", run_at="2099-01-01 08:00",
        ))
        assert result["cause"] == "state"
        assert "scope" in result["hint"]
    finally:
        mind_port.unbind()


@pytest.mark.parametrize("scope", ["_global", "reflect:private"])
async def test_internal_reminder_never_borrows_another_active_conversation(scope) -> None:
    from types import SimpleNamespace

    _wire_mind(SimpleNamespace(pfc=SimpleNamespace(), _active_scopes={"user_qq:123", "user_webui:1#a"}))
    token = bind_scope(scope)
    try:
        for raw in (await scheduler.schedule_reply(),
                    await scheduler.schedule_reminder(note="内部计划", run_at="2099-01-01 08:00")):
            result = json.loads(raw)
            assert result["cause"] == "state"
            assert "scope" in result["hint"]
        assert scheduler._load_reminders() == []
    finally:
        reset_scope(token)
        mind_port.unbind()
