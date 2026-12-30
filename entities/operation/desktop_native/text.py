"""仅向前台投递文字，不读写系统剪贴板或改变输入法。"""

from __future__ import annotations

import ctypes
import importlib
from collections.abc import Callable


class InputReleaseError(PermissionError):
    """文本按下事件已提交，无法确认对应的抬起事件。"""


def windows_writer() -> Callable[[str], None]:
    """将 Unicode 文本作为成对的 UTF-16 键盘事件批量提交。"""
    from ctypes import wintypes

    class Keyboard(ctypes.Structure):
        _fields_ = [("vk", wintypes.WORD), ("scan", wintypes.WORD), ("flags", wintypes.DWORD),
                    ("time", wintypes.DWORD), ("extra", ctypes.c_size_t)]

    class Mouse(ctypes.Structure):
        _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG), ("data", wintypes.DWORD),
                    ("flags", wintypes.DWORD), ("time", wintypes.DWORD), ("extra", ctypes.c_size_t)]

    class Payload(ctypes.Union):
        _fields_ = [("keyboard", Keyboard), ("mouse", Mouse)]

    class Input(ctypes.Structure):
        _fields_ = [("kind", wintypes.DWORD), ("data", Payload)]

    send = importlib.import_module("ctypes").WinDLL("user32", use_last_error=True).SendInput
    send.argtypes = [wintypes.UINT, ctypes.POINTER(Input), ctypes.c_int]
    send.restype = wintypes.UINT

    def write(text: str) -> None:
        units = text.encode("utf-16-le")
        events = (Input * len(units))()
        for i in range(0, len(units), 2):
            scan = units[i] | (units[i + 1] << 8)
            for up in (0, 1):
                events[i + up] = Input(1, Payload(Keyboard(0, scan, 0x04 | (up << 1), 0, 0)))
        sent = send(len(events), events, ctypes.sizeof(Input))
        if sent != len(events):
            if sent % 2:
                try:
                    released = send(1, ctypes.byref(events[sent]), ctypes.sizeof(Input))
                except OSError as exc:
                    raise InputReleaseError("系统未确认文本按键释放") from exc
                if released != 1:
                    raise InputReleaseError("系统未确认文本按键释放")
            raise PermissionError("系统未完整接收文本事件，请检查输入权限和目标应用权限级别")

    return write


def macos_writer() -> Callable[[str], None]:
    """Quartz 使用 UTF-16 码元计数，非 BMP 字符不可只发送一个码元。"""
    cg = importlib.import_module("Quartz")

    def write(text: str) -> None:
        count = len(text.encode("utf-16-le")) // 2
        events = [cg.CGEventCreateKeyboardEvent(None, 0, down) for down in (True, False)]
        for event in events:
            if event is None:
                raise PermissionError("macOS 无法创建键盘事件，请检查辅助功能权限")
            cg.CGEventKeyboardSetUnicodeString(event, count, text)
        cg.CGEventPost(cg.kCGHIDEventTap, events[0])
        try:
            cg.CGEventPost(cg.kCGHIDEventTap, events[1])
        except Exception as exc:
            raise InputReleaseError("macOS 未确认文本按键释放") from exc

    return write
