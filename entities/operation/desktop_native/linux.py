"""通过桌面辅助功能总线读取当前活动窗口，无需 X11 全屏坐标或管理员权限。"""

from __future__ import annotations

import importlib
from collections.abc import Iterator
from contextlib import ExitStack
from typing import Any

from .controls import Control, TargetChanged

_REGISTRY = "org.a11y.atspi.Registry"
_ROOT = "/org/a11y/atspi/accessible/root"
_ACCESSIBLE = "org.a11y.atspi.Accessible"
_COMPONENT = "org.a11y.atspi.Component"
_ACTION = "org.a11y.atspi.Action"
_PROPERTIES = "org.freedesktop.DBus.Properties"
_Object = tuple[str, str]

# AT-SPI StateType 在 GetState 返回的低 32 位标志。
_ACTIVE, _CHECKED, _EDITABLE, _ENABLED = 1 << 1, 1 << 4, 1 << 7, 1 << 8
_FOCUSABLE, _FOCUSED, _SHOWING = 1 << 11, 1 << 12, 1 << 25


class Atspi:
    """只连接当前会话的 AT-SPI，所有同步请求在受管桌面子进程执行。"""

    def __init__(self, resources: ExitStack) -> None:
        self.api = importlib.import_module("jeepney")
        connect = importlib.import_module("jeepney.io.blocking").open_dbus_connection
        try:
            with connect() as session:
                bus = self.api.DBusAddress("/org/a11y/bus", bus_name="org.a11y.Bus", interface="org.a11y.Bus")
                reply = session.send_and_get_reply(self.api.new_method_call(bus, "GetAddress"), timeout=1)
                address, = self.api.wrappers.unwrap_msg(reply)
            self.connection = resources.enter_context(connect(address))
        except Exception as exc:
            raise PermissionError("无法连接当前会话的 AT-SPI，请检查桌面辅助功能与 D-Bus") from exc

    def call(self, node: _Object, interface: str, method: str, signature: str = "", *args: Any) -> Any:
        bus, path = node
        address = self.api.DBusAddress(path, bus_name=bus, interface=interface)
        request = self.api.new_method_call(address, method, signature or None, args)
        reply = self.connection.send_and_get_reply(request, timeout=.5)
        values = self.api.wrappers.unwrap_msg(reply)
        return values[0] if values else None

    def write(self, text: str) -> None:
        node = _REGISTRY, "/org/a11y/atspi/registry/deviceeventcontroller"
        self.call(node, "org.a11y.atspi.DeviceEventController", "GenerateKeyboardEvent", "isu", 0, text, 4)


class Linux(Atspi):
    name = "AT-SPI"

    def __init__(self, resources: ExitStack) -> None:
        super().__init__(resources)
        windows = []
        for app in self.children((_REGISTRY, _ROOT), 64):
            for window in self.children(app, 16):
                if self._state(window) & _ACTIVE:
                    windows.append(window)
        if len(windows) != 1:
            raise TargetChanged("无法确定唯一活动窗口，请确认应用已开放 AT-SPI")
        self.root = windows[0]
        self.anchor: list[int | str] = [*self.root]

    def _state(self, node: _Object) -> int:
        return int(self.call(node, _ACCESSIBLE, "GetState")[0])

    def _property(self, node: _Object, name: str, interface: str = _ACCESSIBLE) -> Any:
        return self.call(node, _PROPERTIES, "Get", "ss", interface, name)[1]

    def current(self) -> bool:
        return bool(self._state(self.root) & _ACTIVE)

    def matches_window(self, anchor: list[int]) -> bool:
        """AT-SPI 与 X11 的句柄不同，只允许同一进程的活动窗口参与回看。"""
        if not anchor[0]:
            return False
        try:
            pid = self.call(("org.freedesktop.DBus", "/org/freedesktop/DBus"), "org.freedesktop.DBus",
                            "GetConnectionUnixProcessID", "s", self.root[0])
            return pid == anchor[0] and self.current()
        except Exception:
            # 会话总线不提供进程身份时仍可按 AT-SPI 复核控件，禁止附带屏幕画面。
            return False

    def children(self, node: _Object, limit: int) -> Iterator[_Object]:
        count = self._property(node, "ChildCount")
        for index in range(min(count, limit)):
            bus, path = self.call(node, _ACCESSIBLE, "GetChildAtIndex", "i", index)
            yield bus or node[0], path

    def describe(self, node: _Object) -> Control | None:
        if node == self.root:
            return Control()
        role = self.call(node, _ACCESSIBLE, "GetRoleName")
        if role in {"password text", "label", "image"}:
            return None
        states = self.call(node, _ACCESSIBLE, "GetState")
        state = int(states[0])
        if not state & _SHOWING or not state & _ENABLED:
            return None
        interfaces = self.call(node, _ACCESSIBLE, "GetInterfaces")
        can_focus = bool(state & _FOCUSABLE and _COMPONENT in interfaces)
        index = None
        if _ACTION in interfaces:
            # GetActions 的名称可能已被本地化，GetName 单独取得语言无关的名称。
            count = min(self._property(node, "NActions", _ACTION), 12)
            index = next((i for i in range(count) if self.call(node, _ACTION, "GetName", "i", i)
                          in {"click", "press", "activate", "toggle"}), None)
        if not can_focus and index is None:
            return Control()
        title = self._property(node, "Name")
        checked = None
        if role in {"check box", "radio button", "toggle button", "switch"} and not (len(states) > 1 and states[1] & 1):
            checked = bool(state & _CHECKED)
        bounds = None
        if _COMPONENT in interfaces:
            x, y, w, h = self.call(node, _COMPONENT, "GetExtents", "u", 0)
            if w > 0 and h > 0:
                bounds = x, y, w, h
        return Control(
            role, title, repr((node, index)), bool(state & _FOCUSED), bool(can_focus and state & _EDITABLE),
            (lambda: bool(self.call(node, _ACTION, "DoAction", "i", index))) if index is not None else None,
            (lambda: bool(self.call(node, _COMPONENT, "GrabFocus"))) if can_focus else None,
            checked, bounds,
        )
