"""macOS AX 辅助功能接口。仅读取控件名称与位置，跳过安全输入控件。"""

from __future__ import annotations

import importlib
from collections.abc import Iterator
from typing import Any

from core.desktop_window import active_window

from .controls import Control, TargetChanged


class MacOS:
    name = "Accessibility"

    def __init__(self) -> None:
        self.api = importlib.import_module("HIServices")
        window = active_window()
        if not window:
            raise PermissionError("无法确定 macOS 前台窗口，请检查辅助功能权限")
        self.window = window
        self.anchor: list[int | str] = [*self.window.anchor]
        self.app = self.api.AXUIElementCreateApplication(self.window.pid)
        self.api.AXUIElementSetMessagingTimeout(self.app, .35)
        self.root = self._get(self.app, "AXFocusedWindow")
        if not self.root or not self.current():
            raise TargetChanged("macOS 没有可核实的前台焦点窗口")

    def _get(self, node: Any, key: str) -> Any:
        code, value = self.api.AXUIElementCopyAttributeValue(node, key, None)
        return value if code == 0 else None

    def _bounds(self, node: Any) -> tuple[int, int, int, int] | None:
        point, size = self._get(node, "AXPosition"), self._get(node, "AXSize")
        if not point or not size:
            return None
        ok, xy = self.api.AXValueGetValue(point, self.api.kAXValueTypeCGPoint, None)
        valid, wh = self.api.AXValueGetValue(size, self.api.kAXValueTypeCGSize, None)
        if ok and valid and wh[0] > 0 and wh[1] > 0:
            return int(xy[0]), int(xy[1]), int(wh[0]), int(wh[1])
        return None

    def current(self) -> bool:
        if active_window() != self.window or self._get(self.app, "AXFocusedWindow") != self.root:
            return False
        rect = self._bounds(self.root)
        return rect is not None and list(rect) == self.window.anchor[2:]

    def matches_window(self, anchor: list[int]) -> bool:
        return self.anchor == anchor

    def children(self, node: Any, limit: int) -> Iterator[Any]:
        for attr in ("AXVisibleChildren", "AXChildren"):
            code, count = self.api.AXUIElementGetAttributeValueCount(node, attr, None)
            if code != 0:
                continue
            if count:
                code, values = self.api.AXUIElementCopyAttributeValues(node, attr, 0, min(count, limit), None)
                if code == 0:
                    yield from values
            break

    def describe(self, node: Any) -> Control | None:
        role = self._get(node, "AXRole")
        if not role or role in {"AXStaticText", "AXImage"}:
            return None
        if self._get(node, "AXSubrole") == "AXSecureTextField" or self._get(node, "AXHidden"):
            return None
        if role in {"AXWindow", "AXGroup", "AXScrollArea", "AXWebArea", "AXToolbar", "AXList"}:
            return Control()
        if self._get(node, "AXEnabled") == 0:
            return None
        code, names = self.api.AXUIElementCopyActionNames(node, None)
        can_press = code == 0 and "AXPress" in (names or ())
        code, settable = self.api.AXUIElementIsAttributeSettable(node, "AXFocused", None)
        can_focus = code == 0 and settable
        if not can_press and not can_focus:
            return Control()
        bounds = self._bounds(node)
        if bounds is None:
            return None
        title = self._get(node, "AXTitle") or self._get(node, "AXDescription") or ""
        identity = (self._get(node, "AXIdentifier"), bounds)
        editable = False
        checked = None
        if role in {"AXCheckBox", "AXRadioButton", "AXSwitch"}:
            state = self._get(node, "AXValue")
            if state in (0, 1):
                checked = bool(state)
        if can_focus and role in {"AXTextField", "AXTextArea", "AXComboBox"}:
            code, writable = self.api.AXUIElementIsAttributeSettable(node, "AXValue", None)
            editable = code == 0 and bool(writable)
        return Control(
            str(role).removeprefix("AX"), str(title), repr(identity), bool(self._get(node, "AXFocused")),
            editable,
            (lambda: self.api.AXUIElementPerformAction(node, "AXPress") == 0) if can_press else None,
            (lambda: self.api.AXUIElementSetAttributeValue(node, "AXFocused", True) == 0) if can_focus else None,
            checked, bounds,
        )
