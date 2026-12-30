"""子进程内的有界输入动作；每个可中断步骤之间检查停止，并释放自己按下的键。"""

from __future__ import annotations

import math
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from functools import partial
from typing import Any

TARGET_REFRESH = .08


class ActionStopped(Exception):
    """停止后不再发出输入。"""


def await_input(stop: threading.Event, paused: threading.Event) -> None:
    """暂停点只允许在没有按住按键时等待，停止和进程退出总是优先。"""
    while paused.is_set() and not stop.wait(.01):
        continue
    if stop.is_set():
        raise ActionStopped


def primary_modifier(platform: str) -> str:
    """跨平台应用快捷键的主修饰键，显式 Ctrl 等按键保持原义。"""
    return "command" if platform == "darwin" else "ctrl"


def text_chunks(text: str, *, single: bool) -> Iterator[str]:
    """按字符边界分块，最多 16 个 UTF-16 码元，换行和制表仍是单个按键。"""
    start = units = 0
    for i, char in enumerate(text):
        width = 2 if ord(char) > 0xFFFF else 1
        if single or char in "\n\r\t":
            if i > start:
                yield text[start:i]
            yield char
            start, units = i + 1, 0
        else:
            if units + width > 16:
                yield text[start:i]
                start, units = i, 0
            units += width
    if start < len(text):
        yield text[start:]


class DesktopActions:
    """将动作拆成输入步骤；进度只证明已调用输入接口，不证明目标应用接受。"""

    def __init__(self, backend: Any, stop: threading.Event, emit: Callable[[dict[str, Any]], None],
                 paused: threading.Event | None = None) -> None:
        self.backend = backend
        self.stop = stop
        self.paused = paused or threading.Event()
        self.emit = emit
        self.keys: list[str] = []
        self.buttons: list[str] = []
        self.completed = 0
        self.total = 0
        self.started = False
        self.check_target: Callable[[], None] | None = None
        self.check_pointer: Callable[[], None] | None = None
        self.write_text: Callable[[str], None] | None = None

    def report(self) -> None:
        self.emit({"event": "progress", "completed": self.completed, "total": self.total,
                   "held_keys": list(self.keys), "held_buttons": list(self.buttons)})

    def check(self, delay: float = 0, *, pointer: bool = False) -> None:
        if self.stop.wait(delay):
            raise ActionStopped
        while True:
            if self.paused.is_set() and (self.keys or self.buttons):
                raise ActionStopped
            await_input(self.stop, self.paused)
            if pointer and self.check_pointer is not None:
                self.check_pointer()
            if self.check_target is not None:
                self.check_target()
            if self.stop.is_set():
                raise ActionStopped
            if not self.paused.is_set():
                break
        self.started = True

    def step(self, fn: Callable[[], Any], *, pointer: bool = False) -> None:
        self.check(pointer=pointer)
        fn()
        self.completed += 1
        self.report()

    def _key_up(self, key: str) -> None:
        self.backend.keyUp(key)
        self.keys.remove(key)
        self.report()

    def _button_up(self, button: str) -> None:
        self.backend.mouseUp(button=button)
        self.buttons.remove(button)
        self.report()

    def release(self) -> None:
        """逆序释放本动作的输入；单键失败仍须松开其余键，并保留失败项供补偿。"""
        if not self.keys and not self.buttons:
            return
        with ExitStack() as cleanup:
            cleanup.callback(setattr, self.backend, "FAILSAFE", getattr(self.backend, "FAILSAFE", True))
            self.backend.FAILSAFE = False
            for key in self.keys:
                cleanup.callback(self._key_up, key)
            for button in self.buttons:
                cleanup.callback(self._button_up, button)

    def key_down(self, key: str) -> None:
        self.check()
        self.keys.append(key)
        self.report()
        self.backend.keyDown(key)

    def mouse_down(self, button: str) -> None:
        self.check(pointer=True)
        self.buttons.append(button)
        self.report()
        self.backend.mouseDown(button=button)

    def run(self, action: str, params: dict[str, Any]) -> None:
        """校验完整参数后才开始输入；字符、按键、滚动和拖动都有有限步数。"""
        b = self.backend
        x, y = int(params.get("x", 0)), int(params.get("y", 0))
        button = str(params.get("button", "left"))
        if button not in {"left", "right", "middle"}:
            raise ValueError("button 必须为 left/right/middle")
        duration = float(params.get("duration", 0))
        interval = float(params.get("interval", 0))
        if not math.isfinite(duration) or not math.isfinite(interval):
            raise ValueError("时长必须为有限数字")
        duration, interval = max(0, min(duration, 3)), max(0, min(interval, .5))
        text = str(params.get("text", "")).replace("\r\n", "\n").replace("\r", "\n")
        keys = [k.strip().lower() for k in str(params.get("keys", "")).split("+") if k.strip()]
        if action == "type":
            if not 1 <= len(text) <= 10_000:
                raise ValueError("type 需要 1–10000 个字符")
            if any((ord(c) < 32 and c not in "\r\n\t") or 127 <= ord(c) < 160
                   or 0xD800 <= ord(c) <= 0xDFFF for c in text):
                raise ValueError("type 包含不支持的控制字符或不完整的 Unicode 字符")
            if self.write_text is None and not text.isascii():
                raise PermissionError("当前桌面未提供 Unicode 输入能力，未修改剪贴板")
        if action in {"key", "hotkey"}:
            keys = [primary_modifier(sys.platform) if k == "primary" else k for k in keys]
            if not keys or len(keys) > 8 or len(set(keys)) != len(keys):
                raise ValueError("keys 须包含 1–8 个不重复的键名")
            # 全局键名表跨平台共用；没有本机映射时 PyAutoGUI 会静默跳过按键。
            if any(not b.isValidKey(k) for k in keys):
                raise ValueError("当前桌面不支持此键名，跨平台应用快捷键可用 primary 作为主修饰键")
        if action == "key" and len(keys) != 1:
            raise ValueError("key 仅接受一个键；组合键使用 hotkey")
        amount = int(params.get("amount", 0))
        if action == "scroll" and not 1 <= abs(amount) <= 1000:
            raise ValueError("滚动格数须为非零整数，绝对值不能超过 1000")
        b.PAUSE = 0
        if action in {"move", "drag"}:
            end_x, end_y = (int(params.get("x2", 0)), int(params.get("y2", 0))) if action == "drag" else (x, y)
            start_x, start_y = (x, y) if action == "drag" else b.position()
            steps = max(1, math.ceil(max(.2 if action == "drag" else 0, duration) / .02))
            self.total = steps
            move = b.moveTo
            if action == "drag":
                self.check()
                b.moveTo(x, y)
                self.mouse_down(button)
                # PyAutoGUI 在 macOS 必须经 dragTo 才会生成 Quartz 拖拽事件。
                # 按下和释放由本动作负责，分步移动不能重复点击。
                move = partial(b.dragTo, button=button, mouseDownUp=False)
            for i in range(1, steps + 1):
                self.step(lambda: move(round(start_x + (end_x - start_x) * i / steps),
                                       round(start_y + (end_y - start_y) * i / steps)))
                if i < steps and self.stop.wait(duration / steps):
                    raise ActionStopped
        elif action == "type":
            self.total = len(text)
            for chunk in text_chunks(text, single=bool(interval) or self.write_text is None):
                changes_focus = chunk in ("\n", "\t")
                if changes_focus:
                    self.key_down("tab" if chunk == "\t" else "enter")
                    self.release()
                else:
                    self.check()
                    if self.write_text is None:
                        b.write(chunk)
                    else:
                        b.failSafeCheck()
                        self.write_text(chunk)
                self.completed += len(chunk)
                self.report()
                # Tab 和回车可能切换目标。下一块文字前留出应用响应和重新核对焦点的时间。
                delay = max(interval, TARGET_REFRESH) if changes_focus and self.check_target else interval
                if self.completed < self.total and self.stop.wait(delay):
                    raise ActionStopped
        elif action in {"key", "hotkey"}:
            self.total = 1
            for key in keys:
                self.key_down(key)
            self.release()
            self.completed = 1
            self.report()
        elif action == "scroll":
            self.total = abs(amount)
            # Windows 后端将参数原样传给 mouse_event，一格为 WHEEL_DELTA。
            notch = 120 if sys.platform == "win32" else 1
            delta = notch if amount > 0 else -notch
            if params.get("_screen_frame"):
                self.check()
                b.moveTo(x, y)
            for i in range(abs(amount)):
                self.step(lambda: b.scroll(delta, x, y), pointer=i == 0)
        elif action in {"click", "double_click", "right_click"}:
            self.total = 2 if action == "double_click" else 1
            if action == "right_click":
                button = "right"
            self.check()
            b.moveTo(x, y)
            for _ in range(self.total):
                self.mouse_down(button)
                self.release()
                self.completed += 1
                self.report()
        else:
            raise ValueError(f"未知桌面动作: {action}")
