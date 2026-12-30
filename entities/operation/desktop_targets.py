"""桌面控件的短期引用。只保留执行器复核所需的身份，控件文本不进入持久化记录。"""

from __future__ import annotations

import secrets
import time
from dataclasses import dataclass
from typing import Any

from core.desktop_window import WindowGeometry
from entities._sdk import CapturedFrame, resolve_screen_frame


@dataclass(frozen=True, slots=True)
class TargetPreview:
    """只复用已授权的定位图，控件没有对应图片时仅保留窗口内的示意框。"""

    operation_id: str
    action: str
    expires: float
    width: int
    height: int
    boxes: list[list[int]]
    frame_ref: str = ""

    @classmethod
    def build(cls, operation_id: str, action: str, params: dict[str, Any],
              original: CapturedFrame | WindowGeometry | None) -> TargetPreview | None:
        if isinstance(original, CapturedFrame) and action in {
                "click", "double_click", "right_click", "scroll", "move", "drag"}:
            boxes = []
            for suffix in (("", "2") if action == "drag" else ("",)):
                x, y = params.get("x" + suffix, 0), params.get("y" + suffix, 0)
                if type(x) is not int or type(y) is not int or not (0 <= x < original.width and 0 <= y < original.height):
                    return None
                boxes.append([x, y, 1, 1])
            return cls(operation_id, action, params["_screen_frame"]["expires"], original.width,
                       original.height, boxes, params.get("frame_ref", ""))
        if isinstance(original, WindowGeometry) and (bounds := params["_control"].get("bounds")):
            x, y, width, height = bounds
            left, top = max(0, x - original.left), max(0, y - original.top)
            right, bottom = min(original.width, x - original.left + width), min(original.height, y - original.top + height)
            if right > left and bottom > top:
                return cls(operation_id, action, params["_control"]["expires"], original.width, original.height,
                           [[left, top, right - left, bottom - top]])
        return None

    def image(self) -> str | None:
        if not self.frame_ref or time.time() >= self.expires:
            return None
        frame = resolve_screen_frame(self.frame_ref)
        return frame.path if frame and frame.file_current() else None

    def describe(self) -> dict[str, Any] | None:
        if time.time() >= self.expires or (self.frame_ref and not self.image()):
            return None
        return {"operation_id": self.operation_id, "action": self.action,
                "width": self.width, "height": self.height, "boxes": self.boxes, "image": bool(self.frame_ref)}


class ControlTargets:
    """跟随桌面控制器的生命周期，有界、按调用来源核对。"""

    def __init__(self) -> None:
        self._items: dict[str, tuple[str, dict[str, Any]]] = {}

    def clear(self) -> None:
        self._items.clear()

    def publish(self, scope: str, rows: list[dict[str, Any]], max_age: int) -> list[dict[str, Any]]:
        expiry = time.time() + max_age
        public: list[dict[str, Any]] = []
        for row in rows:
            ref = secrets.token_urlsafe(12)
            self._items[ref] = (scope, {**row["_target"], "expires": expiry})
            if len(self._items) > 96:
                self._items.pop(next(iter(self._items)))
            fields = ("role", "name", "actions", "focused", "checked")
            public.append({"control_ref": ref, **{k: row[k] for k in fields if k in row}})
        return public

    def lookup(self, scope: str, ref: str) -> dict[str, Any] | None:
        entry = self._items.get(ref)
        if not entry or scope != entry[0] or time.time() >= entry[1]["expires"]:
            return None
        return entry[1]
