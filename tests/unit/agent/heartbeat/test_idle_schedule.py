"""心跳 idle 调度单元测试：空闲计数 / 选择优先级 / 单例校验 / 同任务去重。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agent.heartbeat.config import (
    HeartbeatConfig,
    ScheduleMode,
    TaskSchedule,
    validate_schedules,
)
from agent.heartbeat.engine import HeartbeatEngine
from agent.memory.memory_types import MemoryType
from agent.task.model import TaskDefinition, TaskResult


def _task(name: str, *, enabled: bool = True) -> TaskDefinition:
    return TaskDefinition(name=name, prompt=f"{name} prompt")


def _result(name: str) -> TaskResult:
    return TaskResult(
        task_name=name, content="产出", memory_type=MemoryType.REFLECTION,
        source=name,
    )


class _FakeRegistry:
    """最小任务注册表替身（避免读取真实 config/tasks）。"""

    def __init__(self, tasks: dict[str, TaskDefinition], file_stems: frozenset[str] = frozenset()) -> None:
        self._tasks = tasks
        self._file_stems = file_stems

    def get(self, name: str):
        return self._tasks.get(name)

    def task_file_exists(self, name: str) -> bool:
        return name in self._file_stems

    def file_stems(self) -> set[str]:
        return set(self._file_stems)

    def is_dir_available(self) -> bool:
        return True

    def list_all(self):
        return list(self._tasks.values())

    def reload(self) -> None:  # pragma: no cover - 引擎 reload 不在测试路径
        pass


def _make_engine(
    schedules: list[TaskSchedule],
    tasks: dict[str, TaskDefinition],
    monkeypatch: pytest.MonkeyPatch,
    *,
    last_activity: float = 0.0,
    file_stems: frozenset[str] = frozenset(),
    save_calls: list[HeartbeatConfig] | None = None,
) -> tuple[HeartbeatEngine, SimpleNamespace]:
    mind = SimpleNamespace(
        last_activity_ts=last_activity,
        is_reply=False,
        _autonomous_cycle=AsyncMock(),
        _reset_phase_if_idle=Mock(),
        pfc=SimpleNamespace(pending_analysis=[]),
    )
    from agent.config import MindConfig
    from agent.mind.driver import MindDriver
    from agent.mind.interrupt import InterruptRegistry
    mind.interrupts = InterruptRegistry()
    mind._reply_idle_event = asyncio.Event()
    mind._reply_idle_event.set()
    mind.config = MindConfig()
    mind.driver = MindDriver(mind)
    config = HeartbeatConfig(task_schedules=schedules)

    # 隔离真实配置文件：TaskRegistry / get_heartbeat_config / save 均指向测试替身
    # （save 落盘路径是模块级 _CONFIG_PATH，不隔离会覆盖真实 config/heartbeat.json）
    monkeypatch.setattr(
        "agent.heartbeat.engine.TaskRegistry", lambda: _FakeRegistry(tasks, file_stems),
    )
    monkeypatch.setattr(
        "agent.heartbeat.engine.get_heartbeat_config", lambda: config,
    )
    if save_calls is None:
        monkeypatch.setattr(HeartbeatConfig, "save", lambda self, path=None: None)
    else:
        monkeypatch.setattr(
            HeartbeatConfig, "save", lambda self, path=None: save_calls.append(self),
        )
    # 间隔真源（mind.heartbeat_interval）打桩，隔离真实 mind 配置
    monkeypatch.setattr("agent.heartbeat.engine.current_interval_seconds", lambda: 300)
    engine = HeartbeatEngine(mind, SimpleNamespace(), memory=mind, skills=None)
    mind.heartbeat_engine = engine
    # 内置维护与执行器全部替身化：测试只关心调度决策
    engine._run_maintenance = AsyncMock()  # type: ignore[method-assign]
    engine.executor = SimpleNamespace(run=AsyncMock(side_effect=lambda t, e, **k: _result(t.name)))
    return engine, mind


async def test_two_editors_merge_across_a_tick_and_reject_conflicts(monkeypatch) -> None:
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from web.routers.config import router

    rows = [TaskSchedule(name, ScheduleMode.HEARTBEAT, every_n_beats=10) for name in ("a", "b")]
    save = HeartbeatConfig.save
    engine, mind = _make_engine(rows, {name: _task(name) for name in ("a", "b")}, monkeypatch)
    monkeypatch.setattr(HeartbeatConfig, "save", save)
    monkeypatch.setattr("agent.heartbeat.config._instance", engine.config)
    monkeypatch.setattr("services.heartbeat.get_runtime", lambda: SimpleNamespace(mind=mind))
    monkeypatch.setattr(engine, "_write_heartbeat_status", AsyncMock())
    app = FastAPI()
    app.include_router(router)
    url = "/config/heartbeat"
    transport = ASGITransport(app=app)
    async with (AsyncClient(transport=transport, base_url="http://test") as alice,
                AsyncClient(transport=transport, base_url="http://test") as bob):
        first = (await alice.get(url)).json()["task_schedules"]
        second = (await bob.get(url)).json()["task_schedules"]
        await engine.tick()
        assert engine.config.task_schedules[0].beat_count == 1
        a_changes = [{**first[0], "every_n_beats": 11}, first[1]]
        b_changes = [second[0], {**second[1], "every_n_beats": 12}]
        for client, base, changed in ((alice, first, a_changes), (bob, second, b_changes)):
            response = await client.put(url, json={"base_task_schedules": base, "task_schedules": changed})
            assert response.status_code == 200, response.text
        live = (await bob.get(url)).json()["task_schedules"]
        assert [(s["every_n_beats"], s["beat_count"]) for s in live] == [(11, 1), (12, 1)]
        rejected = await alice.put(url, json={"enabled": False, "base_task_schedules": first,
                                             "task_schedules": [first[1]]})
        assert rejected.status_code == 409 and engine.config.enabled
        assert (await alice.put(url, json={"task_schedules": []})).status_code == 428
        reset = await alice.put(url, json={"base_task_schedules": live, "task_schedules": live,
                                          "reset_schedule_counters": ["b"]})
        assert reset.status_code == 200
        assert [(s.every_n_beats, s.beat_count) for s in HeartbeatConfig.load().task_schedules] == [(11, 1), (12, 0)]


class TestIdleConfig:
    def test_validate_allows_single_idle(self) -> None:
        schedules = [
            TaskSchedule(task_name="self_reflection", mode=ScheduleMode.IDLE),
            TaskSchedule(task_name="b", mode=ScheduleMode.HEARTBEAT),
        ]
        assert validate_schedules(schedules) is None

    def test_validate_rejects_multiple_idle(self) -> None:
        schedules = [
            TaskSchedule(task_name="self_reflection", mode=ScheduleMode.IDLE),
            TaskSchedule(task_name="b", mode=ScheduleMode.IDLE),
        ]
        err = validate_schedules(schedules)
        assert err is not None and "仅允许一条" in err
        cfg = HeartbeatConfig(task_schedules=schedules[:1])
        with pytest.raises(ValueError, match="仅允许一条"):
            cfg.set_schedule(schedules[1])
        assert cfg.task_schedules == schedules[:1]

    def test_idle_dict_round_trip(self) -> None:
        schedule = TaskSchedule(
            task_name="self_reflection", mode=ScheduleMode.IDLE,
            every_n_beats=4, beat_count=2,
        )
        data = schedule.to_dict()
        assert data["mode"] == "idle"
        assert data["every_n_beats"] == 4
        assert data["beat_count"] == 2
        restored = TaskSchedule.from_dict(data)
        assert restored.mode == ScheduleMode.IDLE
        assert restored.every_n_beats == 4
        assert restored.beat_count == 2


class TestOrphanSchedulePrune:
    def test_prunes_schedule_whose_task_file_deleted(self, monkeypatch) -> None:
        """任务文件已删除的调度在引擎启动时被清理并落盘。"""
        save_calls: list[HeartbeatConfig] = []
        schedules = [
            TaskSchedule(task_name="gone", mode=ScheduleMode.HEARTBEAT, every_n_beats=2),
            TaskSchedule(task_name="alive", mode=ScheduleMode.HEARTBEAT, every_n_beats=2),
        ]
        tasks = {"alive": _task("alive")}
        engine, _ = _make_engine(schedules, tasks, monkeypatch, save_calls=save_calls)
        assert [s.task_name for s in engine.config.task_schedules] == ["alive"]
        assert len(save_calls) == 1

    def test_keeps_schedule_when_task_file_exists_but_unloadable(self, monkeypatch) -> None:
        """任务文件仍在（如 JSON 损坏）时不清理调度，保留 WARN 由人工处理。"""
        save_calls: list[HeartbeatConfig] = []
        schedules = [TaskSchedule(task_name="broken", mode=ScheduleMode.HEARTBEAT, every_n_beats=2)]
        engine, _ = _make_engine(
            schedules, {}, monkeypatch, file_stems=frozenset({"broken"}), save_calls=save_calls,
        )
        assert [s.task_name for s in engine.config.task_schedules] == ["broken"]
        assert save_calls == []

    def test_no_orphans_no_save(self, monkeypatch) -> None:
        save_calls: list[HeartbeatConfig] = []
        schedules = [TaskSchedule(task_name="a", mode=ScheduleMode.HEARTBEAT, every_n_beats=2)]
        engine, _ = _make_engine(schedules, {"a": _task("a")}, monkeypatch, save_calls=save_calls)
        assert [s.task_name for s in engine.config.task_schedules] == ["a"]
        assert save_calls == []


class TestOrphanArtifactPrune:
    """任务运行数据残留对账（_prune_orphan_task_artifacts）：兜住绕过正式删除路径
    （delete_task 工具 / Web API）的直删文件——执行历史与交接文件随引擎构造清理。"""

    def test_prunes_history_and_handoff_on_construct(self, monkeypatch, tmp_path) -> None:
        import agent.task.history as task_history
        from agent.task import handoff as task_handoff

        # conftest 已把 TASKS_DIR / TASK_HISTORY 重定向到 tmp_path 下
        task_history.record_execution(
            "gone", started_at=100.0, duration_ms=10, status="success", trigger="manual")
        task_history.record_execution(
            "alive", started_at=200.0, duration_ms=10, status="success", trigger="manual")
        task_handoff.save_handoff("gone", "旧交接")
        task_handoff.save_handoff("alive", "新交接")

        _make_engine(
            [], {"alive": _task("alive")}, monkeypatch,
            file_stems=frozenset({"alive"}),
        )

        assert task_history.get_history("gone") == []
        assert len(task_history.get_history("alive")) == 1
        assert task_handoff.load_handoff("gone") == ""
        assert task_handoff.load_handoff("alive") == "新交接"

    def test_dir_unavailable_skips_prune(self, monkeypatch) -> None:
        """任务目录不可枚举（异常态）时跳过对账，防把全部运行数据误判为残留清除。"""
        import agent.task.history as task_history

        task_history.record_execution(
            "gone", started_at=100.0, duration_ms=10, status="success", trigger="manual")
        engine = HeartbeatEngine.__new__(HeartbeatEngine)
        engine.task_registry = SimpleNamespace(is_dir_available=lambda: False)  # type: ignore[assignment]

        engine._prune_orphan_task_artifacts()

        assert len(task_history.get_history("gone")) == 1


class TestIdleScheduling:
    async def test_counter_accumulates_and_triggers(self, monkeypatch) -> None:
        schedules = [TaskSchedule(task_name="idle_task", mode=ScheduleMode.IDLE, every_n_beats=3)]
        tasks = {"idle_task": _task("idle_task")}
        engine, mind = _make_engine(schedules, tasks, monkeypatch)

        for _ in range(2):
            executed = await engine.tick()
            assert executed == []
        assert schedules[0].beat_count == 2

        executed = await engine.tick()
        assert executed == ["idle_task"]
        # 成功后计数复位
        assert schedules[0].beat_count == 0

    async def test_activity_resets_counter(self, monkeypatch) -> None:
        schedules = [TaskSchedule(task_name="idle_task", mode=ScheduleMode.IDLE, every_n_beats=3)]
        tasks = {"idle_task": _task("idle_task")}
        engine, mind = _make_engine(schedules, tasks, monkeypatch)

        await engine.tick()
        assert schedules[0].beat_count == 1

        # 两次 tick 之间发生真实思考（活动时间戳前移）→ 计数清零
        mind.last_activity_ts = 1000.0
        for _ in range(3):
            await engine.tick()
        assert schedules[0].beat_count == 3 - 1  # 活动当拍清零，其后每拍 +1

    async def test_task_execution_semantics_via_activity(self, monkeypatch) -> None:
        """idle 任务自身执行也会刷新活动（真实路径经 mind.reflect → note_activity）。"""
        schedules = [TaskSchedule(task_name="idle_task", mode=ScheduleMode.IDLE, every_n_beats=1)]
        tasks = {"idle_task": _task("idle_task")}
        engine, mind = _make_engine(schedules, tasks, monkeypatch)

        original_run = engine.executor.run

        async def _run_with_activity(task, entity, **kwargs):
            result = await original_run(task, entity, **kwargs)
            mind.last_activity_ts += 1.0  # 模拟 reflect 入口的 note_activity
            return result

        engine.executor.run = _run_with_activity
        assert await engine.tick() == ["idle_task"]
        # 活动已刷新 → 下一拍不触发（计数归零后重新累计）
        assert await engine.tick() == []

    async def test_scheduled_task_takes_priority_and_freezes_idle(self, monkeypatch) -> None:
        """确定性调度到期优先；idle 计数在让位期间不累计。"""
        schedules = [
            TaskSchedule(task_name="hb_task", mode=ScheduleMode.HEARTBEAT, every_n_beats=1),
            TaskSchedule(task_name="idle_task", mode=ScheduleMode.IDLE, every_n_beats=2),
        ]
        tasks = {"hb_task": _task("hb_task"), "idle_task": _task("idle_task")}
        engine, mind = _make_engine(schedules, tasks, monkeypatch)

        executed = await engine.tick()
        assert executed == ["hb_task"]
        # idle 未被评估（有心跳任务到期），计数保持 0
        assert schedules[1].beat_count == 0

    async def test_no_idle_schedule_means_no_pending_trigger(self, monkeypatch) -> None:
        schedules = [TaskSchedule(task_name="hb_task", mode=ScheduleMode.HEARTBEAT, every_n_beats=100)]
        tasks = {"hb_task": _task("hb_task")}
        engine, mind = _make_engine(schedules, tasks, monkeypatch)
        executed = await engine.tick()
        assert executed == []


class TestInflightDedup:
    async def test_idle_reflection_shares_cooldown_and_claim(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import time

        from agent.task.history import record_execution
        from core.config import ConfigManager

        schedule = TaskSchedule("self_reflection", mode=ScheduleMode.IDLE, every_n_beats=1)
        tasks = {"self_reflection": _task("self_reflection")}
        engine, _ = _make_engine([schedule], tasks, monkeypatch)
        record_execution(
            "self_reflection", started_at=time.time(), duration_ms=1,
            status="error", trigger="autonomous",
        )
        assert await engine.tick() == []
        assert schedule.beat_count == 1
        engine.executor.run.assert_not_called()
        ConfigManager.set("reflection_cooldown_minutes", 0)

        def run(task: TaskDefinition, entity: object, **kwargs: object) -> TaskResult:
            assert not engine.claim_task(task.name)[0]
            return _result(task.name)

        engine.executor.run.side_effect = run
        assert await engine.tick() == ["self_reflection"]
        assert engine.executor.run.call_args.kwargs["trigger"] == "idle"
        assert "self_reflection" not in engine._task_inflight

    @pytest.mark.parametrize("status", ["success", "no_output", "incomplete", "error"])
    async def test_reflection_cooldown_uses_own_persistent_history(self, monkeypatch, status):
        import time

        from agent.task.history import record_execution
        from agent.task.reflection import last_reflection_time

        tasks = {"self_reflection": _task("self_reflection"), "other": _task("other")}
        engine, mind = _make_engine([], tasks, monkeypatch)
        now = time.time()
        record_execution("other", started_at=now, duration_ms=1, status="success", trigger="manual")
        assert last_reflection_time() == 0
        accepted, _ = engine.claim_task("self_reflection")
        assert accepted
        assert not engine.claim_task("self_reflection")[0]
        engine.release_task_claim("self_reflection")
        record_execution("self_reflection", started_at=now, duration_ms=1, status=status, trigger="autonomous")
        # 新引擎实例仍读取同一历史，普通内部 reflect 不再拥有反思时间戳。
        reopened, _ = _make_engine([], tasks, monkeypatch)
        assert last_reflection_time() == pytest.approx(now, abs=.001)
        assert not reopened.claim_task("self_reflection")[0]
        assert reopened.claim_task("other")[0]
        from core.config import ConfigManager
        ConfigManager.set("reflection_cooldown_minutes", 0)
        assert reopened.claim_task("self_reflection")[0]

    async def test_inline_reflection_preserves_model_reason_and_releases_after_cancel(self, monkeypatch):
        schedule = TaskSchedule("self_reflection", mode=ScheduleMode.MANUAL, model_id="selected", reasoning_effort="high")
        engine, _ = _make_engine([schedule], {"self_reflection": _task("self_reflection")}, monkeypatch)
        engine.executor.run.side_effect = asyncio.CancelledError()
        with pytest.raises(asyncio.CancelledError):
            await engine.run_task("self_reflection", trigger="autonomous", extra_note="reason")
        assert "self_reflection" not in engine._task_inflight
        kwargs = engine.executor.run.call_args.kwargs
        assert kwargs["model_id"] == "selected" and kwargs["reasoning_effort"] == "high"
        assert kwargs["extra_note"] == "reason" and kwargs["trigger"] == "autonomous"

    async def test_run_task_rejects_duplicate_while_running(self, monkeypatch) -> None:
        schedules: list[TaskSchedule] = []
        tasks = {"a": _task("a")}
        engine, _ = _make_engine(schedules, tasks, monkeypatch)

        release = asyncio.Event()

        async def _slow_run(task, entity, **kwargs):
            await release.wait()
            return _result(task.name)

        engine.executor.run = _slow_run
        first = asyncio.create_task(engine.run_task("a"))
        await asyncio.sleep(0)  # 让首任务进入执行（登记 inflight）
        duplicate = await engine.run_task("a")
        assert duplicate is None
        release.set()
        assert (await first) == "产出"

    async def test_tick_skips_inflight_task(self, monkeypatch) -> None:
        schedules = [
            TaskSchedule(task_name="a", mode=ScheduleMode.HEARTBEAT, every_n_beats=1),
            TaskSchedule(task_name="b", mode=ScheduleMode.HEARTBEAT, every_n_beats=100),
        ]
        tasks = {"a": _task("a"), "b": _task("b")}
        engine, _ = _make_engine(schedules, tasks, monkeypatch)

        # 模拟 a 正被手动触发排队/执行：tick 不得抢跑同任务
        engine._task_inflight.add("a")
        executed = await engine.tick()
        assert executed == []  # a 被跳过，b 未到期

    async def test_tick_inflight_cleared_after_run(self, monkeypatch) -> None:
        schedules = [TaskSchedule(task_name="a", mode=ScheduleMode.HEARTBEAT, every_n_beats=1)]
        tasks = {"a": _task("a")}
        engine, _ = _make_engine(schedules, tasks, monkeypatch)
        await engine.tick()
        assert "a" not in engine._task_inflight

    async def test_tick_failure_keeps_marker_for_retry(self, monkeypatch) -> None:
        schedules = [TaskSchedule(task_name="a", mode=ScheduleMode.HEARTBEAT, every_n_beats=1)]
        tasks = {"a": _task("a")}
        engine, _ = _make_engine(schedules, tasks, monkeypatch)

        async def _boom(task, entity, **kwargs):
            raise RuntimeError("boom")

        engine.executor.run = _boom
        executed = await engine.tick()
        assert executed == []
        # 失败不清零计数（at-least-once），且 inflight 已释放
        assert schedules[0].beat_count >= schedules[0].every_n_beats
        assert "a" not in engine._task_inflight


class TestStartTaskBackground:
    """后台手动触发：校验前置 + 立即返回，不阻塞调用方（AI 工具 execute_task 路径）。"""

    def test_rejects_missing_task(self, monkeypatch) -> None:
        engine, _ = _make_engine([], {}, monkeypatch)
        ok, msg = engine.start_task_background("nope")
        assert ok is False and "不存在" in msg

    def test_rejects_disabled_task(self, monkeypatch) -> None:
        tasks = {"a": TaskDefinition(name="a", prompt="p", enabled=False)}
        engine, _ = _make_engine([], tasks, monkeypatch)
        ok, msg = engine.start_task_background("a")
        assert ok is False and "已禁用" in msg

    def test_rejects_inflight_task(self, monkeypatch) -> None:
        engine, _ = _make_engine([], {"a": _task("a")}, monkeypatch)
        engine._task_inflight.add("a")
        ok, msg = engine.start_task_background("a")
        assert ok is False and "已在执行" in msg

    async def test_accepts_and_schedules_run_task(self, monkeypatch) -> None:
        engine, mind = _make_engine([], {"a": _task("a")}, monkeypatch)
        engine.run_claimed_task = AsyncMock(return_value="产出")  # type: ignore[method-assign]
        ok, msg = engine.start_task_background("a")
        assert ok is True and "后台" in msg
        duplicate_ok, duplicate_msg = engine.start_task_background("a")
        assert duplicate_ok is False and "排队" in duplicate_msg
        await mind.driver.when_idle()
        engine.run_claimed_task.assert_awaited_once_with("a", trigger="manual")
        await mind.driver.close()

    @pytest.mark.parametrize("deleted", [False, True])
    async def test_queued_task_rechecks_current_definition(
        self, monkeypatch: pytest.MonkeyPatch, deleted: bool,
    ) -> None:
        tasks = {"a": _task("a")}
        engine, mind = _make_engine([], tasks, monkeypatch)
        entered = asyncio.Event()
        release = asyncio.Event()

        async def _cycle(*, is_heartbeat: bool) -> None:
            entered.set()
            await release.wait()

        mind._autonomous_cycle = _cycle
        try:
            mind.driver.request_cycle()
            await asyncio.wait_for(entered.wait(), 1)
            accepted, _, future = mind.driver.submit_task("a")
            assert accepted and future is not None
            if deleted:
                del tasks["a"]
            else:
                # reload 会替换定义对象；执行边界应读取最新对象。
                tasks["a"] = TaskDefinition(name="a", prompt="updated", enabled=False)
            release.set()
            assert await asyncio.wait_for(future, 1) is None
            engine.executor.run.assert_not_awaited()
            assert "a" not in engine._task_inflight

            tasks["a"] = _task("a")
            accepted, _, future = mind.driver.submit_task("a")
            assert accepted and future is not None
            assert await asyncio.wait_for(future, 1) == "产出"
            engine.executor.run.assert_awaited_once()
            assert "a" not in engine._task_inflight
        finally:
            await mind.driver.close()


# ==================================================================
# 定义文件调度种子（_seed_declared_schedules）
# ==================================================================

class _SeedFakeRegistry:
    """最小任务注册表替身（list_all / get）。"""

    def __init__(self, tasks: list[TaskDefinition]) -> None:
        self._tasks = {t.name: t for t in tasks}

    def list_all(self):
        return list(self._tasks.values())

    def get(self, name: str):
        return self._tasks.get(name)


def _seed_engine(tasks: list[TaskDefinition], cfg: HeartbeatConfig) -> HeartbeatEngine:
    engine = HeartbeatEngine.__new__(HeartbeatEngine)
    engine.task_registry = _SeedFakeRegistry(tasks)  # type: ignore[assignment]
    engine.config = cfg
    engine._warned_missing_tasks = set()
    return engine


@pytest.mark.parametrize("name, mode", [("graph_curation", "heartbeat"), ("self_reflection", "idle")])
def test_seed_declared_schedules_registers_missing(name: str, mode: str) -> None:
    cfg = HeartbeatConfig()
    task = TaskDefinition(
        name=name, prompt="p",
        schedule_mode=mode, schedule_every_n_beats=48,
    )
    engine = _seed_engine([task], cfg)
    engine._seed_declared_schedules()
    schedule = cfg.get_schedule(name)
    assert schedule is not None
    assert schedule.mode == ScheduleMode(mode)
    assert schedule.every_n_beats == 48


def test_seed_reflection_respects_single_idle_schedule() -> None:
    cfg = HeartbeatConfig(task_schedules=[TaskSchedule("other", mode=ScheduleMode.IDLE)])
    task = TaskDefinition(name="self_reflection", prompt="p", schedule_mode="idle")
    engine = _seed_engine([task], cfg)
    engine._seed_declared_schedules()
    assert [s.task_name for s in cfg.task_schedules] == ["other"]


def test_seed_declared_schedules_never_overrides_existing() -> None:
    """heartbeat.json 已有该任务调度 → 定义文件声明不覆盖（运行时配置唯一权威）。"""
    cfg = HeartbeatConfig(task_schedules=[
        TaskSchedule(task_name="graph_curation", mode=ScheduleMode.HEARTBEAT, every_n_beats=7),
    ])
    task = TaskDefinition(
        name="graph_curation", prompt="p",
        schedule_mode="heartbeat", schedule_every_n_beats=48,
    )
    engine = _seed_engine([task], cfg)
    engine._seed_declared_schedules()
    assert cfg.get_schedule("graph_curation").every_n_beats == 7
    assert len(cfg.task_schedules) == 1


@pytest.mark.parametrize("name, mode", [
    ("manual_task", "manual"), ("self_reflection", "heartbeat"), ("self_reflection", "scheduled"),
])
def test_seed_declared_schedules_skips_unsupported(name: str, mode: str) -> None:
    cfg = HeartbeatConfig()
    task = TaskDefinition(name=name, prompt="p", schedule_mode=mode)
    engine = _seed_engine([task], cfg)
    engine._seed_declared_schedules()
    assert cfg.get_schedule(name) is None


class TestReplyPriorityGate:
    """回复优先门控：回复进行中 tick 只做维护与提醒，不启动任务、不递增计数。"""

    async def test_tick_defers_task_while_replying(self, monkeypatch) -> None:
        schedules = [TaskSchedule(task_name="a", mode=ScheduleMode.HEARTBEAT, every_n_beats=1)]
        tasks = {"a": _task("a")}
        engine, mind = _make_engine(schedules, tasks, monkeypatch)
        mind.is_reply = True

        executed = await engine.tick()
        assert executed == []
        engine.executor.run.assert_not_awaited()
        # 让路不递增计数器（对齐心跳忙碌延后语义）
        assert schedules[0].beat_count == 0

        # 回复收尾后下个 tick 正常补跑
        mind.is_reply = False
        assert await engine.tick() == ["a"]

    async def test_gate_still_runs_maintenance(self, monkeypatch) -> None:
        schedules = [TaskSchedule(task_name="a", mode=ScheduleMode.HEARTBEAT, every_n_beats=1)]
        tasks = {"a": _task("a")}
        engine, mind = _make_engine(schedules, tasks, monkeypatch)
        mind.is_reply = True

        await engine.tick()
        engine._run_maintenance.assert_awaited_once()


@pytest.mark.parametrize("intervals", [(1, 1), (1, 3), (2, 2, 3)])
async def test_due_tasks_share_one_execution_slot_per_tick(monkeypatch, intervals) -> None:
    schedules = [TaskSchedule(task_name=f"t{i}", mode=ScheduleMode.HEARTBEAT, every_n_beats=n)
                 for i, n in enumerate(intervals)]
    engine, _ = _make_engine(schedules, {s.task_name: _task(s.task_name) for s in schedules}, monkeypatch)
    counts = dict.fromkeys((s.task_name for s in schedules), 0)
    for _ in range(12):
        names = await engine.tick()
        assert len(names) <= 1
        for name in names:
            counts[name] += 1
            assert not engine.overdue_beats(name)
    assert min(counts.values()) > 0
    if intervals == (1, 1):
        assert list(counts.values()) == [6, 6]
