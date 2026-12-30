"""在独立的非输入 Win32 桌面验证窗口像素隔离和命中，不切换桌面，不发送全局输入。"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import pytest


@pytest.mark.skipif(sys.platform != "win32" or os.environ.get("ANELF_TEST_WIN_DESKTOP") != "1",
                    reason="需显式启用独立 Win32 桌面")
def test_isolated_window_capture_and_hit_testing(tmp_path: Path) -> None:
    import win32con as con
    import win32event
    import win32process
    import win32service

    name = "AnelfTest" + uuid4().hex
    rights = con.DESKTOP_CREATEWINDOW | con.DESKTOP_READOBJECTS | con.DESKTOP_WRITEOBJECTS | con.DESKTOP_ENUMERATE
    desktop = win32service.CreateDesktop(name, 0, rights, None)
    result = tmp_path / "win32.txt"
    try:
        startup = win32process.STARTUPINFO()
        startup.lpDesktop = name
        args = [sys.executable, "-B", str(Path(__file__).resolve()), name, str(result)]
        process, thread, _, _ = win32process.CreateProcess(
            sys.executable, subprocess.list2cmdline(args), None, None, False, subprocess.CREATE_NO_WINDOW,
            None, str(tmp_path), startup,
        )
        try:
            if win32event.WaitForSingleObject(process, 20_000) != win32event.WAIT_OBJECT_0:
                win32process.TerminateProcess(process, 2)
                pytest.fail("独立测试窗口没有按时退出")
            assert result.read_text("utf8") == "ok"
        finally:
            thread.Close()
            process.Close()
    finally:
        desktop.CloseDesktop()


def _check_isolation(name: str) -> None:
    import win32api
    import win32con as con
    import win32gui as gui
    import win32service

    own = win32service.GetThreadDesktop(win32api.GetCurrentThreadId())
    if not name.startswith("AnelfTest") or win32service.GetUserObjectInformation(own, 2) != name:
        raise RuntimeError("未运行在指定隔离桌面")
    current = win32service.OpenInputDesktop(0, False, con.DESKTOP_READOBJECTS)
    try:
        if win32service.GetUserObjectInformation(current, 2) == name:
            raise RuntimeError("测试桌面不能是输入桌面")
    finally:
        current.CloseDesktop()

    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from core.desktop_window import WindowBinding, WindowGeometry
    from core.window_capture import capture_window, point_in_window

    flags = con.WS_POPUP | con.WS_VISIBLE

    def create_window(color: int, left: int, top: int, width: int, height: int, ex_style: int = 0) -> int:
        wc = gui.WNDCLASS()
        wc.hInstance = win32api.GetModuleHandle(None)
        wc.lpszClassName = f"{name}_{color}"
        wc.hbrBackground = gui.GetStockObject(color)
        wc.lpfnWndProc = gui.DefWindowProc
        gui.RegisterClass(wc)
        return gui.CreateWindowEx(ex_style, wc.lpszClassName, "", flags,
                                  left, top, width, height, 0, 0, wc.hInstance, None)

    base = create_window(con.WHITE_BRUSH, 60, 60, 240, 180)
    try:
        gui.UpdateWindow(base)
        window = WindowGeometry(os.getpid(), base, 60, 60, 240, 180)
        binding = WindowBinding.bind(window)
        assert binding.require(window) == window
        white = capture_window(window)
        assert white.size == (240, 180) and white.pixel(80, 80) == (255, 255, 255)
        assert point_in_window(window, 140, 140), (base, gui.WindowFromPoint((140, 140)), gui.GetWindowRect(base))
        overlay = create_window(con.BLACK_BRUSH, 100, 100, 120, 100, con.WS_EX_TOPMOST)
        try:
            gui.UpdateWindow(overlay)
            assert not point_in_window(window, 140, 140)
            assert point_in_window(window, 72, 72)
            assert capture_window(window).raw == white.raw
            with pytest.raises(PermissionError):
                binding.require(WindowGeometry(os.getpid(), overlay, 100, 100, 120, 100))
        finally:
            gui.DestroyWindow(overlay)
        child = con.WS_VISIBLE | con.WS_CHILD | con.WS_TABSTOP
        toggle = gui.CreateWindowEx(0, "BUTTON", "Toggle test", child | con.BS_AUTOCHECKBOX,
                                    12, 8, 120, 28, base, 41, 0, None)
        gui.CreateWindowEx(0, "EDIT", "private_field", child | con.ES_PASSWORD,
                           12, 42, 120, 28, base, 42, 0, None)
        gui.UpdateWindow(base)
        with ThreadPoolExecutor(max_workers=1) as pool:
            task = pool.submit(_check_controls, base)
            while not task.done():
                gui.PumpWaitingMessages()
                time.sleep(.005)
            task.result()
        assert gui.SendMessage(toggle, con.BM_GETCHECK, 0, 0) == con.BST_CHECKED
    finally:
        gui.DestroyWindow(base)


def _check_controls(hwnd: int) -> None:
    import threading

    import uiautomation
    import win32gui
    from desktop_native import windows
    from desktop_native.controls import inspect_controls, read_effect, resolve

    from core.desktop_window import WindowGeometry

    def own_window() -> WindowGeometry:
        # 非输入桌面没有可靠的系统前台引用，测试只允许下探刚创建的自有 HWND。
        x, y, right, bottom = win32gui.GetWindowRect(hwnd)
        return WindowGeometry(os.getpid(), hwnd, x, y, right - x, bottom - y)

    windows.active_window = own_window
    with uiautomation.UIAutomationInitializerInThread():
        backend = windows.Windows()
        result = inspect_controls(backend, "", 12, lambda: False)
        assert "private_field" not in str(result)
        rows = [r for r in result["controls"] if r["name"] == "Toggle test"]
        assert len(rows) == 1 and rows[0]["checked"] is False, result
        target = dict(rows[0]["_target"], expires=time.time() + 5)
        item = resolve(backend, target, "press")
        assert item.press and item.press()
        effect = read_effect(backend, target, "press", threading.Event().wait, 800)
        assert effect == {"effect": "confirmed", "evidence": "toggle"}, effect


if __name__ == "__main__":
    try:
        _check_isolation(sys.argv[1])
    except Exception:
        Path(sys.argv[2]).write_text(traceback.format_exc(), encoding="utf8")
        raise
    Path(sys.argv[2]).write_text("ok", encoding="utf8")
