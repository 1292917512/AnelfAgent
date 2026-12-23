"""仅允许独立 Xvfb 会话执行的真实抓屏、坐标换算与输入回环。"""

from __future__ import annotations

import asyncio
import json
import os
import sys

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "linux" or os.environ.get("ANELF_TEST_XVFB") != "1",
                                reason="需要专用 Xvfb 测试显示器")


@pytest.fixture(autouse=True)
def owned_display(monkeypatch):
    import psutil

    from entities.operation import desktop

    display_name = os.environ["DISPLAY"]
    assert display_name.startswith(":") and display_name != ":0"
    assert any(p.info["name"] == "Xvfb" and display_name in (p.info["cmdline"] or ())
               for p in psutil.process_iter(["name", "cmdline"]))
    monkeypatch.setattr(desktop, "_controller", desktop.DesktopController())


async def test_xvfb_cropped_click_and_key_reach_owned_window(tmp_path, monkeypatch):
    from Xlib import X, Xatom, display

    from agent.vision import buffer, framework
    from core.desktop_window import active_window
    from core.path import ConfigPaths
    from entities.operation import tools
    from entities.screen.source import ScreenSource

    monkeypatch.setattr(ConfigPaths, "UPLOAD_DIR", tmp_path)
    monkeypatch.setattr(buffer, "_buffer", buffer.VisionBuffer())
    monkeypatch.setitem(framework._SOURCES, "screen", ScreenSource())
    connection = display.Display()
    screen = connection.screen()
    root = screen.root
    window = root.create_window(140, 80, 320, 180, 0, screen.root_depth, X.InputOutput, X.CopyFromParent,
                                background_pixel=screen.white_pixel, event_mask=X.ButtonPressMask | X.KeyPressMask)
    try:
        window.map()
        window.change_property(connection.intern_atom("_NET_WM_PID"), Xatom.CARDINAL, 32, [os.getpid()])
        root.change_property(connection.intern_atom("_NET_ACTIVE_WINDOW"), Xatom.WINDOW, 32, [window.id])
        window.set_input_focus(X.RevertToParent, X.CurrentTime)
        window.warp_pointer(80, 40)
        connection.sync()
        assert active_window().anchor == [os.getpid(), window.id, 140, 80, 320, 180]
        frame = json.loads(await tools.vision_look(active_window=True))
        assert frame["region"] == [140, 80, 320, 180] and frame["window_bound"]
        for action, args in (("click", {"x": 28, "y": 72}), ("key", {"keys": "a"})):
            receipt = json.loads(await tools.desktop_act(action, **args, frame_ref=frame["frame_ref"], verify="off"))
            assert receipt["ok"] and receipt["input_released"], receipt
        connection.sync()
        events = [connection.next_event() for _ in range(connection.pending_events())]
        mouse = next(e for e in events if e.type == X.ButtonPress)
        assert mouse.window.id == window.id and (mouse.event_x, mouse.event_y) == (28, 72)
        key = next(e for e in events if e.type == X.KeyPress)
        assert key.window.id == window.id and connection.keycode_to_keysym(key.detail, 0) == ord("a")
        root.change_property(connection.intern_atom("_NET_ACTIVE_WINDOW"), Xatom.WINDOW, 32, [0])
        connection.sync()
        rejected = json.loads(await tools.desktop_act("key", keys="a", frame_ref=frame["frame_ref"], verify="off"))
        assert rejected["input_outcome"] == "not_started" and rejected["cause"] == "state"
        connection.sync()
        assert not connection.pending_events()
    finally:
        window.destroy()
        connection.close()


async def test_atspi_invokes_owned_gtk_button_and_hides_password(monkeypatch):
    from core.process import managed_process
    from entities.operation import tools

    assert os.environ.get("DBUS_SESSION_BUS_ADDRESS")
    monkeypatch.delenv("NO_AT_BRIDGE", raising=False)
    monkeypatch.setenv("GDK_BACKEND", "x11")
    fixture = """
import gi
gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, GLib, Gtk
window = Gtk.Window()
box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
button = Gtk.Button(label="Anelf 测试")
button.connect("clicked", lambda *_: print("clicked"))
secret = Gtk.Entry(visibility=False)
secret.get_accessible().set_name("private-field")
box.add(button)
box.add(secret)
window.add(box)
window.show_all()
print("shown")
window.get_window().focus(Gdk.CURRENT_TIME)
def ready():
    if not window.is_active():
        return True
    print("active")
    return False
GLib.timeout_add(100, ready)
Gtk.main()
"""
    async with managed_process("/usr/bin/python3", "-u", "-c", fixture, stdout=asyncio.subprocess.PIPE) as proc:
        assert proc.stdout is not None
        # 首次加载 GTK 和启动辅助功能总线不占用窗口激活的时间预算。
        assert await asyncio.wait_for(proc.stdout.readline(), 15) == b"shown\n"
        assert await asyncio.wait_for(proc.stdout.readline(), 5) == b"active\n"
        body = await tools.desktop_inspect()
        snapshot = json.loads(body)
        assert snapshot.get("backend") == "AT-SPI" and "private-field" not in body, snapshot
        button, = [row for row in snapshot["controls"] if row["name"] == "Anelf 测试"]
        assert "press" in button["actions"]
        receipt = json.loads(await tools.desktop_act("press", control_ref=button["control_ref"], verify="off"))
        assert receipt["ok"], receipt
        assert await asyncio.wait_for(proc.stdout.readline(), 3) == b"clicked\n"
