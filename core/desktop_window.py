"""前台窗口位置与身份的只读快照，不采集窗口标题、键盘输入或进程参数。"""

from __future__ import annotations

import importlib
import os
import sys
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class WindowGeometry:
    """窗口位置使用与显示布局相同的虚拟桌面坐标，可位于主屏左侧或上方。"""

    pid: int
    handle: int
    left: int
    top: int
    width: int
    height: int

    @property
    def anchor(self) -> list[int]:
        return [self.pid, self.handle, self.left, self.top, self.width, self.height]


def _windows() -> WindowGeometry | None:
    import ctypes
    from ctypes import wintypes

    api = importlib.import_module("ctypes").windll.user32
    api.GetForegroundWindow.restype = wintypes.HWND
    api.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    api.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    hwnd = api.GetForegroundWindow()
    pid, bounds = wintypes.DWORD(), wintypes.RECT()
    if not hwnd or not api.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)):
        return None
    if not api.GetWindowRect(hwnd, ctypes.byref(bounds)):
        return None
    return WindowGeometry(pid.value, hwnd, bounds.left, bounds.top,
                          bounds.right - bounds.left, bounds.bottom - bounds.top)


def _macos() -> WindowGeometry | None:
    appkit = importlib.import_module("AppKit")
    cg = importlib.import_module("Quartz")
    app = appkit.NSWorkspace.sharedWorkspace().frontmostApplication()
    if app is None:
        return None
    pid = int(app.processIdentifier())
    options = cg.kCGWindowListOptionOnScreenOnly | cg.kCGWindowListExcludeDesktopElements
    for window in cg.CGWindowListCopyWindowInfo(options, cg.kCGNullWindowID) or []:
        if window.get("kCGWindowOwnerPID") != pid or window.get("kCGWindowLayer") != 0:
            continue
        rect = window["kCGWindowBounds"]
        return WindowGeometry(pid, int(window["kCGWindowNumber"]), int(rect["X"]), int(rect["Y"]),
                              int(rect["Width"]), int(rect["Height"]))
    return None


def _x11() -> WindowGeometry | None:
    if not os.environ.get("DISPLAY"):
        return None
    display = importlib.import_module("Xlib.display").Display()
    try:
        root = display.screen().root

        def prop(window: Any, name: str) -> int:
            atom = display.intern_atom(name, only_if_exists=True)
            value = window.get_full_property(atom, 0) if atom else None
            return int(value.value[0]) if value and len(value.value) else 0

        xid = prop(root, "_NET_ACTIVE_WINDOW")
        if not xid:
            return None
        window = display.create_resource_object("window", xid)
        geometry = window.get_geometry()
        origin = root.translate_coords(window, 0, 0)
        return WindowGeometry(prop(window, "_NET_WM_PID"), xid, int(origin.x), int(origin.y),
                              int(geometry.width), int(geometry.height))
    finally:
        display.close()


def active_window() -> WindowGeometry | None:
    """仅在能确定前台窗口时返回。无图形会话或系统不提供窗口信息时不猜测。"""
    try:
        window = _windows() if sys.platform == "win32" else _macos() if sys.platform == "darwin" else _x11()
    except Exception:
        # 窗口可能在读取位置时刚被注销；由要求窗口绑定的调用方拒绝继续。
        return None
    if window and window.width > 0 and window.height > 0 and window.handle:
        return window
    return None
