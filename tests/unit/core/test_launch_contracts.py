"""组合根的启动失败传播与共享资源注册契约。"""

from argparse import Namespace
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from core.flow import FlowMachine
from core.lifecycle import Lifecycle


async def test_nested_bootstrap_failure_stops_parent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import launch
    from agent.runtime import bootstrap
    from agent.storage import migration

    child = FlowMachine()

    @child.node(skip_on_error=False)
    async def failed_storage() -> None:
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(bootstrap, "create_bootstrap", lambda: child)
    monkeypatch.setattr(migration, "finalize_pending_migration", lambda _assign: None)
    monkeypatch.setattr(launch.ConfigManager, "initialize", lambda: None)
    monkeypatch.setattr(launch, "enable_file_logging", lambda: None)
    monkeypatch.setattr(launch, "acquire_instance", lambda *_args: None)
    # The mocked instance lock must never publish test control state into a live checkout.
    monkeypatch.setattr(launch, "__file__", str(tmp_path / "launch.py"))
    monkeypatch.setattr(launch, "_PID_FILE", tmp_path / "logs/anelf.pid")
    Lifecycle.reset()
    try:
        app = launch.create_application(Namespace(no_webui=True))
        result = await app.startup.execute()
        assert not result.success
        assert result.results[-1].name == "run_bootstrap"
        assert "failed_storage" in str(result.results[-1].error)
        assert Lifecycle.get("async_helper_executor") is not None
        assert Lifecycle.get("event_loop_monitor") is not None
        assert "init_approval_rules" not in [node.name for node in result.results]
    finally:
        Lifecycle.reset()


async def test_loop_monitor_captures_stalled_loop_from_another_thread(monkeypatch):
    import threading

    from core import loop_monitor

    dumped = threading.Event()
    thread_names = []

    def dump(*, all_threads):
        assert all_threads
        thread_names.append(threading.current_thread().name)
        dumped.set()

    monkeypatch.setattr(loop_monitor.faulthandler, "dump_traceback", dump)
    monitor = loop_monitor.LoopMonitor(timeout=0.03, interval=0.01)
    monitor.start()
    try:
        # 主循环故意停在等待中，抓栈不能依赖它执行回调。
        assert dumped.wait(3)
    finally:
        monitor.stop()
    assert thread_names == ["event-loop-monitor"]


async def test_shutdown_does_not_start_new_model_extraction(monkeypatch: pytest.MonkeyPatch) -> None:
    import launch
    from agent.memory import auto_capture

    run = AsyncMock()
    monkeypatch.setattr(auto_capture, "run_auto_capture", run)
    app = launch.create_application(Namespace(no_webui=True))
    for _, hook in app._pre_shutdown_hooks:
        awaitable = hook()
        if awaitable is not None:
            await awaitable
    run.assert_not_awaited()


def test_storage_registration_precedes_consumers() -> None:
    from agent.runtime.bootstrap import create_bootstrap

    layers = create_bootstrap()._resolve_layers()
    order = {node.name: index for index, layer in enumerate(layers) for node in layer}
    assert order["init_memory"] < order["register_entity_lifecycles"]
    assert order["register_entity_lifecycles"] < order["register_internal_tools"]
    assert order["register_internal_tools"] < order["assemble_runtime"] < order["recover_unanswered"]
    assert order["recover_unanswered"] < order["start_agent"] < order["register_channel_services"]


async def test_restored_work_waits_for_channel_startup(monkeypatch) -> None:
    import asyncio
    from types import SimpleNamespace

    from agent.runtime.bootstrap import create_bootstrap

    ready, started, wake = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def start():
        started.set()
        await ready.wait()

    channels = SimpleNamespace(start_all=start, stop_all=AsyncMock())
    mind = SimpleNamespace(pfc=SimpleNamespace(has_pending_tasks=lambda: True),
                           driver=SimpleNamespace(request_cycle=wake.set))
    monkeypatch.setattr("agent.runtime.singleton.require_runtime", lambda: SimpleNamespace(mind=mind))
    monkeypatch.setattr("agent.channel.get_channel_manager", lambda: channels)
    monkeypatch.setattr("agent.channel.supervision.is_supervisor_enabled", lambda: False)
    monkeypatch.setattr("agent.realtime.engine.get_realtime_engine",
                        lambda: SimpleNamespace(shutdown_all_sessions=AsyncMock()))
    nodes = {n.name: n for layer in create_bootstrap()._resolve_layers() for n in layer}
    Lifecycle.reset()
    try:
        await nodes["register_channel_services"].func()
        await Lifecycle.start_one("channels")
        await asyncio.wait_for(started.wait(), 2)
        assert not wake.is_set()
        ready.set()
        await asyncio.wait_for(wake.wait(), 2)
    finally:
        await Lifecycle.shutdown_all()
        Lifecycle.reset()


def test_main_returns_nonzero_after_failed_startup_and_cleanup(monkeypatch) -> None:
    from types import SimpleNamespace

    import launch

    app = SimpleNamespace(last_startup=SimpleNamespace(success=False), run=AsyncMock())
    monkeypatch.setattr(launch, "create_application", lambda args: app)
    monkeypatch.setattr(launch, "_setup_faulthandler", lambda: None)
    monkeypatch.setattr(launch, "set_log_level", lambda level: None)
    monkeypatch.setattr(Lifecycle, "restart_requested", lambda: False)
    with pytest.raises(SystemExit) as exit_info:
        launch.main([])
    assert exit_info.value.code == 1
    app.run.assert_awaited_once()


@pytest.mark.parametrize("backend", ["conversation", "memory"])
async def test_critical_close_must_surface_failure(tmp_path, backend):
    from types import SimpleNamespace

    from agent.memory.store.connection import MemoryConnectionManager
    from agent.storage.sqlite_backend import SqliteBackend

    connection = SimpleNamespace(close=AsyncMock(side_effect=OSError("close unavailable")))
    if backend == "conversation":
        owner = SqliteBackend(db_path=str(tmp_path / "main.db"))
        owner._db = connection
    else:
        owner = MemoryConnectionManager(str(tmp_path / "memory.db"))
        owner.db = connection
    with pytest.raises(OSError, match="close unavailable"):
        await owner.close()
