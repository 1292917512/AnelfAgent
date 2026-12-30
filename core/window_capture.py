"""单窗口像素与命中检查。禁止用截取桌面后裁剪的办法获取受限窗口。"""

from __future__ import annotations

import importlib
import subprocess
import sys
import tempfile
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.desktop_window import WindowGeometry

if TYPE_CHECKING:
    import ctypes

    from mss.screenshot import ScreenShot


@cache
def _windows_api() -> tuple[ctypes.CDLL, ctypes.CDLL]:
    """进程内复用独立的函数签名，不改写其他截屏后端的 ctypes 原型。"""
    import ctypes
    from ctypes import wintypes as w

    dll = importlib.import_module("ctypes").WinDLL
    gdi, user = dll("gdi32"), dll("user32")
    gdi.CreateCompatibleDC.argtypes = [w.HDC]
    gdi.CreateCompatibleDC.restype = w.HDC
    gdi.CreateDIBSection.argtypes = [w.HDC, w.LPVOID, w.UINT, ctypes.POINTER(w.LPVOID), w.HANDLE, w.DWORD]
    gdi.CreateDIBSection.restype = w.HBITMAP
    gdi.SelectObject.argtypes = [w.HDC, w.HANDLE]
    gdi.SelectObject.restype = w.HANDLE
    gdi.DeleteObject.argtypes = [w.HANDLE]
    gdi.DeleteDC.argtypes = [w.HDC]
    user.PrintWindow.argtypes = [w.HWND, w.HDC, w.UINT]
    user.IsHungAppWindow.argtypes = [w.HWND]
    user.WindowFromPoint.argtypes = [w.POINT]
    user.WindowFromPoint.restype = w.HWND
    user.GetAncestor.argtypes = [w.HWND, w.UINT]
    user.GetAncestor.restype = w.HWND
    return gdi, user


def _windows(window: WindowGeometry) -> bytearray:
    """由目标窗口向空白内存 DC 绘制，不从屏幕 DC 复制叠加窗口。"""
    import ctypes
    import struct
    from ctypes import wintypes as w

    gdi, user = _windows_api()
    if user.IsHungAppWindow(w.HWND(window.handle)):
        raise RuntimeError("目标应用未响应")
    dc = gdi.CreateCompatibleDC(None)
    if not dc:
        raise OSError("无法创建窗口绘制上下文")
    bitmap = previous = None
    try:
        header = struct.pack("<IiiHHIIiiII", 40, window.width, -window.height, 1, 32, 0, 0, 0, 0, 0, 0)
        bits = w.LPVOID()
        bitmap = gdi.CreateDIBSection(dc, header, 0, ctypes.byref(bits), None, 0)
        if not bitmap or not bits.value:
            raise OSError("无法分配窗口像素")
        previous = gdi.SelectObject(dc, bitmap)
        if not previous or not user.PrintWindow(window.handle, dc, 2):  # PW_RENDERFULLCONTENT
            raise PermissionError("应用不允许独立绘制窗口")
        gdi.GdiFlush()
        # 在释放 DIB 前直接拷入最终缓冲，不创建同尺寸的临时 bytes。
        pixels = (ctypes.c_ubyte * (window.width * window.height * 4)).from_address(bits.value)
        return bytearray(pixels)
    finally:
        if previous:
            gdi.SelectObject(dc, previous)
        if bitmap:
            gdi.DeleteObject(bitmap)
        gdi.DeleteDC(dc)


def _macos(window: WindowGeometry) -> bytearray:
    """使用系统单窗口模式，去掉阴影后统一到窗口点坐标。"""
    from PIL import Image

    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "window.png"
        subprocess.run(["/usr/sbin/screencapture", "-x", "-o", "-l", str(window.handle), str(path)],
                       check=True, timeout=3, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        with Image.open(path) as image:
            if image.size not in {(window.width, window.height), (2 * window.width, 2 * window.height)}:
                raise RuntimeError("无法核实窗口像素比例")
            rgb = image.convert("RGB")
            if rgb.size != (window.width, window.height):
                rgb = rgb.reduce(2)
            return bytearray(rgb.tobytes("raw", "BGRX"))


def _x11(window: WindowGeometry) -> bytearray:
    """只读 XComposite 已重定向的目标窗口像素，不接管合成器。"""
    display = importlib.import_module("Xlib.display").Display()
    try:
        if not display.has_extension("Composite"):
            raise PermissionError("当前桌面缺少 XComposite 窗口捕获")
        display.composite_query_version()
        target = display.create_resource_object("window", window.handle)
        pixmap = target.composite_name_window_pixmap()
        try:
            geometry = pixmap.get_geometry()
            if (geometry.width, geometry.height) != (window.width, window.height):
                raise RuntimeError("窗口绘制尺寸已变化")
            image = pixmap.get_image(0, 0, window.width, window.height, 2, 0xFFFFFFFF)
            if not image or image.depth not in (24, 32) or display.display.info.image_byte_order != 0:
                raise PermissionError("不支持当前窗口像素格式")
            return bytearray(image.data)
        finally:
            pixmap.free()
    finally:
        display.close()


def capture_window(window: WindowGeometry) -> ScreenShot:
    """捕获指定窗口，拒绝异常尺寸和空白权限帧。"""
    from mss.screenshot import ScreenShot

    if min(window.width, window.height, window.handle) <= 0 or window.width * window.height > 40_000_000:
        raise ValueError("目标窗口尺寸无效")
    read = _windows if sys.platform == "win32" else _macos if sys.platform == "darwin" else _x11
    raw = read(window)
    if len(raw) != window.width * window.height * 4 or not any(memoryview(raw).cast("I")):
        raise PermissionError("目标窗口未返回可核实的像素，请检查屏幕录制或窗口分享权限")
    return ScreenShot.from_size(raw, window.width, window.height)


def _x11_hit(window: WindowGeometry, x: int, y: int) -> bool:
    display = importlib.import_module("Xlib.display").Display()
    try:
        root = display.screen().root
        target = display.create_resource_object("window", window.handle)
        for _ in range(16):
            parent = target.query_tree().parent
            if parent.id == root.id:
                break
            target = parent
        for node in reversed(root.query_tree().children):
            if node.get_attributes().map_state != 2:  # IsViewable
                continue
            geometry = node.get_geometry()
            if (geometry.x <= x < geometry.x + geometry.width and geometry.y <= y < geometry.y + geometry.height):
                return bool(node.id == target.id)
        return False
    finally:
        display.close()


def point_in_window(window: WindowGeometry, x: int, y: int) -> bool:
    """独立窗口位图可被别的窗口遮挡，坐标输入还须命中原窗口。"""
    if not (window.left <= x < window.left + window.width and window.top <= y < window.top + window.height):
        return False
    platform = sys.platform
    if platform == "win32":
        from ctypes import wintypes as w
        _, user = _windows_api()
        child = user.WindowFromPoint(w.POINT(x, y))
        return bool(child and user.GetAncestor(child, 2) == window.handle)
    if platform == "darwin":
        cg: Any = importlib.import_module("Quartz")
        for item in cg.CGWindowListCopyWindowInfo(cg.kCGWindowListOptionOnScreenOnly, cg.kCGNullWindowID) or []:
            rect = item["kCGWindowBounds"]
            if (rect["X"] <= x < rect["X"] + rect["Width"] and rect["Y"] <= y < rect["Y"] + rect["Height"]):
                return bool(item.get("kCGWindowNumber") == window.handle)
        return False
    return _x11_hit(window, x, y)
