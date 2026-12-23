from __future__ import annotations

import asyncio
import hashlib
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from channels.minecraft.lifestyle import MinecraftLifestyle
from channels.minecraft.world_plan import WorldPlan, WorldPlanStore


@pytest.mark.asyncio
async def test_lifestyle_waits_for_idle_and_runs_one_reflection(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict] = []

    class Mind:
        async def reflect(self, messages, **kwargs):
            calls.append({"messages": messages, **kwargs})
            return "done"

    monkeypatch.setattr(
        "agent.runtime.singleton.get_runtime",
        lambda: SimpleNamespace(mind=Mind()),
    )
    lifestyle = MinecraftLifestyle(
        mcp_server=lambda: "custom-game",
        server_id=lambda: "local",
        enabled=lambda: True,
        interval_seconds=lambda: 60,
        idle_seconds=lambda: 30,
    )
    lifestyle._last_player_activity -= 31
    lifestyle.tick("online")
    await asyncio.sleep(0)
    await lifestyle.stop()

    assert len(calls) == 1
    assert calls[0]["adapter_key"] == "minecraft"
    assert calls[0]["tool_tags"] == ["mcp:custom-game"]
    assert calls[0]["allow_output_tools"] is False


@pytest.mark.asyncio
async def test_player_activity_cancels_only_lifestyle_reflection() -> None:
    lifestyle = MinecraftLifestyle(
        mcp_server=lambda: "custom-game",
        server_id=lambda: "local",
        enabled=lambda: True,
        interval_seconds=lambda: 300,
        idle_seconds=lambda: 30,
    )
    task = asyncio.create_task(asyncio.sleep(60))
    lifestyle._running = task

    lifestyle.note_player_activity()
    await asyncio.sleep(0)
    lifestyle._clear_task(task)

    assert task.cancelled()
    assert time.monotonic() - lifestyle._last_player_activity < 1


@pytest.mark.asyncio
async def test_lifestyle_hands_off_background_actions_without_polling_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prompts: list[str] = []

    class Mind:
        async def reflect(self, messages, **_kwargs):
            prompts.append(messages[0]["content"])
            return "done"

    monkeypatch.setattr("agent.runtime.singleton.get_runtime", lambda: SimpleNamespace(mind=Mind()))
    lifestyle = MinecraftLifestyle(
        mcp_server=lambda: "custom-game",
        server_id=lambda: "local",
        enabled=lambda: True,
        interval_seconds=lambda: 300,
        idle_seconds=lambda: 30,
    )

    await lifestyle._run()

    assert prompts
    assert "active=true 只表示已受理" in prompts[0]
    assert "最多查询一次对应的 *_status 或 action_status，然后立刻 end_reply" in prompts[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(("interval", "expected"), [(1, 5), (9, 9), (300, 15)])
async def test_lifestyle_handoff_cooldown_is_bounded(
    monkeypatch: pytest.MonkeyPatch, interval: float, expected: float,
) -> None:
    now = 502.718
    monkeypatch.setattr("channels.minecraft.lifestyle.time", SimpleNamespace(monotonic=lambda: now))
    lifestyle = MinecraftLifestyle(
        mcp_server=lambda: "custom-game",
        server_id=lambda: "local",
        enabled=lambda: True,
        interval_seconds=lambda: interval,
        idle_seconds=lambda: 30,
    )
    lifestyle._next_run = 0
    task = asyncio.create_task(asyncio.sleep(0))
    await task
    lifestyle._running = task

    lifestyle._clear_task(task)

    assert lifestyle._next_run == now + expected


@pytest.mark.asyncio
async def test_lifestyle_pause_blocks_new_round_until_resume(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    class Mind:
        async def reflect(self, *_args, **_kwargs):
            nonlocal calls
            calls += 1
            return "done"

    monkeypatch.setattr(
        "agent.runtime.singleton.get_runtime",
        lambda: SimpleNamespace(mind=Mind()),
    )
    lifestyle = MinecraftLifestyle(
        mcp_server=lambda: "custom-game",
        server_id=lambda: "local",
        enabled=lambda: True,
        interval_seconds=lambda: 60,
        idle_seconds=lambda: 30,
    )
    lifestyle._last_player_activity -= 31
    lifestyle.pause()
    lifestyle.tick("online")
    await asyncio.sleep(0)
    assert calls == 0

    lifestyle.resume()
    lifestyle._last_player_activity -= 31
    lifestyle._next_run = 0
    lifestyle.tick("online")
    await asyncio.sleep(0)
    await lifestyle.stop()
    assert calls == 1


def test_world_plan_store_round_trips_and_isolates_worlds(tmp_path) -> None:
    store = WorldPlanStore(tmp_path)
    plan = WorldPlan.from_marker(
        "world-a",
        {
            "home": {"x": 1, "y": 64, "z": 2},
            "mine_entrance": {"x": 7, "y": 64, "z": 2},
            "mine_direction": "east",
            "terrain": "plains_like",
            "home_template": "starter_cabin_v1",
        },
    )

    store.save(plan)

    assert store.load("world-a") == plan
    assert plan.home_phase == "foundation"
    assert store.load("world-b") is None


def test_world_plan_store_ignores_corrupt_data(tmp_path) -> None:
    store = WorldPlanStore(tmp_path)
    digest = hashlib.sha256(b"bad").hexdigest()
    (tmp_path / f"{digest}.json").write_text("{}", encoding="utf-8")

    assert store.load("bad") is None


def test_plan_marker_preserves_existing_home_phase(tmp_path) -> None:
    store = WorldPlanStore(tmp_path)
    current = WorldPlan.from_marker(
        "world-a",
        {
            "home": {"x": 1, "y": 64, "z": 2},
            "mine_entrance": {"x": 1, "y": 64, "z": 8},
            "mine_direction": "south",
            "terrain": "plains_like",
            "home_template": "starter_cabin_v1",
            "home_phase": "walls",
            "activity_index": 4,
        },
    )
    store.save(current)
    lifestyle = MinecraftLifestyle(
        mcp_server=lambda: "custom-game",
        server_id=lambda: "world-a",
        enabled=lambda: True,
        interval_seconds=lambda: 60,
        idle_seconds=lambda: 30,
        plan_store=store,
    )

    lifestyle._save_plan_marker(
        "world-a",
        'WORLD_PLAN={"home":{"x":1,"y":64,"z":2},'
        '"mine_entrance":{"x":1,"y":64,"z":8},'
        '"mine_direction":"south","terrain":"plains_like",'
        '"home_template":"starter_cabin_v1"}',
    )

    saved = store.load("world-a")
    assert saved is not None
    assert saved.home_phase == "walls"
    assert saved.activity_index == 4


def test_plan_marker_rejects_unverified_phase_advance(tmp_path) -> None:
    store = WorldPlanStore(tmp_path)
    current = WorldPlan.from_marker(
        "world-a",
        {
            "home": {"x": 1, "y": 64, "z": 2},
            "mine_entrance": {"x": 1, "y": 64, "z": 8},
            "mine_direction": "south",
            "terrain": "plains_like",
            "home_template": "starter_cabin_v1",
            "home_phase": "walls",
        },
    )
    store.save(current)
    lifestyle = MinecraftLifestyle(
        mcp_server=lambda: "custom-game",
        server_id=lambda: "world-a",
        enabled=lambda: True,
        interval_seconds=lambda: 60,
        idle_seconds=lambda: 30,
        plan_store=store,
    )

    lifestyle._save_plan_marker(
        "world-a",
        'WORLD_PLAN={"home":{"x":1,"y":64,"z":2},'
        '"mine_entrance":{"x":1,"y":64,"z":8},'
        '"mine_direction":"south","terrain":"plains_like",'
        '"home_template":"starter_cabin_v1","home_phase":"roof"}',
    )

    saved = store.load("world-a")
    assert saved is not None
    assert saved.home_phase == "walls"


def test_plan_marker_accepts_verified_phase_advance(tmp_path) -> None:
    store = WorldPlanStore(tmp_path)
    store.save(
        WorldPlan.from_marker(
            "world-a",
            {
                "home": {"x": 1, "y": 64, "z": 2},
                "mine_entrance": {"x": 1, "y": 64, "z": 8},
                "mine_direction": "south",
                "terrain": "plains_like",
                "home_template": "starter_cabin_v1",
                "home_phase": "walls",
            },
        ),
    )
    lifestyle = MinecraftLifestyle(
        mcp_server=lambda: "custom-game",
        server_id=lambda: "world-a",
        enabled=lambda: True,
        interval_seconds=lambda: 60,
        idle_seconds=lambda: 30,
        plan_store=store,
    )

    lifestyle._save_plan_marker(
        "world-a",
        "TEMPLATE_VERIFIED=true\n"
        'WORLD_PLAN={"home":{"x":1,"y":64,"z":2},'
        '"mine_entrance":{"x":1,"y":64,"z":8},'
        '"mine_direction":"south","terrain":"plains_like",'
        '"home_template":"starter_cabin_v1","home_phase":"roof"}',
    )

    saved = store.load("world-a")
    assert saved is not None
    assert saved.home_phase == "roof"


def test_plan_marker_records_runtime_world_signature(tmp_path) -> None:
    store = WorldPlanStore(tmp_path)
    lifestyle = MinecraftLifestyle(
        mcp_server=lambda: "custom-game",
        server_id=lambda: "world-a",
        world_signature=lambda: "127.0.0.1:7850:AnelfBot:overworld",
        enabled=lambda: True,
        interval_seconds=lambda: 60,
        idle_seconds=lambda: 30,
        plan_store=store,
    )

    lifestyle._save_plan_marker(
        "world-a",
        'WORLD_PLAN={"home":{"x":1,"y":64,"z":2},'
        '"mine_entrance":{"x":1,"y":64,"z":8},'
        '"mine_direction":"south","terrain":"plains_like",'
        '"home_template":"starter_cabin_v1"}',
    )

    saved = store.load("world-a")
    assert saved is not None
    assert saved.world_signature == "127.0.0.1:7850:AnelfBot:overworld"


@pytest.mark.asyncio
async def test_lifestyle_replans_when_world_signature_changes(
    monkeypatch: pytest.MonkeyPatch, tmp_path,
) -> None:
    prompts: list[str] = []

    class Mind:
        async def reflect(self, messages, **_kwargs):
            prompts.append(messages[0]["content"])
            return ""

    monkeypatch.setattr("agent.runtime.singleton.get_runtime", lambda: SimpleNamespace(mind=Mind()))
    store = WorldPlanStore(tmp_path)
    store.save(
        WorldPlan.from_marker(
            "world-a",
            {
                "world_signature": "127.0.0.1:7850:AnelfBot:overworld",
                "home": {"x": 1, "y": 64, "z": 2},
                "mine_entrance": {"x": 1, "y": 64, "z": 8},
                "mine_direction": "south",
                "terrain": "plains_like",
                "home_template": "starter_cabin_v1",
            },
        ),
    )
    lifestyle = MinecraftLifestyle(
        mcp_server=lambda: "custom-game",
        server_id=lambda: "world-a",
        world_signature=lambda: "127.0.0.1:7327:AnelfBot:overworld",
        enabled=lambda: True,
        interval_seconds=lambda: 60,
        idle_seconds=lambda: 30,
        plan_store=store,
    )
    lifestyle._last_player_activity -= 31
    lifestyle.tick("online")
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    await lifestyle.stop()

    assert prompts
    assert "base_planning" in prompts[0]


@pytest.mark.asyncio
async def test_lifestyle_advances_focus_after_an_empty_reflection(
    monkeypatch: pytest.MonkeyPatch, tmp_path,
) -> None:
    class Mind:
        async def reflect(self, *_args, **_kwargs):
            return ""

    monkeypatch.setattr("agent.runtime.singleton.get_runtime", lambda: SimpleNamespace(mind=Mind()))
    store = WorldPlanStore(tmp_path)
    store.save(
        WorldPlan.from_marker(
            "world-a",
            {
                "home": {"x": 1, "y": 64, "z": 2},
                "mine_entrance": {"x": 1, "y": 64, "z": 8},
                "mine_direction": "south",
                "terrain": "plains_like",
                "home_template": "starter_cabin_v1",
                "activity_index": 2,
            },
        ),
    )
    lifestyle = MinecraftLifestyle(
        mcp_server=lambda: "custom-game",
        server_id=lambda: "world-a",
        enabled=lambda: True,
        interval_seconds=lambda: 60,
        idle_seconds=lambda: 30,
        plan_store=store,
    )
    lifestyle._last_player_activity -= 31
    lifestyle.tick("online")
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    await lifestyle.stop()

    saved = store.load("world-a")
    assert saved is not None
    assert saved.activity_index == 3


@pytest.mark.asyncio
async def test_lifestyle_persists_world_plan_marker(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    class Mind:
        async def reflect(self, *_args, **_kwargs):
            return ('WORLD_PLAN={"home":{"x":1,"y":64,"z":2},'
                    '"mine_entrance":{"x":1,"y":64,"z":8},'
                    '"mine_direction":"south","terrain":"plains_like",'
                    '"home_template":"starter_cabin_v1"}')

    monkeypatch.setattr("agent.runtime.singleton.get_runtime", lambda: SimpleNamespace(mind=Mind()))
    store = WorldPlanStore(tmp_path)
    lifestyle = MinecraftLifestyle(
        mcp_server=lambda: "custom-game",
        server_id=lambda: "world-a",
        enabled=lambda: True,
        interval_seconds=lambda: 60,
        idle_seconds=lambda: 30,
        plan_store=store,
    )
    lifestyle._last_player_activity -= 31
    lifestyle.tick("online")
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    await lifestyle.stop()

    plan = store.load("world-a")
    assert plan is not None
    assert plan.mine_direction == "south"


@pytest.mark.asyncio
async def test_lifestyle_preserves_runtime_activity_index_from_stale_marker(
    monkeypatch: pytest.MonkeyPatch, tmp_path,
) -> None:
    class Mind:
        async def reflect(self, *_args, **_kwargs):
            return ('WORLD_PLAN={"home":{"x":1,"y":64,"z":2},'
                    '"mine_entrance":{"x":1,"y":64,"z":8},'
                    '"mine_direction":"south","terrain":"plains_like",'
                    '"home_template":"starter_cabin_v1","activity_index":0}')

    monkeypatch.setattr("agent.runtime.singleton.get_runtime", lambda: SimpleNamespace(mind=Mind()))
    store = WorldPlanStore(tmp_path)
    store.save(WorldPlan.from_marker("world-a", {
        "home": {"x": 1, "y": 64, "z": 2},
        "mine_entrance": {"x": 1, "y": 64, "z": 8},
        "mine_direction": "south", "terrain": "plains_like",
        "home_template": "starter_cabin_v1", "activity_index": 4,
    }))
    lifestyle = MinecraftLifestyle(
        mcp_server=lambda: "custom-game",
        server_id=lambda: "world-a", enabled=lambda: True,
        interval_seconds=lambda: 60, idle_seconds=lambda: 30, plan_store=store,
    )
    lifestyle._last_player_activity -= 31
    lifestyle.tick("online")
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    await lifestyle.stop()

    saved = store.load("world-a")
    assert saved is not None
    assert saved.activity_index == 5


@pytest.mark.asyncio
async def test_completed_home_is_not_scheduled_for_construction(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    reflect = AsyncMock(return_value="")
    monkeypatch.setattr("agent.runtime.singleton.get_runtime", lambda: SimpleNamespace(mind=SimpleNamespace(reflect=reflect)))
    store = WorldPlanStore(tmp_path)
    store.save(WorldPlan.from_marker("world", {
        "home": {"x": 0, "y": 64, "z": 0}, "home_phase": "complete", "activity_index": 3,
        "mine_entrance": {"x": 0, "y": 64, "z": 8}, "mine_direction": "south",
    }))
    lifestyle = MinecraftLifestyle(
        server_id=lambda: "world", mcp_server=lambda: "custom-game", enabled=lambda: True,
        interval_seconds=lambda: 60, idle_seconds=lambda: 30, plan_store=store,
    )
    await lifestyle._run()
    assert "本轮偏好活动是 mining" in reflect.await_args.args[0][0]["content"]
    assert reflect.await_args.kwargs["tool_tags"] == ["mcp:custom-game"]


def test_world_change_does_not_reuse_old_home_progress(tmp_path: Path) -> None:
    store = WorldPlanStore(tmp_path)
    store.save(WorldPlan.from_marker("world", {
        "home": {"x": 0, "y": 64, "z": 0}, "home_phase": "complete",
        "world_signature": "old-world", "activity_index": 5,
    }))
    lifestyle = MinecraftLifestyle(
        server_id=lambda: "world", mcp_server=lambda: "custom-game", world_signature=lambda: "new-world",
        enabled=lambda: True, interval_seconds=lambda: 60, idle_seconds=lambda: 30, plan_store=store,
    )
    lifestyle._save_plan_marker("world", 'WORLD_PLAN={"home":{"x":10,"y":70,"z":20}}')
    saved = store.load("world")
    assert saved is not None
    assert saved.home_phase == "foundation"
    assert saved.activity_index == 0
    assert saved.world_signature == "new-world"


def test_autonomous_marker_cannot_move_existing_home(tmp_path: Path) -> None:
    store = WorldPlanStore(tmp_path)
    original = WorldPlan.from_marker("world", {"home": {"x": 0, "y": 64, "z": 0}})
    store.save(original)
    lifestyle = MinecraftLifestyle(
        server_id=lambda: "world", mcp_server=lambda: "custom-game", enabled=lambda: True,
        interval_seconds=lambda: 60, idle_seconds=lambda: 30, plan_store=store,
    )
    lifestyle._save_plan_marker("world", 'WORLD_PLAN={"home":{"x":10,"y":70,"z":20}}')
    assert store.load("world") == original


@pytest.mark.asyncio
async def test_lifestyle_advances_without_interpreting_free_text_as_control(
    monkeypatch: pytest.MonkeyPatch, tmp_path,
) -> None:
    class Mind:
        async def reflect(self, *_args, **_kwargs):
            return "mine_resources rejected: MINING_LOW_SUPPLIES"

    monkeypatch.setattr("agent.runtime.singleton.get_runtime", lambda: SimpleNamespace(mind=Mind()))
    store = WorldPlanStore(tmp_path)
    store.save(WorldPlan.from_marker("world-a", {
        "home": {"x": 1, "y": 64, "z": 2},
        "mine_entrance": {"x": 1, "y": 64, "z": 8},
        "mine_direction": "south", "terrain": "plains_like",
        "home_template": "starter_cabin_v1", "activity_index": 4,
    }))
    lifestyle = MinecraftLifestyle(
        mcp_server=lambda: "custom-game",
        server_id=lambda: "world-a", enabled=lambda: True,
        interval_seconds=lambda: 60, idle_seconds=lambda: 30, plan_store=store,
    )
    lifestyle._last_player_activity -= 31
    lifestyle.tick("online")
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    await lifestyle.stop()

    saved = store.load("world-a")
    assert saved is not None
    assert saved.activity_index == 5
