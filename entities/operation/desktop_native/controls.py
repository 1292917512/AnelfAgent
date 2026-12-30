"""只遍历前台窗口内的可见控件。按控件路径和身份重新查找，绝不从显示文本推导动作。

模型可见控件角色、简短名称、焦点、开关状态和可用动作。原生句柄、树路径和输入值不出工作进程协议。
Token 默认最多 12 个控件，可限定名称范围，显式查询不附图。
缓存只使用工具结果和短期定位引用，不改稳定前缀。
"""

from __future__ import annotations

import hashlib
import json
import sys
import time
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from dataclasses import dataclass
from itertools import islice
from typing import Any, Protocol

_MAX_NODES = 240
_MAX_DEPTH = 12
_MAX_CHILDREN = 64


class TargetChanged(Exception):
    """目标状态不再与观察一致。"""


@dataclass(slots=True)
class Control:
    """只有适配器明确提供的原生动作才能执行。空控件仅用于遍历。"""

    role: str = ""
    name: str = ""
    identity: str = ""
    focused: bool = False
    editable: bool = False
    press: Callable[[], bool] | None = None
    focus: Callable[[], bool] | None = None
    checked: bool | None = None
    bounds: tuple[int, int, int, int] | None = None

    def actions(self) -> list[str]:
        return (["press"] if self.press else []) + (["focus"] if self.focus else []) + (["type"] if self.editable else [])

    def fingerprint(self) -> str:
        signature = json.dumps([self.role, self.name, self.identity, self.actions(), self.bounds])
        return hashlib.sha256(signature.encode()).hexdigest()


class Backend(Protocol):
    name: str
    root: Any
    anchor: list[int | str]

    def current(self) -> bool: ...
    def matches_window(self, anchor: list[int]) -> bool: ...
    def children(self, node: Any, limit: int) -> Iterator[Any]: ...
    def describe(self, node: Any) -> Control | None: ...


def open_backend(resources: ExitStack) -> Backend:
    platform = sys.platform
    if platform == "win32":
        from .windows import Windows
        return Windows()
    if platform == "darwin":
        from .macos import MacOS
        return MacOS()
    if platform.startswith("linux"):
        from .linux import Linux
        return Linux(resources)
    raise PermissionError("当前桌面没有受支持的辅助功能接口")


def inspect_controls(backend: Backend, query: str, limit: int, stopped: Callable[[], bool]) -> dict[str, Any]:
    """广度优先，限制深度、工作集和用时，返回的数量不代表整个应用的控件总数。"""
    deadline = time.monotonic() + 2.0
    queue: deque[tuple[Any, list[int]]] = deque([(backend.root, [])])
    rows: list[dict[str, Any]] = []
    visited = 0
    truncated = False
    keyword = query.casefold().strip()
    while queue and not stopped():
        if time.monotonic() > deadline or len(rows) >= limit:
            truncated = True
            break
        node, path = queue.popleft()
        visited += 1
        item = backend.describe(node)
        if item is None:
            continue
        if item.actions() and (not keyword or keyword in f"{item.role} {item.name}".casefold()):
            rows.append({"role": item.role[:48], "name": " ".join(item.name.split())[:80], "actions": item.actions(),
                         **({"focused": True} if item.focused else {}),
                         **({"checked": item.checked} if item.checked is not None else {}),
                         "_target": {"path": path, "window": backend.anchor, "fingerprint": item.fingerprint(),
                                     "checked": item.checked, "bounds": item.bounds}})
        budget = min(_MAX_CHILDREN, _MAX_NODES - len(queue) - visited)
        if budget <= 0 or len(path) >= _MAX_DEPTH:
            truncated = True
            continue
        for index, child in enumerate(backend.children(node, budget + 1)):
            if index >= budget or time.monotonic() > deadline or stopped():
                truncated = True
                break
            queue.append((child, [*path, index]))
    if not backend.current():
        raise TargetChanged("读取控件期间前台窗口已变化，请重新调用 desktop_inspect")
    return {"controls": rows, "truncated": truncated, "backend": backend.name}


def resolve(backend: Backend, target: dict[str, Any], action: str, *, after: bool = False) -> Control:
    """同名控件不能互换。重新按路径解析并核对窗口、角色、名称和原生标识。"""
    stale = "控件已过期、移动或不再可用，请重新调用 desktop_inspect"
    if target["window"] != backend.anchor or time.time() >= target["expires"]:
        raise TargetChanged(stale)
    node = backend.root
    for index in target["path"]:
        if backend.describe(node) is None:
            raise TargetChanged(stale)
        node = next(islice(backend.children(node, index + 1), index, None), None)
        if node is None:
            raise TargetChanged(stale)
    item = backend.describe(node)
    if (not item or item.fingerprint() != target["fingerprint"] or action not in item.actions()
            or time.time() >= target["expires"] or not backend.current()):
        raise TargetChanged(stale)
    if not after and action == "press" and target.get("checked") != item.checked:
        raise TargetChanged("开关状态已变化，未重复触发，请重新调用 desktop_inspect")
    if not after and action == "type" and not item.focused:
        raise TargetChanged("文本控件没有焦点，未输入。可先用 desktop_act(action='focus') 聚焦")
    return item


def read_effect(backend: Backend, target: dict[str, Any], action: str, wait: Callable[[float], bool],
                budget_ms: int) -> dict[str, str]:
    """只对同一控件的焦点和布尔开关给出确认。输入文本从不通过辅助功能回读。"""
    toggle = action == "press" and target.get("checked") is not None
    if action != "focus" and not toggle:
        return {}
    evidence = "toggle" if toggle else "focus"
    deadline = time.monotonic() + max(0, min(1500, budget_ms)) / 1000
    delay = .025
    while True:
        try:
            current = resolve(backend, target, action, after=True)
        except Exception:
            # 控件已消失、窗口改变或提供方拒绝访问都不能抹去动作已经发出的事实。
            return {"effect": "unknown", "evidence": "unavailable"}
        if toggle and current.checked is None:
            return {"effect": "unknown", "evidence": "unavailable"}
        confirmed = current.checked != target["checked"] if toggle else current.focused
        if confirmed:
            return {"effect": "confirmed", "evidence": evidence}
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {"effect": "unchanged", "evidence": evidence}
        if wait(min(delay, remaining)):
            return {"effect": "unknown", "evidence": "interrupted"}
        delay = min(.1, delay * 2)
