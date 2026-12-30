"""隔离桌面输入到独立文件后端，保留受管进程与协议。"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from entities.operation import desktop, desktop_process, executor, framework, tools


@pytest.fixture
def isolated_worker(tmp_path, monkeypatch):
    for name in ("desktop_worker.py", "desktop_actions.py", "desktop_takeover.py"):
        shutil.copy(Path(desktop.__file__).with_name(name), tmp_path / name)
    (tmp_path / "desktop_native").mkdir()
    for name in ("__init__.py", "controls.py", "text.py"):
        shutil.copy(Path(desktop.__file__).parent / "desktop_native" / name, tmp_path / "desktop_native" / name)
    (tmp_path / "desktop_platform.py").write_text('''
import json
from pathlib import Path
def require_input_access(): pass
def text_writer(text, resources): return None
def control_backend(resources):
    from fake_controls import Backend
    return Backend()
def window_anchor():
    state = Path(__file__).with_name("display.json")
    return json.loads(state.read_text()).get("window") if state.exists() else None
''', encoding="utf-8")
    log = tmp_path / "inputs.jsonl"
    (tmp_path / "pyautogui.py").write_text('''
import json, time, os, subprocess, sys
from pathlib import Path
FAILSAFE = True
KEYBOARD_KEYS = ["ctrl", "shift", "enter", "a", "s"]
def isValidKey(key): return key in KEYBOARD_KEYS
def failSafeCheck(): pass
PAUSE = 0
def record(action, *args):
    with Path(__file__).with_name("inputs.jsonl").open("a") as f:
        f.write(json.dumps([action, *args]) + "\\n")
def size(): return (1920, 1080)
_position = (100, 100)
def position(): return _position
def moveTo(x, y):
    global _position
    _position = x, y
    record("move", x, y)
    path = Path(__file__).with_name("display.json")
    if path.exists():
        state = json.loads(path.read_text())
        if state.get("disconnect_on_move"):
            state["monitors"].pop()
            path.write_text(json.dumps(state))
def dragTo(x, y, *, button, mouseDownUp):
    assert not mouseDownUp
    moveTo(x, y)
def keyDown(key): record("down", key)
def keyUp(key): record("up", key)
def mouseDown(button): record("down", button)
def mouseUp(button): record("up", button)
def scroll(n, x, y): record("scroll", n)
def write(char):
    record("write", char)
    if char == "!":
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        record("child", child.pid)
        time.sleep(60)
    time.sleep(.04)
''', encoding="utf-8")
    monkeypatch.setattr(desktop_process, "WORKER", tmp_path / "desktop_worker.py")
    monkeypatch.setattr(desktop, "get_config_bool", lambda key, default: False if key == "operation_user_takeover" else default)
    monkeypatch.setattr(desktop, "runtime_ready", lambda: True)
    monkeypatch.setattr(tools.EntityRegistry, "get_active_tools", AsyncMock(return_value=["vision_look"]))
    monkeypatch.setattr(tools, "check_tool_permission", AsyncMock(return_value={"allowed": True}))
    controller = desktop.DesktopController()
    monkeypatch.setattr(desktop, "_controller", controller)
    monkeypatch.setattr(framework, "_store_path", lambda: tmp_path / "operations.json")
    executor._history.clear()
    return controller, log


@pytest.fixture
def controls(isolated_worker, tmp_path):
    (tmp_path / "fake_controls.py").write_text('''
import json
from pathlib import Path
from desktop_native.controls import Control

class Backend:
    name = "test"
    root = None
    path = Path(__file__).with_name("controls.json")

    def __init__(self):
        self.data = json.loads(self.path.read_text(encoding="utf8"))
        self.anchor = [self.data["window"]]

    def current(self): return True
    def matches_window(self, anchor): return self.anchor[0] == anchor[0]
    def children(self, node, limit):
        if node is self.root:
            yield from self.data["items"][:limit]
    def describe(self, node):
        if node is None: return Control()
        if node["role"] == "secret": return None
        def execute():
            self.data["pressed"] = node["id"]
            if "checked" in node and not self.data.get("ignore"):
                node["checked"] = not node["checked"]
            self.path.write_text(json.dumps(self.data))
            return True
        def focus():
            if not self.data.get("ignore"):
                self.data["focused"] = node["id"]
            self.path.write_text(json.dumps(self.data))
            return True
        edit = node["role"] == "edit"
        return Control(node["role"],node["name"],str(node["id"]),self.data.get("focused")==node["id"],
                       edit, None if edit else execute,focus,node.get("checked"),node.get("bounds"))
''', encoding="utf8")
    state = tmp_path / "controls.json"
    state.write_text(json.dumps({"window": 9, "items": [
        {"id": 1, "role": "button", "name": "确认"},
        {"id": 2, "role": "edit", "name": "搜索"},
        {"id": 4, "role": "secret", "name": "protected"},
        {"id": 3, "role": "button", "name": "确认"},
    ]}))
    return state, isolated_worker[1]


@pytest.fixture
def readback_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """只让模拟屏幕按回看等待推进时间，保留真实进程、事件循环和桌面操作的超时。"""
    import threading
    from types import SimpleNamespace

    from entities.screen import capture

    elapsed = 0.0

    class SampleEvent(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            nonlocal elapsed
            assert timeout is not None and timeout > 0
            if not self.is_set():
                elapsed += timeout
            return self.is_set()

    monkeypatch.setattr(capture, "time", SimpleNamespace(time=capture.time.time, monotonic=lambda: elapsed))
    monkeypatch.setattr(capture, "threading", SimpleNamespace(Event=SampleEvent))


@pytest.fixture
def framed_worker(isolated_worker, tmp_path, monkeypatch):
    import runpy
    from types import SimpleNamespace

    import mss

    from agent.vision import buffer as vision_buffer
    from agent.vision import framework as vision_framework
    from core.desktop_window import WindowGeometry
    from core.path import ConfigPaths
    from entities.screen import capture, source

    display = {
        "monitors": [
            {"left": -200, "top": -20, "width": 520, "height": 220},
            {"left": 0, "top": 0, "width": 320, "height": 200, "scale_percent": 100},
            {"left": -200, "top": -20, "width": 200, "height": 120, "scale_percent": 200},
        ],
        "monitor": 2, "size": [400, 240],
    }
    state = tmp_path / "display.json"
    state.write_text(json.dumps(display))
    module = tmp_path / "mss.py"
    module.write_text('''
import json
from pathlib import Path
from types import SimpleNamespace
class MSS:
    colors = None
    def __enter__(self):
        self.display = json.loads(Path(__file__).with_name("display.json").read_text())
        self.monitors = self.display["monitors"]
        if __name__ == "mss" and MSS.colors is None:
            MSS.colors = self.display.get("sequence", [])
        return self
    def __exit__(self, *args): pass
    def grab(self, bounds):
        if self.display.get("private"): raise AssertionError("unexpected display capture")
        w, h = self.display["size"]
        area = self.display.get("trace_areas")
        if area:
            with Path(area).open("a") as out:
                out.write(json.dumps([bounds[k] for k in ("left", "top", "width", "height")]) + "\\n")
        monitor = self.monitors[self.display["monitor"]]
        left = top = 0
        if bounds not in self.monitors:
            left, top = bounds["left"] - monitor["left"], bounds["top"] - monitor["top"]
            w, h = bounds["width"], bounds["height"]
        sequence = self.display.get("sequence", []) if MSS.colors is None else MSS.colors
        color = sequence.pop(0) if sequence else self.display.get("color", 0)
        pixels = bytearray([color, 0, 0, 0]) * (w*h)
        for x, y, width, height in self.display.get("patches", []):
            x0, x1 = max(0, x-left), min(w, x-left+width)
            if x1 <= x0: continue
            for row in range(max(0, y-top), min(h, y-top+height)):
                start = 4 * (row*w + x0)
                pixels[start:start+(x1-x0)*4] = bytes([0, 192, 255, 0]) * (x1-x0)
        return SimpleNamespace(size=(w, h), raw=pixels)
if __name__ == "mss":
    import core.window_capture as native
    def get_window(window):
        return SimpleNamespace(size=(window.width,window.height),raw=bytearray([44,66,88,0])*(window.width*window.height))
    native.capture_window = get_window
    native.point_in_window = lambda window,x,y: not json.loads(Path(__file__).with_name("display.json").read_text()).get("obscured")
''', encoding="utf-8")
    monkeypatch.setattr(mss, "MSS", runpy.run_path(str(module))["MSS"])
    monkeypatch.setattr(vision_buffer, "_buffer", vision_buffer.VisionBuffer(ring_size=2))

    monkeypatch.setattr(ConfigPaths, "UPLOAD_DIR", tmp_path / "screens")
    monkeypatch.setattr(capture, "_require_screen_access", lambda: None)
    monkeypatch.setattr(capture, "capture_window", lambda win: SimpleNamespace(
        size=(win.width, win.height), raw=bytearray([44, 66, 88, 0]) * (win.width * win.height)))
    monkeypatch.setattr(capture, "active_window",
                        lambda: WindowGeometry(*display["window"]) if display.get("window") else None)
    monkeypatch.setattr(source, "get_config_int", lambda *_: display["monitor"])
    monkeypatch.setitem(vision_framework._SOURCES, "screen", source.ScreenSource())
    return isolated_worker[1], display, state
