"""Microsoft UI Automation 的只读控件树和原生 Invoke、Toggle、SetFocus。"""

from __future__ import annotations

import importlib
from collections.abc import Callable, Iterator
from typing import Any

from core.desktop_window import active_window

from .controls import Control, TargetChanged


class Windows:
    name = "UI Automation"

    def __init__(self) -> None:
        self.api = importlib.import_module("uiautomation")
        window = active_window()
        if not window:
            raise PermissionError("系统没有可访问的前台窗口")
        self.anchor: list[int | str] = [*window.anchor]
        self.root = self.api.ControlFromHandle(window.handle)
        if not self.root or self.root.ProcessId != window.pid:
            raise TargetChanged("前台窗口已不可访问")

    def current(self) -> bool:
        window = active_window()
        return window is not None and window.anchor == self.anchor

    def matches_window(self, anchor: list[int]) -> bool:
        return self.anchor == anchor

    def children(self, node: Any, limit: int) -> Iterator[Any]:
        child = node.GetFirstChildControl()
        for _ in range(limit):
            if not child:
                break
            yield child
            child = child.GetNextSiblingControl()

    def describe(self, node: Any) -> Control | None:
        if node.IsPassword or node.IsOffscreen:
            return None
        role = node.ControlTypeName.removesuffix("Control")
        if role in {"Pane", "Group", "Window", "ToolBar", "MenuBar", "Document", "TitleBar"}:
            return Control()
        if not node.IsEnabled:
            return None
        press: Callable[[], bool] | None = None
        patterns = self.api.PatternId
        checked = None
        if node.GetPropertyValue(self.api.PropertyId.IsTogglePatternAvailableProperty):
            state = node.GetPropertyValue(self.api.PropertyId.ToggleToggleStateProperty)
            if state in (0, 1):
                checked = bool(state)
            def toggle() -> bool:
                return bool(node.GetPattern(patterns.TogglePattern).Toggle(waitTime=0))
            press = toggle
        elif node.GetPropertyValue(self.api.PropertyId.IsInvokePatternAvailableProperty):
            def invoke() -> bool:
                return bool(node.GetPattern(patterns.InvokePattern).Invoke(waitTime=0))
            press = invoke
        focus = node.SetFocus if node.IsKeyboardFocusable else None
        if not focus and not press:
            return Control()
        rect = node.BoundingRectangle
        if rect.width() <= 0 or rect.height() <= 0:
            return None
        identity = (node.GetRuntimeId(), node.ProcessId, rect.left, rect.top, rect.right, rect.bottom)
        editable = (role == "Edit" and bool(focus)
                    and node.GetPropertyValue(self.api.PropertyId.IsValuePatternAvailableProperty)
                    and not node.GetPropertyValue(self.api.PropertyId.ValueIsReadOnlyProperty))
        return Control(role, node.Name or "", repr(identity), bool(node.HasKeyboardFocus),
                       bool(editable), press, focus, checked, (rect.left, rect.top, rect.width(), rect.height()))
