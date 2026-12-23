"""桌面进程内的只读平台预检，不触发系统授权弹窗。"""

from __future__ import annotations

import sys


def require_input_access() -> None:
    """仅检查辅助功能权限，未授权时给出具体设置入口。"""
    if sys.platform == "darwin":
        import ctypes
        services = ctypes.CDLL("/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
        trusted = services.AXIsProcessTrusted
        trusted.argtypes = []
        trusted.restype = ctypes.c_bool
        if not trusted():
            raise PermissionError("macOS 未授权桌面输入，请检查系统设置的「隐私与安全性 → 辅助功能」")


def window_anchor() -> list[int] | None:
    """从当前桌面读取前台窗口身份与位置，不读标题。"""
    from core.desktop_window import active_window

    window = active_window()
    return window.anchor if window else None
