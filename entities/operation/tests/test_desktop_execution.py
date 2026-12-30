"""使用真实受管子进程与模拟输入后端验证桌面边界；绝不发送真实桌面输入。"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import threading
from contextlib import suppress
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from agent.mind.interrupt import InterruptRegistry
from core.cancellation import ToolCancelled, get_execution_signal
from entities.operation import desktop, desktop_process, executor, tools
from entities.operation.desktop_actions import ActionStopped, DesktopActions
from entities.operation.desktop_takeover import InputMonitor, physical_input


async def test_guide_mode_never_sends_input_and_preview_is_revocable(framed_worker, controls):
    from entities.operation.service import OperationService

    service = OperationService()
    log, display, state = framed_worker
    display["window"] = [9, 55, -150, 0, 100, 90]
    state.write_text(json.dumps(display))
    controller = desktop.get_controller()
    assert (await service.change_policy("guide", 0))["ok"]
    assert not (await service.control("execute", controller.revision))["ok"]
    assert not (await service.change_policy("execute", 0))["ok"]
    frame = json.loads(await tools.vision_look())
    guide = await controller.run("drag", {"frame_ref": frame["frame_ref"], "x": 44, "y": 20, "x2": 88, "y2": 42,
                                          "_guide": False})
    assert guide["status"] == "preview" and guide["input_outcome"] == "not_started"
    assert guide["target"]["boxes"] == [[44, 20, 1, 1], [88, 42, 1, 1]]
    assert service.preview(guide["operation_id"]) == frame["path"] and service.preview("forged") is None
    data = json.loads(controls[0].read_text())
    data["items"][0]["bounds"] = [-140, 20, 50, 15]
    controls[0].write_text(json.dumps(data))
    row = json.loads(await tools.desktop_inspect())["controls"][0]
    assert service.preview(guide["operation_id"]) is None
    pressed = json.loads(await tools.desktop_act("press", control_ref=row["control_ref"]))
    assert pressed["status"] == "preview" and pressed["target"]["boxes"] == [[10, 20, 50, 15]]
    assert "pressed" not in json.loads(controls[0].read_text())
    typed = json.loads(await tools.desktop_act("type", text="private", verify="on"))
    assert typed["status"] == "preview" and typed["verification"] == "skipped"
    assert "private" not in str(executor.history(3)) and not log.exists()
    assert (await service.change_policy("execute", controller.revision))["ok"]
    assert not (await controller.run("press", {"control_ref": row["control_ref"]}))["ok"]
    assert not (await controller.run("click", {"frame_ref": frame["frame_ref"]}))["ok"]
    assert not log.exists()


async def test_window_policy_never_captures_desktop_or_clicks_through_overlay(framed_worker, monkeypatch):
    from agent.vision.buffer import get_vision_buffer
    from entities.screen import capture

    log, display, state = framed_worker
    display["window"] = [os.getpid(), 55, -150, 0, 100, 90]
    state.write_text(json.dumps(display))
    monkeypatch.setattr(desktop, "active_window", capture.active_window)
    controller = desktop.get_controller()
    old = json.loads(await tools.vision_look())["frame_ref"]
    pending = get_vision_buffer().track("screen")
    assert (await controller.change_policy("pin", controller.revision))["ok"]
    assert pending.revoked and not get_vision_buffer().screen_capture_for(old)
    display["private"] = True
    state.write_text(json.dumps(display))
    assert "images" not in json.loads(await tools.vision_look(monitor=2))
    view = json.loads(await tools.vision_look())
    assert view["isolated_window"] and view["image_size"] == [100, 90]
    ref = view["frame_ref"]
    for args in ({"_binding": None}, {"frame_ref": old}):
        assert (await controller.run("click", args))["input_outcome"] == "not_started"
    assert (await controller.run("hotkey", {"frame_ref": ref, "keys": "alt+tab"}))["cause"] == "permission"
    display["obscured"] = True
    state.write_text(json.dumps(display))
    guarded = json.loads(await tools.desktop_act("click", x=20, y=14, frame_ref=ref))
    assert "遮挡" in guarded["error"] and guarded["input_outcome"] == "not_started"
    display["window"][1] += 1
    state.write_text(json.dumps(display))
    assert "images" not in json.loads(await tools.vision_look())
    assert not (await controller.run("key", {"frame_ref": ref, "keys": "enter"}))["ok"]
    assert not log.exists()
    display["obscured"] = False
    display["window"][1] -= 1
    state.write_text(json.dumps(display))
    receipt = json.loads(await tools.desktop_act("click", x=20, y=14, frame_ref=ref, verify="off"))
    assert receipt["ok"] and json.loads(log.read_text().splitlines()[0]) == ["move", -130, 14]
    assert (await controller.change_policy("unpin", controller.revision))["ok"]
    assert get_vision_buffer().screen_capture_for(ref) is None


@pytest.mark.parametrize("action", ["click", "right_click", "double_click", "drag", "scroll"])
async def test_same_window_changed_target_rejects_old_frame_before_any_input(framed_worker, action):
    log, display, state = framed_worker
    display["window"] = [20, 55, -200, -10, 105, 90]
    state.write_text(json.dumps(display))
    before = json.loads(await tools.vision_look(monitor=2, region=[37, 23, 148, 116]))
    display["patches"] = [[37 + 80, 23 + 75, 12, 12]]
    state.write_text(json.dumps(display))
    newer = json.loads(await tools.vision_look(monitor=2, region=before["region"]))
    assert newer["frame_ref"] != before["frame_ref"]
    receipt = json.loads(await tools.desktop_act(action, x=5 if action == "drag" else 85, y=80,
                                                x2=85, y2=80, amount=-2, frame_ref=before["frame_ref"]))
    assert receipt["input_outcome"] == "not_started" and receipt["cause"] == "state"
    assert "目标区域" in receipt["error"] and not log.exists()


async def test_distant_motion_and_small_color_noise_do_not_block_fresh_target(framed_worker):
    log, display, state = framed_worker
    before = json.loads(await tools.vision_look())
    display.update(patches=[[72, 24, 320, 210]], color=2)
    state.write_text(json.dumps(display))
    receipt = json.loads(await tools.desktop_act("click", x=0, y=0, frame_ref=before["frame_ref"], verify="off"))
    assert receipt["input_outcome"] == "completed"
    assert json.loads(log.read_text().splitlines()[0]) == ["move", -200, -20]


@pytest.mark.usefixtures("readback_clock")
async def test_pixel_aligned_target_uses_small_probes_and_one_final_view(framed_worker):
    log, display, state = framed_worker
    trace = state.with_name("areas.jsonl")
    display.update(size=[200, 120])
    state.write_text(json.dumps(display))
    ref = json.loads(await tools.vision_look(region=[11, 9, 150, 93]))["frame_ref"]
    display.update(trace_areas=str(trace))
    state.write_text(json.dumps(display))
    result = json.loads(await tools.desktop_act("click", frame_ref=ref, x=40, y=40, verify="on"))
    assert result["ok"] and result["effect"] == "unchanged" and result["settled"]
    areas = [json.loads(line) for line in trace.read_text().splitlines()]
    assert len(areas) >= 4 and areas[-1] == [-200, -20, 200, 120]
    assert all(rect == [-173, 5, 52, 52] for rect in areas[:-1])
    assert json.loads(log.read_text().splitlines()[0]) == ["move", -149, 29]
    display["patches"] = [[50, 48, 5, 5]]
    state.write_text(json.dumps(display))
    stale = json.loads(await tools.desktop_act("click", frame_ref=ref, x=40, y=40, verify="off"))
    assert stale["input_outcome"] == "not_started" and len(log.read_text().splitlines()) == 3


@pytest.mark.parametrize(("action", "sequence", "sent"), [
    ("click", [0, 120], ["move"]),
    ("drag", [0, 120], ["move"]),
    ("scroll", [0, 120], ["move"]),
    ("double_click", [0, 0, 120], ["move", "down", "up"]),
])
async def test_target_repaint_after_move_or_first_click_stops_next_press(framed_worker, action, sequence, sent):
    log, display, state = framed_worker
    ref = json.loads(await tools.vision_look())["frame_ref"]
    display["sequence"] = sequence
    state.write_text(json.dumps(display))
    result = json.loads(await tools.desktop_act(action, frame_ref=ref, x=40, y=30, x2=80, y2=85, amount=2))
    assert result["cause"] == "state" and result["input_released"]
    assert result["completed"] == sent.count("down")
    assert [json.loads(line)[0] for line in log.read_text().splitlines()] == sent


async def test_monitor_disconnect_after_move_prevents_press(framed_worker):
    log, display, state = framed_worker
    ref = json.loads(await tools.vision_look())["frame_ref"]
    display["disconnect_on_move"] = True
    state.write_text(json.dumps(display))
    result = json.loads(await tools.desktop_act("click", frame_ref=ref, x=40, y=30, verify="off"))
    assert result["cause"] == "state" and result["completed"] == 0
    assert [json.loads(line)[0] for line in log.read_text().splitlines()] == ["move"]


async def test_absolute_points_must_match_latest_observed_region(framed_worker):
    log, display, state = framed_worker
    click = {"x": -135, "y": 30}
    assert not (await executor.execute("desktop.click", click))["ok"]
    await tools.vision_look(region=[100, 80, 60, 40])
    assert not (await executor.execute("desktop.click", {"x": -170, "y": 30}))["ok"]
    display["patches"] = [[124, 94, 12, 12]]
    state.write_text(json.dumps(display))
    stale = await executor.execute("desktop.click", click)
    assert "目标区域" in stale["error"] and not log.exists()
    await tools.vision_look(region=[100, 80, 60, 40])
    assert (await executor.execute("desktop.click", click))["ok"]
    assert json.loads(log.read_text().splitlines()[0]) == ["move", -135, 30]


@pytest.mark.usefixtures("readback_clock")
@pytest.mark.parametrize(("motion", "effect"), [
    ("repaint", "changed"), ("distant", "unchanged"), ("static", "unchanged"), ("moving", "unstable"),
])
async def test_readback_compares_action_baseline_and_only_publishes_final_frame(framed_worker, motion, effect):
    from agent.vision.buffer import get_vision_buffer
    log, display, state = framed_worker
    frame = json.loads(await tools.vision_look())
    if motion == "repaint":
        display.update(sequence=[0, 0, 110, 224, 224], color=224)
    elif motion == "moving":
        display["sequence"] = [0, 0] + [110, 224] * 16
    elif motion == "distant":
        display["patches"] = [[80, 0, 320, 240]]
    state.write_text(json.dumps(display))
    result = json.loads(await tools.desktop_act("click", x=32, y=25, frame_ref=frame["frame_ref"], verify="on"))
    assert result["input_outcome"] == "completed" and result["settled"] is (effect != "unstable")
    assert result["view_changed"] == (motion != "static") and result["target_changed"] == (motion in {"repaint", "moving"})
    assert result["effect"] == effect
    assert get_vision_buffer().screen_capture_for(frame["frame_ref"]) is not None
    assert len(list(state.parent.rglob("*.jpg"))) == (1 if motion == "static" else 2)
    assert [json.loads(line)[0] for line in log.read_text().splitlines()] == ["move", "down", "up"]


@pytest.mark.parametrize("switch", ["before", "during", "missing", "same", "denied"])
async def test_control_feedback_only_captures_original_window(framed_worker, controls, monkeypatch, switch):
    from agent.vision.buffer import get_vision_buffer
    from core.desktop_window import WindowGeometry
    from entities.screen import capture

    log, display, state = framed_worker
    window = [os.getpid(), 55, -150, 0, 100, 90]
    control_data = json.loads(controls[0].read_text())
    controls[0].write_text(json.dumps({**control_data, "window": window[0]}))
    display["private"] = True
    if switch != "missing":
        display["window"] = window
    state.write_text(json.dumps(display))
    ref = json.loads(await tools.desktop_inspect(query="搜索"))["controls"][0]["control_ref"]
    original = tools.vision_look

    async def switched(**kwargs):
        assert json.loads(controls[0].read_text())["focused"] == 2
        other = WindowGeometry(42, 66, -150, 0, 100, 90)
        if switch == "before":
            monkeypatch.setattr(capture, "active_window", lambda: other)
        if switch == "during":
            windows = iter([WindowGeometry(*window), other])
            monkeypatch.setattr(capture, "active_window", lambda: next(windows, other))
        if switch == "denied":
            def denied(window: WindowGeometry) -> None:
                raise PermissionError("window denied")
            monkeypatch.setattr(capture, "capture_window", denied)
        return await original(**kwargs)

    monkeypatch.setattr(tools, "vision_look", switched)
    result = json.loads(await tools.desktop_act("focus", control_ref=ref, verify="on"))
    assert result["input_outcome"] == "completed" and result["completed"] == 1
    if switch == "same":
        assert result["verification"] == "captured" and result["window_bound"] and result["isolated_window"]
        assert result["image_size"] == [100, 90]
        assert get_vision_buffer().screen_capture_for(result["frame_ref"]).window.anchor == window
        clicked = json.loads(await tools.desktop_act("click", frame_ref=result["frame_ref"], x=10, y=20))
        assert clicked["ok"] and clicked["isolated_window"]
        assert json.loads(log.read_text().splitlines()[0]) == ["move", -140, 20]
    else:
        assert result["verification"] == "unavailable" and "frame_ref" not in result and "images" not in result
        assert "screen" not in get_vision_buffer().sources
        assert not list(state.parent.rglob("*.jpg"))


async def test_framed_drag_maps_both_endpoints_and_verification_returns_new_frame(framed_worker):
    log, _, _ = framed_worker
    frame = json.loads(await tools.vision_look())
    assert "400x240" in frame["text"]
    receipt = json.loads(await tools.desktop_act("drag", x=0, y=0, x2=398, y2=238,
                                                frame_ref=frame["frame_ref"], verify="on"))
    assert receipt["ok"] and receipt["verification"] == "captured"
    assert receipt["frame_ref"] != frame["frame_ref"] and "400x240" in receipt["text"]
    moves = [entry for line in log.read_text().splitlines() if (entry := json.loads(line))[0] == "move"]
    assert moves[0] == ["move", -200, -20]
    assert moves[-1] == ["move", -1, 99]
    scroll = await executor.execute("desktop.scroll", {"frame_ref": receipt["frame_ref"], "x": 200, "y": 120, "amount": 1})
    assert scroll["ok"]
    notch = 120 if sys.platform == "win32" else 1
    assert [json.loads(s) for s in log.read_text().splitlines()[-2:]] == [["move", -100, 40], ["scroll", notch]]


async def test_region_round_trip_uses_original_monitor_and_both_offsets(framed_worker):
    log, display, _ = framed_worker
    region = [80, 40, 160, 64]
    frame = json.loads(await tools.vision_look(monitor=2, region=region))
    assert frame["monitor_count"] == 2 and frame["image_size"] == [160, 64] and frame["full_size"] == [400, 240]
    display["monitor"] = 1
    receipt = json.loads(await tools.desktop_act("drag", x=0, y=1, x2=159, y2=63, frame_ref=frame["frame_ref"]))
    assert receipt["monitor"] == 2 and receipt["region"] == region and receipt["verification"] == "captured"
    assert receipt["images"] == frame["images"] and not receipt["changed_since_last"]
    moves = [entry for line in log.read_text().splitlines() if (entry := json.loads(line))[0] == "move"]
    assert moves[0] == ["move", -160, 0] and moves[-1] == ["move", -81, 31]
    bad = json.loads(await tools.desktop_act("click", x=160, y=63, frame_ref=receipt["frame_ref"]))
    assert bad["input_outcome"] == "not_started"


async def test_foreground_clip_and_changed_window_reject_key_and_click(framed_worker):
    log, display, state = framed_worker
    assert "images" not in json.loads(await tools.vision_look(active_window=True))
    display["window"] = [20, 55, -205, -10, 105, 90]
    state.write_text(json.dumps(display))
    frame = json.loads(await tools.vision_look(monitor=2, active_window=True))
    assert frame["window_bound"] and frame["region"] == [0, 20, 200, 180]
    assert "55" not in frame["text"]
    for action, index in (("key", 1), ("click", 2)):
        display["window"][index] += 1
        state.write_text(json.dumps(display))
        receipt = json.loads(await tools.desktop_act(action, keys="enter", frame_ref=frame["frame_ref"]))
        assert "前台窗口" in receipt["error"] and receipt["input_outcome"] == "not_started"
        display["window"][index] -= 1
    assert not log.exists()


async def test_focus_change_while_typing_preserves_partial_receipt(framed_worker):
    log, display, state = framed_worker
    display["window"] = [20, 55, -200, -10, 105, 90]
    state.write_text(json.dumps(display))
    ref = json.loads(await tools.vision_look())["frame_ref"]
    task = asyncio.create_task(tools.desktop_act("type", text="private content", interval=.12, frame_ref=ref))
    await until(lambda: log.exists() and log.stat().st_size)
    display["window"][0] += 1
    state.write_text(json.dumps(display))
    receipt = json.loads(await task)
    assert receipt["cause"] == "state" and receipt["input_outcome"] == "partial"
    assert 0 < receipt["completed"] < receipt["total"] and receipt["input_released"]
    assert receipt["completed"] == len(log.read_text().splitlines())
    assert "private" not in str(executor.history(1))


async def test_invalid_region_does_not_return_larger_image(framed_worker):
    for region in ([-1, 0, 5, 5], [0, 0, 401, 20], [1, 1, 0, 1], [False, 1, 3, 5], [4, 5]):
        result = json.loads(await tools.vision_look(region=region))
        assert result["cause"] == "param" and "images" not in result
    assert json.loads(await tools.vision_look(region=[1, 1, 3, 4], active_window=True))["cause"] == "param"


async def test_polling_preserves_static_target_and_invalidates_modified_file(framed_worker):
    from agent.vision.buffer import get_vision_buffer
    from agent.vision.framework import get_source
    log, display, state = framed_worker
    first = json.loads(await tools.vision_look())
    source = get_source("screen")
    buffer = get_vision_buffer()
    initial = buffer.sources["screen"].latest
    for _ in range(4):
        current, changed = await buffer.ingest_capture("screen", await source.capture(), sampled=True)
        assert not changed and current.frame_ref == first["frame_ref"] and current.path == first["path"]
    assert current.captured_at >= initial.captured_at and len(buffer.sources["screen"].recent) == 1
    Path(first["path"]).write_bytes(b"replacement")
    denied = json.loads(await tools.desktop_act("key", keys="enter", frame_ref=first["frame_ref"]))
    assert denied["status"] == "not_started" and not log.exists()
    second = json.loads(await tools.vision_look())
    assert second["path"] != first["path"]
    Path(second["path"]).unlink()
    assert Path(json.loads(await tools.vision_look())["path"]).is_file()
    display["color"] = 255
    state.write_text(json.dumps(display))
    assert json.loads(await tools.vision_look())["changed_since_last"]


async def test_old_frame_and_denied_verify_are_distinct_outcomes(framed_worker, monkeypatch):
    from agent.vision.buffer import get_vision_buffer
    log, _, _ = framed_worker
    ref = json.loads(await tools.vision_look())["frame_ref"]
    get_vision_buffer().screen_capture_for(ref).captured_at -= 700
    assert json.loads(await tools.desktop_act("key", keys="enter", frame_ref=ref))["status"] == "not_started"
    assert not log.exists()
    capture = AsyncMock()
    monkeypatch.setattr(tools, "vision_look", capture)
    monkeypatch.setattr(tools, "check_tool_permission", AsyncMock(return_value={"allowed": False, "reason": "disabled"}))
    result = json.loads(await tools.desktop_act("key", keys="enter", verify="on"))
    assert result["ok"] and result["verification"] == "denied" and result["input_outcome"] == "completed"
    capture.assert_not_called()


@pytest.mark.parametrize("change", ["unplug", "scale", "dpi_only", "out_of_bounds", "gap"])
async def test_invalid_frame_never_emits_input(framed_worker, change):
    log, display, state = framed_worker
    if change == "gap":
        display.update(monitor=0, size=[520, 220])
        state.write_text(json.dumps(display))
    ref = json.loads(await tools.vision_look())["frame_ref"]
    if change == "unplug":
        display["monitors"].pop()
    if change == "scale":
        display["size"] = [200, 120]
    if change == "dpi_only":
        display["monitors"][2]["scale_percent"] = 150
    state.write_text(json.dumps(display))
    x, y = (30, 200) if change == "gap" else (200, 120)
    receipt = await executor.execute("desktop.drag", {"frame_ref": ref, "x": x, "y": y,
                                                      "x2": 400 if change == "out_of_bounds" else x, "y2": y})
    assert not receipt["ok"] and receipt["input_outcome"] == "not_started"
    assert receipt["completed"] == 0 and not log.exists()


async def test_disabled_screen_source_rejects_earlier_frame(framed_worker, monkeypatch):
    from agent.vision import framework as vision_framework
    log, _, _ = framed_worker
    ref = json.loads(await tools.vision_look())["frame_ref"]
    monkeypatch.setattr(vision_framework, "is_enabled", lambda _: False)
    receipt = await executor.execute("desktop.click", {"frame_ref": ref})
    assert receipt["input_outcome"] == "not_started" and not log.exists()


async def test_expired_frame_and_legacy_absolute_keyboard_paths(framed_worker):
    log, _, _ = framed_worker
    ref = json.loads(await tools.vision_look())["frame_ref"]
    for _ in range(2):
        await tools.vision_look()
    denied = await executor.execute("desktop.click", {"frame_ref": ref, "_screen_frame": {}})
    assert denied["status"] == "not_started" and not log.exists()
    assert (await executor.execute("desktop.click", {"x": -50, "y": 21, "_screen_frame": {}}))["ok"]
    assert json.loads(log.read_text().splitlines()[0]) == ["move", -50, 21]
    assert (await executor.execute("desktop.key", {"keys": "enter", "frame_ref": ref}))["status"] == "not_started"
    assert (await executor.execute("desktop.key", {"keys": "enter"}))["ok"]


async def test_voice_and_screen_context_drive_tools_then_refresh(framed_worker, monkeypatch):
    """同一轮上下文能直接定位未读录音和副屏，下一轮看见操作回执和变化。"""
    from agent.audio.context import AudioStatusProvider
    from agent.audio.store import get_audio_store
    from agent.audio.tools import segment_context
    from agent.context.providers import collect_provider_messages
    from agent.vision.buffer import get_vision_buffer
    from agent.vision.context import VisionProvider
    from agent.vision.framework import get_source
    from core.context_provider import ContextProviderRegistry, ProviderMeta
    from entities.operation.context import OperationProvider

    log, _, _ = framed_worker
    providers = {"audio_status": AudioStatusProvider(), "vision": VisionProvider(), "operation": OperationProvider()}
    monkeypatch.setattr(ContextProviderRegistry, "_providers", {
        name: ProviderMeta(name=name, instance=provider) for name, provider in providers.items()
    })
    store = get_audio_store()
    sid = await store.add_segment(transcript="检查项目", end_ms=900)
    screen = get_source("screen")
    frame = await screen.capture()
    await get_vision_buffer().ingest_capture("screen", frame)
    messages = await collect_provider_messages(None, "test")
    assert messages and all(m["_layer"] == "provider" for m in messages)
    text = "\n".join(m["content"] for m in messages)
    assert "检查项目" not in text and f"segment_id={sid}" in text
    assert json.loads(await segment_context(sid))["segment"]["transcript"] == "检查项目"
    ref = re.search(r"frame_ref=([a-f0-9]+)", text)
    assert ref is not None
    receipt = json.loads(await tools.desktop_act("click", x=140, y=60, frame_ref=ref[1], verify="on"))
    assert receipt["verification"] == "captured" and receipt["frame_ref"] != ref[1]
    assert json.loads(log.read_text().splitlines()[0]) == ["move", -130, 10]
    await store.mark_read([sid])
    refreshed = await collect_provider_messages(None, "test")
    after = "\n".join(m["content"] for m in refreshed)
    assert f"segment_id={sid}" not in after and "desktop.click" in after and "primary=" in after


@pytest.mark.parametrize(("platform", "key"), [("darwin", "command"), ("win32", "ctrl"), ("linux", "ctrl")])
def test_primary_modifier_and_unsupported_keys(platform, key, monkeypatch):
    from types import SimpleNamespace

    from entities.operation import desktop_actions

    monkeypatch.setattr(desktop_actions, "sys", SimpleNamespace(platform=platform))
    events = []
    backend = SimpleNamespace(isValidKey=lambda k: k in {"s", "ctrl", "command"},
                              keyDown=events.append, keyUp=lambda k: events.append("-" + k))
    engine = DesktopActions(backend, threading.Event(), lambda _: None)
    engine.run("hotkey", {"keys": "primary+s"})
    assert events == [key, "s", "-s", "-" + key]
    events.clear()
    with pytest.raises(ValueError):
        engine.run("hotkey", {"keys": "primary+invalid"})
    assert not events
    engine.run("hotkey", {"keys": "ctrl+s"})
    assert events[0] == "ctrl"


async def test_disconnected_monitor_never_falls_back_to_primary(framed_worker):
    log, display, state = framed_worker
    display["monitor"] = 3
    state.write_text(json.dumps(display))
    result = json.loads(await tools.vision_look())
    assert result["cause"] == "config" and "screen_monitor" in result["error"] and "frame_ref" not in result
    assert not log.exists()


async def until(predicate, timeout=5):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(.01)


async def test_cancel_waits_for_process_and_preserves_partial_history(isolated_worker):
    controller, log = isolated_worker
    task = asyncio.create_task(executor.execute("desktop.type", {"text": "abcdefghij", "interval": .1}))
    await until(lambda: controller.active and controller.active.progress["completed"] >= 2)
    pid = controller.active.progress["pid"]
    task.cancel()
    await asyncio.sleep(.01)
    task.cancel()
    with pytest.raises(ToolCancelled) as caught:
        await task
    receipt = json.loads(caught.value.result)
    assert receipt["status"] == "cancelled"
    assert 1 <= receipt["completed"] < receipt["total"] == 10
    assert receipt["process_stopped"] and receipt["input_released"]
    assert executor.history(1)[0]["receipt"]["completed"] == receipt["completed"]
    import psutil
    assert not psutil.pid_exists(pid)
    before = log.read_text()
    await asyncio.sleep(.15)
    assert log.read_text() == before
    assert controller.active is None


async def test_stop_during_creation_never_dispatches_input(isolated_worker, monkeypatch):
    from contextlib import asynccontextmanager
    controller, log = isolated_worker
    created, release = asyncio.Event(), asyncio.Event()
    original = desktop_process.managed_process

    @asynccontextmanager
    async def delayed(*args, **kwargs):
        async with original(*args, **kwargs) as process:
            created.set()
            await release.wait()
            yield process

    monkeypatch.setattr(desktop_process, "managed_process", delayed)
    task = asyncio.create_task(controller.run("type", {"text": "never"}))
    await asyncio.wait_for(created.wait(), 3)
    task.cancel()
    await until(lambda: controller.active.stop.is_set())
    release.set()
    with pytest.raises(ToolCancelled) as caught:
        await task
    receipt = json.loads(caught.value.result)
    assert receipt["input_outcome"] == "not_started" and receipt["completed"] == 0
    assert not log.exists()


async def test_hung_worker_tree_is_killed_and_not_reported_as_complete(isolated_worker):
    import psutil

    controller, log = isolated_worker
    task = asyncio.create_task(controller.run("type", {"text": "!abcd"}))
    await until(lambda: log.exists() and '"child"' in log.read_text())
    pid = controller.active.progress["pid"]
    child_pid = next(json.loads(line)[1] for line in log.read_text().splitlines() if '"child"' in line)
    child = psutil.Process(child_pid)
    task.cancel()
    with pytest.raises(ToolCancelled) as caught:
        await asyncio.wait_for(task, 5)
    receipt = json.loads(caught.value.result)
    assert receipt["input_outcome"] == "unknown"
    assert receipt["completed"] == 0 and not receipt["ok"]
    assert not receipt["input_released"] and controller.human
    assert not psutil.pid_exists(pid)
    # 进程组关闭后，系统可能在两次状态读取之间释放子进程。
    with suppress(psutil.NoSuchProcess):
        await until(lambda: not child.is_running() or child.status() == psutil.STATUS_ZOMBIE, timeout=2)


async def test_exclusive_lease_covers_screen_verification(isolated_worker):
    controller, _ = isolated_worker
    entered, finish = asyncio.Event(), asyncio.Event()

    async def observer(receipt, original):
        entered.set()
        await finish.wait()
        return {**receipt, "verification": "captured"}

    first = asyncio.create_task(controller.run("key", {"keys": "enter"}, observer))
    await asyncio.wait_for(entered.wait(), 3)
    rejected = await controller.run("key", {"keys": "enter"})
    assert rejected["status"] == "not_started"
    result = await controller.control("takeover", controller.revision)
    assert result["ok"] and result["control"]["state"] == "human"
    receipt = await first
    assert receipt["status"] == "cancelled" and receipt["verification"] == "cancelled"
    assert receipt["input_outcome"] == "completed"
    assert (await controller.run("key", {"keys": "enter"}))["status"] == "not_started"
    assert not (await controller.control("release", controller.revision - 1))["ok"]
    assert (await controller.control("release", controller.revision))["ok"]
    assert controller.state()["state"] == "idle"


async def test_sdk_signal_drives_same_worker_and_old_signal_stays_cancelled(isolated_worker, framed_worker, controls):
    controller, _ = isolated_worker
    registry = InterruptRegistry()
    with registry.execution("run", "scope"):
        frame = json.loads(await tools.vision_look())["frame_ref"]
        control = json.loads(await tools.desktop_inspect())["controls"][0]["control_ref"]
        assert tools.resolve_screen_frame(frame) is not None
        signal = get_execution_signal()
        assert signal is registry.signal("scope")
        task = asyncio.create_task(controller.run("type", {"text": "abcdef", "interval": .1}))
        await until(lambda: controller.active and controller.active.progress["completed"] >= 1)
        registry.request("scope", "频道请求停止")
        receipt = await task
        assert receipt["status"] == "cancelled" and "频道" in receipt["error"]
    with registry.execution("new", "scope"):
        assert signal.cancelled and not get_execution_signal().cancelled
        assert tools.resolve_screen_frame(frame) is None
        assert (await controller.run("press", {"control_ref": control}))["input_outcome"] == "not_started"


async def test_shutdown_closes_entry_and_reaps_active_work(isolated_worker):
    controller, _ = isolated_worker
    running = asyncio.create_task(controller.run("type", {"text": "abcdef", "interval": .1}))
    await until(lambda: controller.active and controller.active.progress["completed"] >= 1)
    await controller.close()
    assert (await running)["status"] == "cancelled"
    assert (await controller.run("key", {"keys": "enter"}))["status"] == "not_started"


async def test_timeout_preserves_progress_and_releases_inputs(isolated_worker, monkeypatch):
    controller, _ = isolated_worker
    monkeypatch.setattr(desktop, "get_config_int", lambda *_: 1)
    loop = asyncio.get_running_loop()
    call_later = loop.call_later
    expire = []

    def schedule(delay, callback, *args, **kwargs):
        if controller.active and callback == controller.active.cancel:
            assert delay == 1
            expire.append(lambda: callback(*args))
            delay = 60
        return call_later(delay, callback, *args, **kwargs)

    monkeypatch.setattr(loop, "call_later", schedule)
    task = asyncio.create_task(controller.run("type", {"text": "abcdefghijklmnopqrstuvwxyz", "interval": .1}))
    try:
        await until(lambda: controller.active and controller.active.progress["completed"] >= 1)
        assert len(expire) == 1
        expire[0]()
        receipt = await task
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert receipt["status"] == "cancelled" and receipt["cause"] == "timeout"
    assert 0 < receipt["completed"] < receipt["total"]
    assert receipt["process_stopped"] and receipt["input_released"]


@pytest.mark.parametrize("interrupt", ["cancel", "timeout"])
async def test_entity_registry_preserves_cleanup_receipt(isolated_worker, interrupt):
    from core.entity import EntityRegistry
    controller, _ = isolated_worker

    async def invoke():
        return json.dumps(await controller.run("type", {"text": "abcdefghijklmnop", "interval": .1}))

    name = "test_owned_desktop_receipt"
    EntityRegistry.register_tool(name=name, func=invoke, description="test", group="test", params=[])
    task = asyncio.create_task(EntityRegistry.execute_tool(name, timeout=.6 if interrupt == "timeout" else 10))
    await until(lambda: controller.active and controller.active.progress["completed"] >= 1)
    if interrupt == "cancel":
        task.cancel()
        with pytest.raises(ToolCancelled) as caught:
            await task
        receipt = json.loads(caught.value.result)
    else:
        receipt = json.loads(await task)
    assert receipt["status"] == "cancelled"
    assert receipt["process_stopped"] and receipt["input_released"]
    assert 0 < receipt["completed"] < receipt["total"]


@pytest.mark.parametrize("held", [[], ["ctrl"]])
async def test_unconfirmed_input_release_holds_user_control(isolated_worker, controls, monkeypatch, held):
    controller, log = isolated_worker
    ref = json.loads(await tools.desktop_inspect())["controls"][0]["control_ref"]

    async def failed(action, params, *, update, **kwargs):
        if action == "release":
            assert held and params == {"held_keys": held, "held_buttons": []}
        else:
            update({"held_keys": held})
        return {"status": "unknown", "input_released": False}

    worker = AsyncMock(side_effect=failed)
    monkeypatch.setattr(desktop, "run_worker", worker)
    receipt = await controller.run("key", {"keys": "enter"})
    assert not receipt["input_released"] and not receipt["ok"]
    assert controller.state()["state"] == "human"
    assert (await controller.run("key", {"keys": "enter"}))["status"] == "not_started"
    assert worker.await_count == (2 if held else 1)
    await controller.control("release", controller.revision)
    assert (await controller.run("press", {"control_ref": ref}))["input_outcome"] == "not_started"
    assert not log.exists()


async def test_native_text_release_failure_reaches_controller(isolated_worker, tmp_path):
    controller, log = isolated_worker
    with (tmp_path / "desktop_platform.py").open("a", encoding="utf-8") as platform:
        platform.write("""
def text_writer(text, resources):
    from desktop_native.text import InputReleaseError
    def write(chunk):
        raise InputReleaseError("unconfirmed")
    return write
""")
    receipt = await controller.run("type", {"text": "中文"})
    assert receipt["status"] == "failed" and receipt["input_outcome"] == "unknown"
    assert not receipt["input_released"] and controller.human and not log.exists()


async def test_real_worker_probe_and_capture_failure_are_explicit(isolated_worker, monkeypatch):
    controller, log = isolated_worker
    assert (await controller.probe())["screen"] == [1920, 1080]
    monkeypatch.setattr(tools, "vision_look", AsyncMock(return_value='{"error":"unavailable"}'))
    result = await tools.desktop_act("key", keys="enter", verify="on")
    assert json.loads(result)["verification"] == "unavailable"
    assert executor.history(1)[0]["receipt"]["verification"] == "unavailable"
    assert '"up", "enter"' in log.read_text()


def test_cancelled_hotkey_releases_only_owned_inputs():
    from types import SimpleNamespace
    stop = threading.Event()
    released = []
    backend = SimpleNamespace(isValidKey=lambda k: k in ["ctrl", "s"], keyDown=lambda _: stop.set(),
                              keyUp=released.append, FAILSAFE=True)
    engine = DesktopActions(backend, stop, lambda _: None)
    with pytest.raises(ActionStopped):
        try:
            engine.run("hotkey", {"keys": "ctrl+s"})
        finally:
            engine.release()
    assert released == ["ctrl"]
    assert not engine.keys and backend.FAILSAFE


def test_release_continues_after_one_key_fails() -> None:
    from types import SimpleNamespace

    released: list[str] = []

    def key_up(key: str) -> None:
        released.append(key)
        if key == "s":
            raise OSError("failed")

    backend = SimpleNamespace(keyUp=key_up, FAILSAFE=True)
    engine = DesktopActions(backend, threading.Event(), lambda _: None)
    engine.keys = ["ctrl", "shift", "s"]
    with pytest.raises(OSError):
        engine.release()
    assert released == ["s", "shift", "ctrl"] and engine.keys == ["s"]
    assert backend.FAILSAFE


@pytest.mark.parametrize("kind,flag", [("keyboard", 0x10), ("mouse", 1)])
def test_physical_input_does_not_confuse_automation(kind, flag):
    assert physical_input(kind, 0)
    assert not physical_input(kind, flag)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows 原生接管钩子")
def test_native_monitor_installs_and_unhooks_without_sending_input():
    monitor = InputMonitor(threading.Event())
    try:
        monitor.start()
        assert monitor.ready.is_set() and not monitor.error
    finally:
        monitor.close()
    assert not monitor.thread.is_alive()
