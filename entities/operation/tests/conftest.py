"""隔离桌面输入到独立文件后端，保留受管进程与协议。"""

from __future__ import annotations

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
    for name in ("__init__.py", "controls.py"):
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
    return json.loads(Path(__file__).with_name("display.json").read_text()).get("window")
''', encoding="utf-8")
    log = tmp_path / "inputs.jsonl"
    (tmp_path / "pyautogui.py").write_text('''
import json, time, os, subprocess, sys
from pathlib import Path
FAILSAFE = True
KEYBOARD_KEYS = ["ctrl", "shift", "enter", "a", "s"]
def isValidKey(key): return key in KEYBOARD_KEYS
PAUSE = 0
def record(action, *args):
    with Path(__file__).with_name("inputs.jsonl").open("a") as f:
        f.write(json.dumps([action, *args]) + "\\n")
def size(): return (1920, 1080)
def position(): return (100, 100)
def moveTo(x, y): record("move", x, y)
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
