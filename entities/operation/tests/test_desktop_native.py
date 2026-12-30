"""系统控件观察、引用核验与 Unicode 输入协议。"""

from __future__ import annotations

import ctypes
import json
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from entities.operation import desktop, executor, tools
from entities.operation.desktop_actions import ActionStopped, DesktopActions, text_chunks
from entities.operation.desktop_native import text
from entities.operation.desktop_native.controls import Control, TargetChanged, inspect_controls, resolve
from entities.operation.desktop_native.linux import Linux
from entities.operation.desktop_native.macos import MacOS
from entities.operation.desktop_native.windows import Windows
from entities.operation.desktop_takeover import InputMonitor


async def test_control_actions_use_native_reference_and_do_not_store_text(controls):
    state, log = controls
    body = await tools.desktop_inspect()
    snapshot = json.loads(body)
    assert snapshot["ok"] and len(snapshot["controls"]) == 3
    assert "protected" not in body and "_target" not in body and "fingerprint" not in body
    first, edit, second = (c["control_ref"] for c in snapshot["controls"])
    assert second != first
    result = json.loads(await tools.desktop_act("press", control_ref=second, verify="off"))
    assert result["ok"] and result["completed"] == 1 and json.loads(state.read_text())["pressed"] == 3
    failed = json.loads(await tools.desktop_act("type", text="skip", control_ref=edit))
    assert failed["input_outcome"] == "not_started" and not log.exists()
    focused = json.loads(await tools.desktop_act("focus", control_ref=edit, verify="off"))
    assert focused["ok"] and focused["effect"] == "confirmed" and focused["evidence"] == "focus"
    result = json.loads(await tools.desktop_act("type", text="xyz", control_ref=edit, verify="off"))
    assert result["ok"] and result["completed"] == 3 and "xyz" not in str(executor.history(1))
    assert "".join(json.loads(line)[1] for line in log.read_text().splitlines()) == "xyz"


@pytest.mark.parametrize("mode", ["toggle", "stale", "ignored"])
async def test_toggle_must_match_before_and_after_native_action(controls, mode):
    state, log = controls
    data = json.loads(state.read_text())
    data["items"][0]["checked"] = False
    data["ignore"] = mode == "ignored"
    state.write_text(json.dumps(data))
    row = json.loads(await tools.desktop_inspect())["controls"][0]
    assert row["checked"] is False
    if mode == "stale":
        data["items"][0]["checked"] = True
        state.write_text(json.dumps(data))
    result = json.loads(await tools.desktop_act("press", control_ref=row["control_ref"], verify="off"))
    after = json.loads(state.read_text())
    assert not log.exists()
    if mode == "stale":
        assert result["input_outcome"] == "not_started" and "pressed" not in after
    else:
        assert result["input_outcome"] == "completed" and result["evidence"] == "toggle"
        assert result["effect"] == ("confirmed" if mode == "toggle" else "unchanged")
        assert after["items"][0]["checked"] == (mode == "toggle")
        if mode == "ignored":
            assert result["outcome"] == "incomplete" and not result["retryable"]


@pytest.mark.parametrize("change", ["same_name", "window", "role", "foreign", "takeover", "expiry"])
async def test_invalid_or_stale_controls_emit_no_input(controls, monkeypatch, change):
    state, log = controls
    snap = json.loads(await tools.desktop_inspect(query="确认", limit=1))
    assert snap["truncated"] and len(snap["controls"]) == 1
    ref = snap["controls"][0]["control_ref"]
    data = json.loads(state.read_text())
    controller = desktop.get_controller()
    if change == "same_name":
        data["items"].reverse()
    if change == "window":
        data["window"] += 1
    if change == "role":
        data["items"][0]["role"] = "link"
    if change == "foreign":
        monkeypatch.setattr(desktop, "request_trace", lambda: {"scope": "other"})
    if change == "takeover":
        await controller.control("takeover", controller.revision)
        await controller.control("release", controller.revision)
    if change == "expiry":
        controller._targets._items[ref][1]["expires"] = 0
    state.write_text(json.dumps(data))
    denied = await controller.run("press", {"control_ref": ref, "_control": {"window": [9]}})
    assert denied["input_outcome"] == "not_started" and not denied["ok"]
    assert not log.exists() and "pressed" not in json.loads(state.read_text())


async def test_control_ref_cannot_turn_into_absolute_click_or_another_frame(controls):
    state, log = controls
    ref = json.loads(await tools.desktop_inspect())["controls"][0]["control_ref"]
    for action, params in (("click", {"control_ref": ref}), ("press", {}),
                           ("focus", {"control_ref": ref, "frame_ref": "fake"})):
        receipt = json.loads(await tools.desktop_act(action, **params))
        assert receipt["input_outcome"] == "not_started"
    assert "pressed" not in json.loads(state.read_text()) and not log.exists()
    assert json.loads(await tools.desktop_inspect(limit=25))["cause"] == "param"


def test_platform_password_fields_do_not_request_values_or_names():
    node = SimpleNamespace(IsPassword=True)
    assert Windows.__new__(Windows).describe(node) is None
    mac = MacOS.__new__(MacOS)
    mac._get = lambda item, key: {"AXRole": "AXTextField", "AXSubrole": "AXSecureTextField"}[key]
    assert mac.describe(node) is None
    linux = Linux.__new__(Linux)
    linux.root = ("app", "/root")
    linux.call = lambda *args: {"GetRoleName": "password text"}[args[2]]
    assert linux.describe(("app", "/edit")) is None


def test_atspi_uses_language_independent_action_id():
    linux = Linux.__new__(Linux)
    linux.root = ("app", "/root")
    selected = []

    def call(node, interface, method, signature="", *args):
        if method == "Get":
            return ("i", 2) if args[-1] == "NActions" else ("s", "应用")
        if method == "GetName":
            return ["open-menu", "click"][args[0]]
        if method == "DoAction":
            selected.append(args[0])
            return True
        return {"GetRoleName": "push button", "GetState": [(1 << 25) | (1 << 8)],
                "GetInterfaces": ["org.a11y.atspi.Action"]}[method]

    linux.call = call
    button = linux.describe(("app", "/button"))
    assert button.name == "应用" and button.actions() == ["press"]
    assert button.press() and selected == [1]


def test_unicode_batches_keep_surrogates_whole_and_stop_on_chunk_boundary():
    content = "一" * 15 + "🌱a\n中文\t" + "c" * 100
    parts = list(text_chunks(content, single=False))
    assert "".join(parts) == content and all(len(s.encode("utf-16-le")) <= 32 for s in parts)
    assert "\n" in parts and "\t" in parts and parts[1].startswith("🌱")
    stop = threading.Event()
    engine = DesktopActions(SimpleNamespace(failSafeCheck=lambda: None), stop, lambda _: None)
    engine.write_text = lambda _: stop.set()
    with pytest.raises(ActionStopped):
        engine.run("type", {"text": content})
    assert engine.completed == 15
    with pytest.raises(ValueError):
        engine.run("type", {"text": "abc\x00"})


def test_windows_native_packet_pairs(monkeypatch):
    packets = []

    def send(count, events, size):
        for event in events:
            key = event.data.keyboard
            packets.append((event.kind, key.scan, key.flags))
        return count

    api = SimpleNamespace(SendInput=send)
    monkeypatch.setattr(ctypes, "WinDLL", Mock(return_value=api), raising=False)
    text.windows_writer()("中🌱")
    assert len(packets) == 6
    assert [p[2] for p in packets] == [4, 6] * 3
    assert bytes().join(p[1].to_bytes(2, "little") for p in packets[::2]).decode("utf-16-le") == "中🌱"


@pytest.mark.parametrize("recovered", [False, True])
def test_partial_windows_input_only_releases_the_unpaired_key(monkeypatch, recovered):
    send = Mock(side_effect=[1, int(recovered)])
    monkeypatch.setattr(ctypes, "WinDLL", Mock(return_value=SimpleNamespace(SendInput=send)), raising=False)
    with pytest.raises(PermissionError) as exc:
        text.windows_writer()("中文")
    assert isinstance(exc.value, text.InputReleaseError) is not recovered
    assert [call.args[0] for call in send.call_args_list] == [4, 1]
    release = send.call_args.args[1]._obj.data.keyboard
    assert (release.scan, release.flags) == (ord("中"), 6)


def test_mac_native_string_length_and_key_pair(monkeypatch):
    posted = []
    cg = SimpleNamespace(kCGHIDEventTap=0, CGEventCreateKeyboardEvent=lambda src, code, down: [down],
                         CGEventKeyboardSetUnicodeString=lambda event, size, value: event.extend([size, value]),
                         CGEventPost=lambda _, event: posted.append(event))
    monkeypatch.setitem(sys.modules, "Quartz", cg)
    text.macos_writer()("中🌱")
    assert posted == [[True, 3, "中🌱"], [False, 3, "中🌱"]]
    cg.CGEventPost = Mock(side_effect=[None, OSError()])
    with pytest.raises(text.InputReleaseError):
        text.macos_writer()("中")
    assert cg.CGEventPost.call_count == 2


def test_mac_window_capture_retina_and_occlusion(monkeypatch: pytest.MonkeyPatch) -> None:
    from PIL import Image

    from core import window_capture
    from core.desktop_window import WindowGeometry

    window = WindowGeometry(10, 37, -80, 20, 60, 35)
    size = (120, 70)

    def capture(command: list[str], **kwargs: object) -> None:
        assert command[1:-1] == ["-x", "-o", "-l", "37"] and kwargs["timeout"] == 3
        image = Image.new("RGB", size, "white")
        image.paste("red", (20, 10, 22, 12))
        image.save(Path(command[-1]))

    monkeypatch.setattr(window_capture, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(window_capture, "subprocess", SimpleNamespace(run=capture, DEVNULL=-3))
    shot = window_capture.capture_window(window)
    assert shot.size == (60, 35) and shot.pixel(10, 5) == (255, 0, 0)
    size = (115, 70)
    with pytest.raises(RuntimeError, match="像素比例"):
        window_capture.capture_window(window)

    bounds = {"X": -80, "Y": 20, "Width": 60, "Height": 35}
    layers = [{"kCGWindowNumber": 37, "kCGWindowBounds": bounds}]
    cg = SimpleNamespace(kCGWindowListOptionOnScreenOnly=1, kCGNullWindowID=0,
                         CGWindowListCopyWindowInfo=lambda *_: layers)
    monkeypatch.setitem(sys.modules, "Quartz", cg)
    assert window_capture.point_in_window(window, -70, 25)
    layers.insert(0, {"kCGWindowNumber": 38, "kCGWindowBounds": bounds})
    assert not window_capture.point_in_window(window, -70, 25)


def test_mac_screen_permission_rejection_never_attempts_capture(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import mss

    from entities.screen import capture

    screen = Mock(side_effect=AssertionError("unexpected capture"))
    monkeypatch.setattr(mss, "MSS", screen)
    monkeypatch.setattr(capture, "sys", SimpleNamespace(platform="darwin"))
    api = SimpleNamespace(CGPreflightScreenCaptureAccess=Mock(return_value=False))
    monkeypatch.setattr(ctypes, "CDLL", Mock(return_value=api))
    with pytest.raises(PermissionError, match="屏幕录制"):
        capture._capture_sync(1, tmp_path)
    screen.assert_not_called()
    assert not list(tmp_path.iterdir())


def test_drag_keeps_one_button_pair_and_releases_on_interruption() -> None:
    backend = Mock()
    stop = threading.Event()
    backend.dragTo.side_effect = lambda *a, **kw: stop.set()
    engine = DesktopActions(backend, stop, lambda _: None)
    try:
        with pytest.raises(ActionStopped):
            engine.run("drag", {"x": -80, "y": 20, "x2": -20, "y2": 30, "button": "right"})
    finally:
        engine.release()
    backend.moveTo.assert_called_once_with(-80, 20)
    backend.mouseDown.assert_called_once_with(button="right")
    backend.dragTo.assert_called_once_with(-74, 21, button="right", mouseDownUp=False)
    backend.mouseUp.assert_called_once_with(button="right")
    assert engine.completed == 1 and not engine.buttons


def test_control_rechecks_protected_ancestor_before_descending():
    tree = {0: [1], 1: [2], 2: []}
    nodes = {0: Control(), 1: Control(), 2: Control(role="Button", press=lambda: True)}
    backend = SimpleNamespace(root=0, name="test", anchor=[7], current=lambda: True,
                              describe=nodes.get, children=lambda node, limit: iter(tree[node][:limit]))
    row, = inspect_controls(backend, "", 1, lambda: False)["controls"]
    target = {**row["_target"], "expires": time.time() + 15}
    assert resolve(backend, target, "press") is nodes[2]
    del nodes[1], tree[1]
    with pytest.raises(TargetChanged):
        resolve(backend, target, "press")


@pytest.mark.parametrize(("separator", "key"), [("\r\n", "enter"), ("\t", "tab")])
def test_text_checks_focus_after_single_delimiter(separator, key):
    events = []
    backend = SimpleNamespace(keyDown=events.append, keyUp=lambda k: events.append("-" + k), write=events.append)
    engine = DesktopActions(backend, threading.Event(), lambda _: None)

    def check_focus():
        if key in events:
            raise TargetChanged()

    engine.check_target = check_focus
    with pytest.raises(TargetChanged):
        engine.run("type", {"text": "a" + separator + "b"})
    assert events == ["a", key, "-" + key] and engine.completed == 2 and engine.total == 3


def test_mac_takeover_uses_only_process_identity_and_removes_tap(monkeypatch):
    monitor = InputMonitor(threading.Event())
    cg = Mock(kCGEventTapDisabledByTimeout=-2, kCGEventTapDisabledByUserInput=-1,
              kCGEventSourceUnixProcessID=41, kCGEventTapOptionListenOnly=1)
    for index, name in enumerate(("KeyDown", "FlagsChanged", "LeftMouseDown", "RightMouseDown", "OtherMouseDown",
                                  "MouseMoved", "LeftMouseDragged", "RightMouseDragged", "OtherMouseDragged", "ScrollWheel")):
        setattr(cg, "kCGEvent" + name, index)
    cf = Mock()
    monkeypatch.setitem(sys.modules, "Quartz", cg)
    monkeypatch.setitem(sys.modules, "CoreFoundation", cf)

    def incoming(*args):
        _, _, option, _, observe, _ = cg.CGEventTapCreate.call_args.args
        assert option == 1
        event = object()
        for process_id, expected in ((os.getpid(), False), (0, True)):
            cg.CGEventGetIntegerValueField.return_value = process_id
            assert observe(None, cg.kCGEventKeyDown, event, None) is event
            cg.CGEventGetIntegerValueField.assert_called_with(event, 41)
            assert monitor.taken.is_set() is expected

    cf.CFRunLoopRunInMode.side_effect = incoming
    monitor._listen_mac()
    assert monitor.ready.is_set() and monitor.stop.is_set()
    cf.CFRunLoopRemoveSource.assert_called_once()
    cf.CFMachPortInvalidate.assert_called_once_with(cg.CGEventTapCreate.return_value)


@pytest.mark.skipif(sys.platform != "darwin", reason="仅 macOS 安装和加载原生框架")
def test_native_apple_frameworks_no_input_posted(monkeypatch):
    import CoreFoundation
    import HIServices
    import Quartz

    assert callable(CoreFoundation.CFMachPortCreateRunLoopSource)
    assert callable(Quartz.CGEventTapCreate) and isinstance(Quartz.kCGEventSourceUnixProcessID, int)
    backend = MacOS.__new__(MacOS)
    backend.api = HIServices
    fields = {"AXPosition": HIServices.AXValueCreate(HIServices.kAXValueTypeCGPoint, (-31, 12)),
              "AXSize": HIServices.AXValueCreate(HIServices.kAXValueTypeCGSize, (100, 55))}
    backend._get = lambda node, attr: fields[attr]
    assert backend._bounds(None) == (-31, 12, 100, 55)
    posted = []
    monkeypatch.setattr(Quartz, "CGEventPost", lambda _, event: posted.append(event))
    text.macos_writer()("中🌱")
    assert [Quartz.CGEventGetType(e) for e in posted] == [Quartz.kCGEventKeyDown, Quartz.kCGEventKeyUp]
