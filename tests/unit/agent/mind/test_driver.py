"""主思维 Driver 的单航班、唤醒合并、任务认领与关停测试。"""

from __future__ import annotations

import asyncio
from itertools import permutations
from types import MethodType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from agent.config import MindConfig
from agent.messages import build_entity_scope
from agent.mind.autonomous import MindTask, TaskType
from agent.mind.driver import MindDriver
from agent.mind.interrupt import InterruptRegistry
from agent.mind.mind import Mind
from agent.mind.prefrontal_cortex import PrefrontalCortex


def _fake_mind() -> Any:
    claimed: set[str] = set()
    mind = SimpleNamespace(
        config=MindConfig(),
        interrupts=InterruptRegistry(),
        _reply_idle_event=asyncio.Event(),
        _reset_phase_if_idle=Mock(),
        _autonomous_cycle=AsyncMock(),
        _auto_cycle_retry=0,
        pfc=PrefrontalCortex(SimpleNamespace()),
    )
    mind._reply_idle_event.set()
    mind._schedule_next_cycle = Mock(wraps=MethodType(Mind._schedule_next_cycle, mind))

    def claim_task(name: str) -> tuple[bool, str]:
        if name in claimed:
            return False, "任务已在执行或排队中"
        claimed.add(name)
        return True, ""

    def release_task_claim(name: str) -> None:
        claimed.discard(name)

    engine = SimpleNamespace(
        tick=AsyncMock(return_value=[]),
        claim_task=claim_task,
        release_task_claim=release_task_claim,
        run_claimed_task=AsyncMock(return_value=None),
        claimed=claimed,
    )
    mind.heartbeat_engine = engine
    mind.driver = MindDriver(mind)
    return mind


@pytest.fixture(autouse=True)
def decision_clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """只替换 Driver 的决策时钟，不影响 asyncio 的真实超时。"""
    now = [0.0]
    monkeypatch.setattr("agent.mind.driver.monotonic", lambda: now[0])
    return now


async def test_cycle_requests_are_serial_and_latched(decision_clock: list[float]) -> None:
    mind = _fake_mind()
    decision_clock[0] = 3600.0
    entered = asyncio.Event()
    release = asyncio.Event()
    calls: list[bool] = []
    active = 0
    max_active = 0

    async def _cycle(*, is_heartbeat: bool) -> None:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        calls.append(is_heartbeat)
        if len(calls) == 1:
            entered.set()
            await release.wait()
        active -= 1

    mind._autonomous_cycle = _cycle
    try:
        mind.driver.request_cycle()
        await entered.wait()
        mind.driver.request_cycle(is_heartbeat=True)
        mind.driver.request_cycle()
        release.set()
        await mind.driver.when_idle()
        assert calls == [False, False, True]
        assert max_active == 1
    finally:
        await mind.driver.close()


async def test_conversation_attention_is_owned_by_the_main_execution() -> None:
    mind = _fake_mind()
    mind._active_scopes = set()
    target = build_entity_scope("user", "qq", "1")
    completed: list[bool] = []

    async def isolated() -> None:
        with mind.driver.conversation_attention("reflect:isolated") as enabled:
            assert not enabled
            assert not mind.driver.request_session_attention(target, origin="reflect:isolated")

    async def cycle(*, is_heartbeat: bool) -> None:
        with mind.driver.conversation_attention("reflect:main") as enabled:
            assert enabled
            await asyncio.create_task(isolated())
            assert mind.driver.request_session_attention(target, origin="reflect:main")
            assert mind.driver.request_session_attention(target, origin="reflect:main")
            assert mind.driver.attention.snapshot()[0]["selected"] == [target]
        assert not mind.driver.request_session_attention(target, origin="reflect:main")
        assert not mind.driver.attention.snapshot()
        mind._active_scopes.add(target)
        with mind.driver.conversation_attention("reflect:inside-reply") as enabled:
            assert not enabled
        completed.append(True)

    mind._autonomous_cycle = cycle
    try:
        await isolated()
        mind.driver.request_cycle()
        await asyncio.wait_for(mind.driver.when_idle(), 2)
        assert completed == [True]
        assert not mind.driver.attention.snapshot()
    finally:
        await mind.driver.close()


async def test_attention_depth_keeps_overflow_queued_and_resumes_siblings_in_order() -> None:
    from agent.mind.attention import ConversationAttention

    attention = ConversationAttention()
    scopes = [build_entity_scope("user", "qq", str(i)) for i in range(7)]
    pending = set(scopes[1:])
    steps = []

    async def execute(scope: str) -> bool:
        pending.remove(scope)
        index = scopes.index(scope)
        with attention.enter(scope, allow_root=False) as enabled:
            assert enabled
            steps.append(index)
            if index < 4:
                target = scopes[index + 1]
                assert attention.request(target, scope)
                assert await attention.service(pending.__contains__, execute) == [(target, True)]
                steps.append(-index)
            elif index == 4:
                assert not attention.request(scopes[5], scope)
                assert len(attention.snapshot()) == 5
        return True

    with attention.enter(scopes[0], allow_root=True):
        assert attention.request(scopes[1], scopes[0])
        assert attention.request(scopes[6], scopes[0])
        result = await asyncio.wait_for(attention.service(pending.__contains__, execute), 2)
        assert result == [(scopes[1], True), (scopes[6], True)]
    assert steps == [1, 2, 3, 4, -3, -2, -1, 6]
    assert pending == {scopes[5]} and not attention.snapshot()


@pytest.mark.parametrize("outcome", ["failure", "child_stopped", "cancel", "cancel_nested"])
async def test_session_attention_restores_work_after_failed_or_cancelled_reply(
    monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    from core.async_helper import wait_or_abort

    mind = _fake_mind()
    mind._active_scopes = set()
    mind._reflecting = True
    target = build_entity_scope("user", "qq", "1")
    waiting = build_entity_scope("user", "webui", "2")
    mind.pfc.pending_user.append(target)
    mind.pfc.pending_user.append(waiting)
    entered, abort = asyncio.Event(), asyncio.Event()
    closed: list[str] = []
    results: list[Any] = []

    async def reply(*args: Any) -> bool:
        scope = args[1].target
        assert mind.driver.current_work == "cycle" and not mind._reflecting
        try:
            if outcome == "cancel_nested" and scope == target:
                with mind.driver.conversation_attention(scope) as enabled:
                    assert enabled and mind.driver.request_session_attention(waiting, origin=scope)
                    await mind.driver.service_session_attention(scope)
                    pytest.fail("取消后不应重新启动已暂停的回复")
            entered.set()
            if outcome == "failure":
                raise RuntimeError("reply failed")
            if outcome == "child_stopped":
                raise asyncio.CancelledError
            await asyncio.Event().wait()
        finally:
            closed.append(scope)
        return True

    async def cycle(*, is_heartbeat: bool) -> None:
        with mind.driver.conversation_attention("reflect:main") as enabled:
            assert enabled
            mind.driver.request_session_attention(target, origin="reflect:main")
            results.append(await wait_or_abort(mind.driver.service_session_attention("reflect:main"), abort))
            assert mind._reflecting

    monkeypatch.setattr("agent.mind.decisions.execute_reply", reply)
    mind._autonomous_cycle = cycle
    try:
        mind.driver.request_cycle()
        await asyncio.wait_for(entered.wait(), 2)
        if outcome.startswith("cancel"):
            abort.set()
        await asyncio.wait_for(mind.driver.when_idle(), 2)
        assert closed == ([waiting, target] if outcome == "cancel_nested" else [target])
        expected = (None, True) if outcome.startswith("cancel") else ([(target, False)], False)
        assert results == [expected]
        assert waiting in mind.pfc.pending_user.queue
        assert not mind.driver.attention.snapshot()
    finally:
        await mind.driver.close()


async def test_heartbeat_yields_at_completed_tick_before_starting_another_model_cycle(
    decision_clock: list[float],
) -> None:
    mind = _fake_mind()
    decision_clock[0] = 3600.0
    entered, release = asyncio.Event(), asyncio.Event()

    async def tick(**kwargs):
        entered.set()
        await release.wait()
        return ["completed maintenance"]

    mind.heartbeat_engine.tick.side_effect = tick
    try:
        mind.driver.request_cycle(is_heartbeat=True)
        await asyncio.wait_for(entered.wait(), timeout=1)
        mind.driver.request_cycle()
        release.set()
        await asyncio.wait_for(mind.driver.when_idle(), timeout=1)
        mind._autonomous_cycle.assert_awaited_once_with(is_heartbeat=False)
        mind.heartbeat_engine.tick.assert_awaited_once()
        mind.driver.request_cycle(is_heartbeat=True)
        await asyncio.wait_for(mind.driver.when_idle(), timeout=1)
        mind._autonomous_cycle.assert_awaited_with(is_heartbeat=True)
        assert mind._autonomous_cycle.await_count == 2
    finally:
        release.set()
        await mind.driver.close()


async def test_hourly_decisions_preserve_every_maintenance_tick(decision_clock: list[float]) -> None:
    mind = _fake_mind()
    try:
        for now, decisions in ((300, 0), (1800, 0), (3599, 0), (3600, 1), (3900, 1), (7200, 2)):
            decision_clock[0] = now
            mind.driver.request_cycle(is_heartbeat=True)
            await asyncio.wait_for(mind.driver.when_idle(), 1)
            assert mind._autonomous_cycle.await_count == decisions
        assert mind.heartbeat_engine.tick.await_count == 6
        assert all(call.kwargs == {"is_heartbeat": True} for call in mind._autonomous_cycle.await_args_list)
    finally:
        await mind.driver.close()


async def test_decision_interval_hot_reload_and_events_do_not_reset_cadence(decision_clock: list[float]) -> None:
    mind = _fake_mind()
    try:
        for now in (600, 1200):
            decision_clock[0] = now
            mind.driver.request_cycle()
            await asyncio.wait_for(mind.driver.when_idle(), 1)
        assert mind._autonomous_cycle.await_count == 2
        assert all(call.kwargs == {"is_heartbeat": False} for call in mind._autonomous_cycle.await_args_list)

        mind.config.autonomous_decision_interval = 1800.0
        for now, expected in ((1799, 2), (1800, 3)):
            decision_clock[0] = now
            mind.driver.request_cycle(is_heartbeat=True)
            await asyncio.wait_for(mind.driver.when_idle(), 1)
            assert mind._autonomous_cycle.await_count == expected

        mind.config.autonomous_decision_interval = 7200.0
        for now, expected in ((3600, 3), (8999, 3), (9000, 4), (100000, 5), (100001, 5)):
            decision_clock[0] = now
            mind.driver.request_cycle(is_heartbeat=True)
            await asyncio.wait_for(mind.driver.when_idle(), 1)
            assert mind._autonomous_cycle.await_count == expected
        assert mind.heartbeat_engine.tick.await_count == 7
    finally:
        await mind.driver.close()


async def test_empty_failed_decision_waits_for_next_interval(decision_clock: list[float]) -> None:
    mind = _fake_mind()
    mind._autonomous_cycle.side_effect = RuntimeError("decision model unavailable")
    try:
        for now, expected in ((3600, 1), (3900, 1), (7200, 2)):
            decision_clock[0] = now
            mind.driver.request_cycle(is_heartbeat=True)
            await asyncio.wait_for(mind.driver.when_idle(), 1)
            assert mind._autonomous_cycle.await_count == expected
        assert mind.heartbeat_engine.tick.await_count == 3
        mind._schedule_next_cycle.assert_not_called()
    finally:
        await mind.driver.close()


async def test_named_task_is_deduplicated_while_queued() -> None:
    mind = _fake_mind()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def _run(name: str, *, trigger: str) -> str:
        entered.set()
        try:
            await release.wait()
            return "done"
        finally:
            mind.heartbeat_engine.release_task_claim(name)

    mind.heartbeat_engine.run_claimed_task = _run
    try:
        accepted, _, future = mind.driver.submit_task("a")
        assert accepted and future is not None
        duplicate, _, _ = mind.driver.submit_task("a")
        assert duplicate is False
        await entered.wait()
        release.set()
        assert await future == "done"
        assert mind.heartbeat_engine.claimed == set()
    finally:
        await mind.driver.close()


async def test_immediate_cycle_cancels_delayed_retry() -> None:
    mind = _fake_mind()
    try:
        mind.driver.request_cycle(delay=0.03)
        mind.driver.request_cycle()
        await mind.driver.when_idle()
        await asyncio.sleep(0.04)
        assert mind._autonomous_cycle.await_count == 1
    finally:
        await mind.driver.close()


@pytest.mark.parametrize("fails", [False, True])
async def test_tick_waiters_share_one_inflight_tick(fails: bool) -> None:
    mind = _fake_mind()
    entered = asyncio.Event()
    release = asyncio.Event()
    error = RuntimeError("tick failed")

    async def _tick(**kwargs) -> list[str]:
        entered.set()
        await release.wait()
        if fails:
            raise error
        return ["a"]

    mind.heartbeat_engine.tick = AsyncMock(side_effect=_tick)
    try:
        first = mind.driver.submit_tick()
        second = mind.driver.submit_tick()
        cancelled = mind.driver.submit_tick()
        cancelled.cancel()
        await asyncio.wait_for(entered.wait(), 1)
        late = mind.driver.submit_tick()
        release.set()
        results = await asyncio.wait_for(
            asyncio.gather(first, second, late, return_exceptions=True), 1,
        )
        assert results == [error if fails else ["a"]] * 3
        assert cancelled.cancelled()
        assert mind.heartbeat_engine.tick.await_count == 1
        # 完成后的请求开启下一次 tick，不复用上一次的终态。
        mind.heartbeat_engine.tick.side_effect = None
        mind.heartbeat_engine.tick.return_value = ["b"]
        assert await asyncio.wait_for(mind.driver.submit_tick(), 1) == ["b"]
        assert mind.heartbeat_engine.tick.await_count == 2
    finally:
        await mind.driver.close()


async def test_close_cancels_inflight_tick_waiters() -> None:
    mind = _fake_mind()
    entered = asyncio.Event()

    async def _tick(**kwargs) -> list[str]:
        entered.set()
        await asyncio.Event().wait()
        return []

    mind.heartbeat_engine.tick = AsyncMock(side_effect=_tick)
    try:
        first = mind.driver.submit_tick()
        await asyncio.wait_for(entered.wait(), 1)
        late = mind.driver.submit_tick()
        await mind.driver.close()
        assert first.cancelled() and late.cancelled()
        assert mind.driver.submit_tick().cancelled()
        assert mind.heartbeat_engine.tick.await_count == 1
    finally:
        await mind.driver.close()


@pytest.mark.parametrize("heartbeat", [False, True])
@pytest.mark.parametrize("pending", ["message", "general"])
async def test_failed_cycle_recovers_pending_work(
    monkeypatch: pytest.MonkeyPatch, heartbeat: bool, pending: str, decision_clock: list[float],
) -> None:
    mind = _fake_mind()
    decision_clock[0] = 3600.0
    monkeypatch.setattr("core.config.get_config_float", lambda key, default: 0.1)
    scope = build_entity_scope("user", "test", "u1")
    if pending == "message":
        mind.pfc.pending_user.append(scope)
    else:
        mind.pfc.add_general_task(MindTask(task_type=TaskType.SELF_TASK, preview="backup"))
    recovered = asyncio.Event()

    async def _cycle(*, is_heartbeat: bool) -> None:
        if mind._autonomous_cycle.await_count == 1:
            raise RuntimeError("temporary failure before consuming work")
        if pending == "message":
            assert mind.pfc.pending_user.popleft() == scope
        else:
            assert mind.pfc.clear_general_tasks() == 1
        recovered.set()

    mind._autonomous_cycle = AsyncMock(side_effect=_cycle)
    try:
        mind.driver.request_cycle(is_heartbeat=heartbeat)
        await asyncio.wait_for(mind.driver.when_idle(), 1)
        assert mind._autonomous_cycle.await_count == 1
        assert mind._schedule_next_cycle.call_args.kwargs == {"backoff": True}
        await asyncio.wait_for(recovered.wait(), 1)
        await asyncio.wait_for(mind.driver.when_idle(), 1)
        assert mind._autonomous_cycle.await_count == 2
        mind._autonomous_cycle.assert_awaited_with(is_heartbeat=False)
        assert not mind.pfc.has_pending_tasks() and not mind.pfc.pending_analysis
    finally:
        await mind.driver.close()


async def test_first_contact_is_maintained_once_without_retrying_user_thought(monkeypatch):
    from agent.messages import EntityData, MessageGroupUser

    mind = _fake_mind()
    entity = EntityData(uid="u1", group_id="room", adapter_key="test")
    mind.pfc.everything_data.get_anything = AsyncMock(return_value=entity)
    monkeypatch.setattr(mind.pfc, "_persist_add", Mock())
    monkeypatch.setattr(mind.pfc, "_persist_remove", Mock())
    msg = MessageGroupUser(uid="u1", group_id="room", adapter_key="test", text_content="你好")

    async def maintain(**kwargs):
        assert await mind.pfc.pop_analysis_task() is entity
        entity.acknowledge_analysis(entity.conversation_count)
        return []

    try:
        await mind.pfc._handle_user_message(msg)
        assert len(mind.pfc.pending_analysis) == 1 and not mind.pfc.peek_general_tasks()
        mind._autonomous_cycle.side_effect = RuntimeError("temporary error")
        mind.driver.request_cycle()
        await asyncio.wait_for(mind.driver.when_idle(), 1)
        mind._schedule_next_cycle.assert_not_called()
        mind.heartbeat_engine.tick.side_effect = maintain
        await asyncio.wait_for(mind.driver.submit_tick(), 1)
        await mind.pfc._handle_user_message(msg)
        assert not mind.pfc.pending_analysis and not mind.pfc.peek_general_tasks()
        assert entity.get_update_conv_num() == 1
    finally:
        await mind.driver.close()


@pytest.mark.parametrize("cancelled", [False, True])
async def test_empty_failed_cycle_and_cancellation_do_not_retry(cancelled: bool) -> None:
    mind = _fake_mind()
    if cancelled:
        mind.pfc.add_general_task(MindTask(task_type=TaskType.SELF_TASK, preview="backup"))
    mind._autonomous_cycle.side_effect = asyncio.CancelledError() if cancelled else RuntimeError("failed")
    try:
        mind.driver.request_cycle()
        await asyncio.wait_for(mind.driver.when_idle(), 1)
        mind._schedule_next_cycle.assert_not_called()
    finally:
        await mind.driver.close()


def test_failure_backoff_is_bounded_even_with_waiting_messages(monkeypatch: pytest.MonkeyPatch) -> None:
    mind = _fake_mind()
    mind.driver = SimpleNamespace(request_cycle=Mock())
    mind.pfc.pending_user.append(build_entity_scope("user", "test", "u1"))
    monkeypatch.setattr("core.config.get_config_float", lambda key, default: 0.0)
    for _ in range(9):
        mind._schedule_next_cycle("failure", backoff=True)
    assert [call.kwargs["delay"] for call in mind.driver.request_cycle.call_args_list] == pytest.approx(
        [0.1, 0.2, 0.4, 0.8, 1.6],
    )
    mind._auto_cycle_retry = 10000
    mind._schedule_next_cycle("failure", backoff=True)
    assert mind.driver.request_cycle.call_count == 5
    assert mind.pfc.has_pending_tasks()
    mind._schedule_next_cycle("normal continuation")
    mind.driver.request_cycle.assert_called_with(delay=0.0)


async def test_close_releases_running_and_queued_task_claims() -> None:
    mind = _fake_mind()
    entered = asyncio.Event()
    never = asyncio.Event()

    async def _run(name: str, *, trigger: str) -> None:
        entered.set()
        try:
            await never.wait()
        finally:
            mind.heartbeat_engine.release_task_claim(name)

    mind.heartbeat_engine.run_claimed_task = _run
    accepted, _, running = mind.driver.submit_task("a")
    assert accepted and running is not None
    await entered.wait()
    accepted, _, queued = mind.driver.submit_task("b")
    assert accepted and queued is not None
    await mind.driver.close()

    assert running.cancelled()
    assert queued.cancelled()
    assert mind.heartbeat_engine.claimed == set()


@pytest.mark.parametrize("manual", [False, True])
async def test_admitted_messages_survive_cancelled_tick_dependency(manual: bool) -> None:
    mind = _fake_mind()

    async def tick(**kwargs: Any) -> None:
        mind.driver.request_cycle()
        cancelled = asyncio.get_running_loop().create_future()
        cancelled.cancel()
        await cancelled

    mind.heartbeat_engine.tick.side_effect = tick
    try:
        waiter = mind.driver.submit_tick() if manual else None
        if not manual:
            mind.driver.request_cycle(is_heartbeat=True)
        await asyncio.wait_for(mind.driver.when_idle(), 2)
        assert waiter is None or waiter.cancelled()
        mind._autonomous_cycle.assert_awaited_once_with(is_heartbeat=False)
        assert not mind.driver.is_busy
    finally:
        await mind.driver.close()


@pytest.mark.parametrize("close_while_waiting", [False, True])
async def test_driver_serves_messages_during_capture_without_replaying_it(
    monkeypatch: pytest.MonkeyPatch, close_while_waiting: bool,
) -> None:
    from agent.heartbeat.maintenance import MaintenanceWindow

    mind = _fake_mind()
    started, release, committed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    replied, finish_reply, cleaned = asyncio.Event(), asyncio.Event(), asyncio.Event()
    events: list[str] = []

    async def capture(memory: Any, *, checkpoint: Any, should_yield: Any) -> None:
        events.append("extract")
        started.set()
        try:
            await release.wait()
            assert should_yield()
            events.append("committed")
            committed.set()
            await checkpoint()
            events.append("resumed")
        finally:
            cleaned.set()

    async def tick(*, maintenance: MaintenanceWindow) -> list[str]:
        await maintenance.capture(mind)
        return ["done"]

    async def cycle(*, is_heartbeat: bool) -> None:
        assert not is_heartbeat and asyncio.current_task() is mind.driver._worker
        assert mind.driver.current_work == "cycle"
        events.append("reply")
        replied.set()
        await finish_reply.wait()

    monkeypatch.setattr("agent.memory.auto_capture.run_auto_capture", capture)
    mind.heartbeat_engine.tick.side_effect = tick
    mind._autonomous_cycle.side_effect = cycle
    try:
        waiter = mind.driver.submit_tick()
        await asyncio.wait_for(started.wait(), 2)
        for _ in range(3):
            mind.driver.request_cycle()
        await asyncio.wait_for(replied.wait(), 2)
        joined = mind.driver.submit_tick()
        assert events == ["extract", "reply"] and not joined.done()
        if close_while_waiting:
            await asyncio.wait_for(mind.driver.close(), 2)
            assert waiter.cancelled() and joined.cancelled()
        else:
            release.set()
            await asyncio.wait_for(committed.wait(), 2)
            assert events[-1] == "committed" and not waiter.done()
            finish_reply.set()
            await asyncio.wait_for(mind.driver.when_idle(), 2)
            assert waiter.result() == joined.result() == ["done"]
            assert events == ["extract", "reply", "committed", "resumed"]
        assert cleaned.is_set()
        mind.heartbeat_engine.tick.assert_awaited_once()
    finally:
        await mind.driver.close()


async def test_maintenance_checkpoint_services_messages_serially_and_preserves_merged_tick():
    mind = _fake_mind()
    entered, release = asyncio.Event(), asyncio.Event()
    user_started, user_release = asyncio.Event(), asyncio.Event()
    events = []

    async def tick(*, maintenance):
        events.append("maintenance_committed")
        entered.set()
        await release.wait()
        assert maintenance.pending.is_set()
        await maintenance.checkpoint()
        events.append("maintenance_resumed")
        return ["scheduled"]

    async def cycle(*, is_heartbeat):
        assert not is_heartbeat
        assert mind.driver.current_work == "cycle"
        events.append("user_started")
        user_started.set()
        await user_release.wait()
        events.append("user_finished")

    mind.heartbeat_engine.tick.side_effect = tick
    mind._autonomous_cycle.side_effect = cycle
    first = mind.driver.submit_tick()
    try:
        await asyncio.wait_for(entered.wait(), 2)
        mind.driver.request_cycle()
        release.set()
        await asyncio.wait_for(user_started.wait(), 2)
        second = mind.driver.submit_tick()
        assert events == ["maintenance_committed", "user_started"]
        user_release.set()
        assert await asyncio.wait_for(first, 2) == await asyncio.wait_for(second, 2) == ["scheduled"]
        await mind.driver.when_idle()
        assert events[-2:] == ["user_finished", "maintenance_resumed"]
        mind.heartbeat_engine.tick.assert_awaited_once()
        mind._autonomous_cycle.assert_awaited_once()
    finally:
        user_release.set()
        release.set()
        await mind.driver.close()


async def test_multichannel_bursts_during_maintenance_are_never_lost_or_parallelized():
    mind = _fake_mind()
    scopes = [build_entity_scope("user", "qq", "42"), build_entity_scope("user", "telegram", "42"),
              build_entity_scope("group", "feishu", "42"), build_entity_scope("user", "webui", "42", session_id="a")]
    handled = []
    active = 0

    async def cycle(*, is_heartbeat):
        nonlocal active
        assert not is_heartbeat and active == 0
        active += 1
        try:
            for queue in (mind.pfc.pending_user, mind.pfc.pending_group):
                while not queue.is_empty():
                    handled.append(queue.popleft())
            await asyncio.sleep(0)
        finally:
            active -= 1

    async def tick(*, maintenance):
        for scope in scopes:
            (mind.pfc.pending_group if scope.startswith("group_") else mind.pfc.pending_user).append(scope)
            for _ in range(4):
                mind.driver.request_cycle()
            assert maintenance.pending.is_set()
            await maintenance.checkpoint()
            assert active == 0
        return []

    mind._autonomous_cycle.side_effect = cycle
    mind.heartbeat_engine.tick.side_effect = tick
    try:
        mind.driver.request_cycle(is_heartbeat=True)
        await asyncio.wait_for(mind.driver.when_idle(), 3)
        assert handled == scopes and len(set(handled)) == 4
        assert mind._autonomous_cycle.await_count == 4  # 心跳末尾不再补一次元决策。
    finally:
        await mind.driver.close()


async def test_close_during_interleaved_reply_cancels_tick_without_resuming_writes():
    mind = _fake_mind()
    entered = asyncio.Event()
    resumed = False

    async def cycle(*, is_heartbeat):
        entered.set()
        await asyncio.Event().wait()

    async def tick(*, maintenance):
        nonlocal resumed
        mind.driver.request_cycle()
        await maintenance.checkpoint()
        resumed = True
        return []

    mind._autonomous_cycle.side_effect = cycle
    mind.heartbeat_engine.tick.side_effect = tick
    waiter = mind.driver.submit_tick()
    await asyncio.wait_for(entered.wait(), 2)
    await asyncio.wait_for(mind.driver.close(), 2)
    assert waiter.cancelled() and not resumed


@pytest.mark.parametrize("arrival_order", list(permutations(("message", "task", "tick"))))
@pytest.mark.parametrize("task_fails", [False, True])
async def test_task_in_flight_orders_mixed_arrivals_without_losing_claims(
    arrival_order, task_fails, decision_clock: list[float],
):
    mind = _fake_mind()
    decision_clock[0] = 3600.0
    entered, release = asyncio.Event(), asyncio.Event()
    events: list[str] = []
    active = 0
    scopes = [build_entity_scope("user", adapter, "shared", "window") for adapter in ("first", "second")]

    async def run(name, *, trigger):
        nonlocal active
        assert active == 0
        active += 1
        events.append(name)
        try:
            if name == "running":
                entered.set()
                await release.wait()
                if task_fails:
                    raise RuntimeError("running task failed")
            return name
        finally:
            active -= 1
            mind.heartbeat_engine.release_task_claim(name)

    async def cycle(*, is_heartbeat):
        nonlocal active
        assert active == 0
        active += 1
        try:
            events.append("heartbeat" if is_heartbeat else "message")
            if not is_heartbeat:
                assert [mind.pfc.pending_user.popleft() for _ in scopes] == scopes
        finally:
            active -= 1

    async def tick(**kwargs):
        assert active == 0
        events.append("tick")
        return ["maintenance"]

    mind.heartbeat_engine.run_claimed_task = run
    mind.heartbeat_engine.tick.side_effect = tick
    mind._autonomous_cycle.side_effect = cycle
    first = mind.driver.submit_task("running")[2]
    queued = waiter = None
    try:
        await asyncio.wait_for(entered.wait(), 2)
        for kind in arrival_order:
            if kind == "message":
                for scope in scopes:
                    mind.pfc.pending_user.append(scope)
                for _ in range(5):
                    mind.driver.request_cycle()
            elif kind == "task":
                accepted, _, queued = mind.driver.submit_task("queued")
                assert accepted
                assert mind.driver.submit_task("running")[0] is False
                assert mind.driver.submit_task("queued")[0] is False
            else:
                waiter = mind.driver.submit_tick()
                abandoned = mind.driver.submit_tick()
                abandoned.cancel()
        mind.driver.request_cycle(is_heartbeat=True)
        assert events == ["running"] and mind.driver.current_work == "task:running"
        release.set()
        await asyncio.wait_for(mind.driver.when_idle(), 2)
        assert await first == (None if task_fails else "running")
        assert await queued == "queued" and await waiter == ["maintenance"]
        assert events == ["running", "message", "queued", "tick", "tick", "heartbeat"]
        assert not mind.heartbeat_engine.claimed and not mind.pfc.has_pending_tasks()
    finally:
        release.set()
        await mind.driver.close()


async def test_message_arriving_in_interleaved_reply_is_latched_for_next_boundary():
    mind = _fake_mind()
    scope = build_entity_scope("user", "arbitrary", "shared", "window")
    entered, release = asyncio.Event(), asyncio.Event()
    handled: list[str] = []
    stages: list[str] = []
    queued = None

    async def cycle(*, is_heartbeat):
        assert not is_heartbeat
        assert mind.pfc.pending_user.popleft() == scope
        handled.append("first" if len(handled) == 0 else "new arrival")
        if len(handled) == 1:
            entered.set()
            await release.wait()

    async def tick(*, maintenance):
        stages.append("committed first")
        mind.pfc.pending_user.append(scope)
        mind.driver.request_cycle()
        await maintenance.checkpoint()
        stages.append("committed second")
        assert maintenance.pending.is_set()
        await maintenance.checkpoint()
        stages.append("finished")
        return stages.copy()

    async def run(name, *, trigger):
        assert stages[-1] == "finished"
        mind.heartbeat_engine.release_task_claim(name)
        return name

    mind.heartbeat_engine.tick.side_effect = tick
    mind.heartbeat_engine.run_claimed_task = run
    mind._autonomous_cycle.side_effect = cycle
    waiter = mind.driver.submit_tick()
    try:
        await asyncio.wait_for(entered.wait(), 2)
        mind.pfc.pending_user.append(scope)
        for _ in range(10):
            mind.driver.request_cycle()
        queued = mind.driver.submit_task("after-maintenance")[2]
        cancelled = mind.driver.submit_tick()
        cancelled.cancel()
        release.set()
        assert await asyncio.wait_for(waiter, 2) == ["committed first", "committed second", "finished"]
        await asyncio.wait_for(mind.driver.when_idle(), 2)
        assert await queued == "after-maintenance"
        assert handled == ["first", "new arrival"]
        mind.heartbeat_engine.tick.assert_awaited_once()
        assert not mind.pfc.has_pending_tasks() and not mind.heartbeat_engine.claimed
    finally:
        release.set()
        await mind.driver.close()


async def test_shutdown_rejects_new_work_and_preserves_unconsumed_messages():
    mind = _fake_mind()
    entered = asyncio.Event()
    scope = build_entity_scope("group", "arbitrary", "room")

    async def run(name, *, trigger):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            mind.heartbeat_engine.release_task_claim(name)

    mind.heartbeat_engine.run_claimed_task = run
    running = mind.driver.submit_task("running")[2]
    await asyncio.wait_for(entered.wait(), 2)
    queued = mind.driver.submit_task("queued")[2]
    tick = mind.driver.submit_tick()
    mind.pfc.pending_group.append(scope)
    mind.driver.request_cycle()
    mind.driver.request_cycle(delay=1)
    await asyncio.wait_for(mind.driver.close(), 2)
    assert running.cancelled() and queued.cancelled() and tick.cancelled()
    assert list(mind.pfc.pending_group.queue) == [scope]
    assert mind.driver.submit_task("late")[0] is False
    assert mind.driver.submit_tick().cancelled()
    mind.driver.request_cycle()
    mind.driver._fire_delayed_cycle()
    await mind.driver.when_idle()
    assert mind._autonomous_cycle.await_count == 0 and not mind.heartbeat_engine.claimed
    assert not mind.driver.is_busy


async def test_shutdown_drains_pending_decision_without_claiming_work(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent.mind import cycle

    mind = _fake_mind()
    mind.set_phase = Mock()
    mind._autonomous_cycle = MethodType(Mind._autonomous_cycle, mind)
    pending = MindTask(TaskType.SELF_TASK, preview="保留待办")
    mind.pfc.add_general_task(pending)
    started, closed = asyncio.Event(), asyncio.Event()

    async def decide(*args: object) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            closed.set()

    monkeypatch.setattr(cycle, "active_goal_lines", AsyncMock(return_value=[]))
    monkeypatch.setattr(cycle, "gather_situation", AsyncMock())
    monkeypatch.setattr(cycle, "think_and_decide", decide)
    mind.driver.request_cycle()
    try:
        await asyncio.wait_for(started.wait(), 2)
    finally:
        await asyncio.wait_for(mind.driver.close(), 2)
    assert closed.is_set() and not mind.driver.is_busy and not mind.pfc._direct_input_waiters
    assert mind.pfc.peek_general_tasks() == [pending]
    mind._schedule_next_cycle.assert_not_called()


async def test_failed_interleaved_reply_keeps_work_and_recovers_without_repeating_maintenance():
    mind = _fake_mind()
    scope = build_entity_scope("user", "arbitrary", "shared")
    mind.pfc.pending_user.append(scope)
    stages = []
    mind._schedule_next_cycle = Mock()

    async def cycle(*, is_heartbeat):
        assert not is_heartbeat
        if mind._autonomous_cycle.await_count == 1:
            raise RuntimeError("model unavailable before consuming message")
        assert mind.pfc.pending_user.popleft() == scope

    async def tick(*, maintenance):
        stages.append("before")
        mind.driver.request_cycle()
        await maintenance.checkpoint()
        stages.append("after")
        return ["maintenance complete"]

    mind.heartbeat_engine.tick.side_effect = tick
    mind._autonomous_cycle.side_effect = cycle
    try:
        assert await asyncio.wait_for(mind.driver.submit_tick(), 2) == ["maintenance complete"]
        assert list(mind.pfc.pending_user.queue) == [scope]
        mind._schedule_next_cycle.assert_called_once_with("用户周期异常后仍有待办", backoff=True)
        mind.driver.request_cycle()
        await asyncio.wait_for(mind.driver.when_idle(), 2)
        assert stages == ["before", "after"] and mind._autonomous_cycle.await_count == 2
        mind.heartbeat_engine.tick.assert_awaited_once()
        assert not mind.pfc.has_pending_tasks()
    finally:
        await mind.driver.close()


async def test_cancelled_task_waiters_do_not_release_claims_or_duplicate_admitted_work():
    mind = _fake_mind()
    entered, release = asyncio.Event(), asyncio.Event()
    executed = []

    async def run(name, *, trigger):
        executed.append(name)
        try:
            if name == "running":
                entered.set()
                await release.wait()
            return name
        finally:
            mind.heartbeat_engine.release_task_claim(name)

    mind.heartbeat_engine.run_claimed_task = run
    first = mind.driver.submit_task("running")[2]
    try:
        await asyncio.wait_for(entered.wait(), 2)
        second = mind.driver.submit_task("queued")[2]
        first.cancel()
        second.cancel()
        assert mind.driver.submit_task("running")[0] is False
        assert mind.driver.submit_task("queued")[0] is False
        release.set()
        await asyncio.wait_for(mind.driver.when_idle(), 2)
        assert executed == ["running", "queued"]
        assert not mind.heartbeat_engine.claimed
    finally:
        release.set()
        await mind.driver.close()


@pytest.mark.parametrize("during_checkpoint", [False, True])
async def test_shutdown_drains_interrupted_reply_and_checkpoint_before_releasing_worker(
    during_checkpoint: bool,
) -> None:
    mind = _fake_mind()
    entered, persist, persisted = asyncio.Event(), asyncio.Event(), asyncio.Event()
    events: list[str] = []

    async def cycle(*, is_heartbeat: bool) -> None:
        mind._reply_idle_event.clear()
        with mind.interrupts.execution("run", "scope"):
            if not during_checkpoint:
                entered.set()
                await mind.interrupts.event("scope").wait()
            events.append("interrupted")
        entered.set()
        await persist.wait()
        events.append("checkpoint_cleared")
        mind._reply_idle_event.set()
        persisted.set()

    mind._autonomous_cycle = cycle
    mind.driver.request_cycle()
    await entered.wait()
    mind.driver.quiesce()
    closing = asyncio.create_task(mind.driver.close())
    await mind.interrupts.drain()
    assert not closing.done() and not persisted.is_set()
    mind.driver.request_cycle()
    persist.set()
    await asyncio.wait_for(closing, 2)
    assert events == ["interrupted", "checkpoint_cleared"]
    assert not mind.driver.is_busy


async def test_overdue_tasks_do_not_drain_ahead_of_waiting_direct_inputs(decision_clock: list[float]) -> None:
    mind = _fake_mind()
    order: list[str] = []

    async def run_task(name: str, *, trigger: str) -> str:
        order.append(name)
        mind.heartbeat_engine.release_task_claim(name)
        return name

    async def cycle(*, is_heartbeat: bool) -> None:
        order.append("message")
        if order.count("message") < 3:
            mind.driver.request_cycle()
        else:
            assert mind.pfc.consume_scope_task(build_entity_scope("user", "qq", "1"))

    mind._autonomous_cycle = cycle
    mind.heartbeat_engine.run_claimed_task = run_task
    try:
        jobs = [mind.driver.submit_task(name)[2] for name in ("first", "second", "third", "last")]
        decision_clock[0] += mind.config.heartbeat_busy_defer_seconds + 1
        assert mind.pfc.restore_input(dict(id=1, ts_ns=1, scope_type="user", scope_id="qq:1",
                                           adapter_key="qq", content="请看一下"))
        mind.driver.request_cycle()
        await asyncio.wait_for(mind.driver.when_idle(), 2)
        assert order == ["first", "message", "second", "message", "third", "message", "last"]
        assert [job.result() for job in jobs] == ["first", "second", "third", "last"]
        assert not mind.heartbeat_engine.claimed
    finally:
        await mind.driver.close()


async def test_waiting_work_gets_a_turn_during_continuous_message_cycles(decision_clock):
    mind = _fake_mind()
    order = []

    async def cycle(*, is_heartbeat: bool) -> None:
        order.append("message")
        if len(order) < 4:
            decision_clock[0] += mind.config.heartbeat_busy_defer_seconds
            mind.driver.request_cycle()

    async def run_task(*args, **kwargs):
        order.append("task")

    async def tick(**kwargs):
        order.append("heartbeat")
        return []

    mind._autonomous_cycle = cycle
    mind.heartbeat_engine.run_claimed_task = run_task
    mind.heartbeat_engine.tick = tick
    try:
        mind.driver.submit_task("check")
        mind.driver.request_cycle(is_heartbeat=True)
        mind.driver.request_cycle()
        await asyncio.wait_for(mind.driver.when_idle(), 2)
        assert order == ["message", "task", "heartbeat", "message"]
        assert mind.driver.waiting_seconds() == {}
    finally:
        await mind.driver.close()
