"""桌面输入接管。只识别输入来源，不收集键值或拦截用户事件。

Windows 检查物理输入标志，macOS 有监听权限时检查事件来源进程。
回调只设置停止标志。系统未提供来源信息时仍可显式接管。
"""

from __future__ import annotations

import ctypes
import importlib
import os
import sys
import threading
from ctypes import wintypes
from typing import Any


def automatic_takeover_supported() -> bool:
    """只预检权限，不向系统发起授权请求。"""
    platform = sys.platform
    if platform == "darwin":
        try:
            graphics = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
            check = graphics.CGPreflightListenEventAccess
            check.argtypes = []
            check.restype = ctypes.c_bool
            return bool(check())
        except (AttributeError, OSError):
            return False
    return platform == "win32"


def physical_input(kind: str, flags: int) -> bool:
    """LLKHF_INJECTED=0x10，LLMHF_INJECTED=0x01。"""
    return not bool(flags & (0x10 if kind == "keyboard" else 0x01))


class InputMonitor:
    """动作期间的输入来源监测；只记录是否发生接管。"""

    def __init__(self, stop: threading.Event) -> None:
        self.stop = stop
        self.taken = threading.Event()
        self.ready = threading.Event()
        self.closed = threading.Event()
        self.error = ""
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        if automatic_takeover_supported():
            self.thread.start()
            if not self.ready.wait(2) or self.error:
                self.close()
                raise RuntimeError(self.error or "输入接管监听启动超时")

    def close(self) -> None:
        self.closed.set()
        if self.thread.is_alive():
            self.thread.join(1)

    def _listen_mac(self) -> None:
        quartz = importlib.import_module("Quartz")
        cf = importlib.import_module("CoreFoundation")
        pid = os.getpid()
        types = ("KeyDown", "FlagsChanged", "LeftMouseDown", "RightMouseDown", "OtherMouseDown",
                 "MouseMoved", "LeftMouseDragged", "RightMouseDragged", "OtherMouseDragged", "ScrollWheel")
        mask = sum(1 << getattr(quartz, "kCGEvent" + name) for name in types)

        def observe(proxy: Any, kind: int, event: Any, info: Any) -> Any:
            if kind in (quartz.kCGEventTapDisabledByTimeout, quartz.kCGEventTapDisabledByUserInput):
                self.stop.set()
            elif quartz.CGEventGetIntegerValueField(event, quartz.kCGEventSourceUnixProcessID) != pid:
                self.taken.set()
                self.stop.set()
            return event

        tap = quartz.CGEventTapCreate(quartz.kCGSessionEventTap, quartz.kCGHeadInsertEventTap,
                                      quartz.kCGEventTapOptionListenOnly, mask, observe, None)
        if tap is None:
            raise PermissionError("无法启动 macOS 接管，请检查「隐私与安全性 → 输入监控」")
        loop = cf.CFRunLoopGetCurrent()
        source = cf.CFMachPortCreateRunLoopSource(None, tap, 0)
        cf.CFRunLoopAddSource(loop, source, cf.kCFRunLoopDefaultMode)
        try:
            quartz.CGEventTapEnable(tap, True)
            self.ready.set()
            while not self.closed.is_set() and not self.stop.is_set():
                cf.CFRunLoopRunInMode(cf.kCFRunLoopDefaultMode, .025, True)
        finally:
            quartz.CGEventTapEnable(tap, False)
            cf.CFRunLoopRemoveSource(loop, source, cf.kCFRunLoopDefaultMode)
            cf.CFMachPortInvalidate(tap)

    def _run(self) -> None:
        platform = sys.platform
        if platform == "darwin":
            try:
                self._listen_mac()
            except Exception as exc:
                self.error = str(exc)
                self.stop.set()
                self.ready.set()
            return
        if sys.platform == "win32":
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            callback_type = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, ctypes.c_size_t, ctypes.c_void_p)

            class Keyboard(ctypes.Structure):
                _fields_ = [("vk", wintypes.DWORD), ("scan", wintypes.DWORD), ("flags", wintypes.DWORD),
                            ("time", wintypes.DWORD), ("extra", ctypes.c_size_t)]

            class Mouse(ctypes.Structure):
                _fields_ = [("point", wintypes.POINT), ("data", wintypes.DWORD), ("flags", wintypes.DWORD),
                            ("time", wintypes.DWORD), ("extra", ctypes.c_size_t)]

            user32.SetWindowsHookExW.argtypes = [ctypes.c_int, callback_type, ctypes.c_void_p, wintypes.DWORD]
            user32.SetWindowsHookExW.restype = ctypes.c_void_p
            user32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_size_t, ctypes.c_void_p]
            user32.CallNextHookEx.restype = ctypes.c_ssize_t
            user32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
            user32.PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), ctypes.c_void_p, wintypes.UINT,
                                          wintypes.UINT, wintypes.UINT]

            def keyboard(code: int, message: int, address: int) -> int:
                if code >= 0 and physical_input("keyboard", Keyboard.from_address(address).flags):
                    self.taken.set()
                    self.stop.set()
                return user32.CallNextHookEx(None, code, message, address)

            def mouse(code: int, message: int, address: int) -> int:
                if code >= 0 and physical_input("mouse", Mouse.from_address(address).flags):
                    self.taken.set()
                    self.stop.set()
                return user32.CallNextHookEx(None, code, message, address)

            callbacks = (callback_type(keyboard), callback_type(mouse))
            hooks: list[int] = []
            try:
                for kind, callback in zip((13, 14), callbacks, strict=True):
                    handle = user32.SetWindowsHookExW(kind, callback, None, 0)
                    if not handle:
                        raise ctypes.WinError(ctypes.get_last_error())
                    hooks.append(handle)
                self.ready.set()
                msg = wintypes.MSG()
                while not self.closed.wait(.005):
                    while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                        user32.TranslateMessage(ctypes.byref(msg))
                        user32.DispatchMessageW(ctypes.byref(msg))
            except Exception as exc:
                self.error = str(exc)
                self.stop.set()
                self.ready.set()
            finally:
                for handle in hooks:
                    user32.UnhookWindowsHookEx(handle)
        else:
            self.error = "系统不支持自动识别输入来源"
            self.ready.set()
