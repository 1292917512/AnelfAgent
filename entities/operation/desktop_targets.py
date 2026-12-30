"""统一解析截图、绝对坐标和控件引用，为预览、执行和回看提供同一个目标。"""

from __future__ import annotations

import math
import secrets
import time
from dataclasses import asdict, dataclass
from typing import Any

from core.config import get_config_int
from core.desktop_window import WindowGeometry
from entities._sdk import CapturedFrame, ScreenReadback, resolve_screen_frame, screen_binding

_POINTER_ACTIONS = {"click", "right_click", "double_click", "drag", "scroll"}


def _target_points(action: str, params: dict[str, Any], frame: CapturedFrame) -> tuple[tuple[int, int], ...]:
    """把输入、预览、操作前复核和事后回看统一到原图像素坐标。"""
    if action not in _POINTER_ACTIONS and action != "move":
        return ()
    if action != "move" and frame.screen_sample is None:
        raise ValueError("截图没有目标区域样本，请重新调用 vision_look")
    points = []
    for suffix in (("", "2") if action == "drag" else ("",)):
        x, y = params.get("x" + suffix, 0), params.get("y" + suffix, 0)
        if type(x) is not int or type(y) is not int:
            raise ValueError("截图坐标必须为整数")
        if not params.get("frame_ref"):
            if not frame.monitors or frame.isolated_window:
                raise ValueError("请使用目标截图的 frame_ref 定位")
            # 绝对桌面坐标沿用同一个像素校验和派发路径，不能绕过裁剪边界。
            bounds = frame.monitors[frame.monitor]
            width, height = frame.full_size or (frame.width, frame.height)
            ox, oy = frame.region[:2] if frame.region else (0, 0)
            dx, dy = x - bounds["left"], y - bounds["top"]
            if not (0 <= dx < bounds["width"] and 0 <= dy < bounds["height"]):
                raise ValueError("绝对坐标不在已观察的显示器内")
            x = math.ceil(dx * width / bounds["width"]) - ox
            y = math.ceil(dy * height / bounds["height"]) - oy
            if ((x + ox) * bounds["width"] // width, (y + oy) * bounds["height"] // height) != (dx, dy):
                raise ValueError("截图像素无法精确对应绝对坐标，请用 frame_ref 定位")
            params["x" + suffix], params["y" + suffix] = x, y
        if not (0 <= x < frame.width and 0 <= y < frame.height):
            raise ValueError("坐标超出截图原图尺寸")
        points.append((x, y))
    return tuple(points)


def _reference_lifetime() -> int:
    return max(5, min(600, get_config_int("operation_frame_max_age_seconds", 120)))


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
              expected: ScreenReadback | None) -> TargetPreview | None:
        if expected is None:
            return None
        original = expected.original
        if isinstance(original, CapturedFrame) and expected.points:
            boxes = [[x, y, 1, 1] for x, y in expected.points]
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


class DesktopTargets:
    """跟随桌面控制器的生命周期，有界、按调用来源核对。"""

    def __init__(self) -> None:
        self._items: dict[str, tuple[str, dict[str, Any]]] = {}

    def prepare(self, scope: str, action: str, params: dict[str, Any], *, guide_only: bool) -> ScreenReadback | None:
        """仅向本次调用的参数副本写入受信的内部字段，工作进程不接收原图或控件文本。"""
        binding = screen_binding()
        params["_guide"] = guide_only and action != "inspect"
        params["_settle_ms"] = get_config_int("operation_settle_ms", 450)
        original: CapturedFrame | WindowGeometry | None = None
        points: tuple[tuple[int, int], ...] = ()
        control_ref, frame_ref = params.get("control_ref"), params.get("frame_ref")
        if action in {"press", "focus"} or control_ref:
            if frame_ref or action not in {"press", "focus", "type"}:
                raise ValueError("控件引用仅用于 press/focus/type，不能与截图引用混用")
            target = self.lookup(scope, control_ref) if isinstance(control_ref, str) else None
            if not target:
                raise RuntimeError("请先用 desktop_inspect 获取当前可用控件引用")
            params["_control"] = target
            if anchor := target.get("screen_window"):
                original = WindowGeometry.from_anchor(anchor)
        elif frame_ref or (not binding and action in _POINTER_ACTIONS):
            frame = resolve_screen_frame(frame_ref or None)
            max_age = _reference_lifetime()
            if (frame is None or (binding and frame.window_binding != binding) or not frame.file_current()
                    or not 0 <= time.time() - frame.captured_at <= max_age):
                raise RuntimeError("截图引用已失效，请重新调用 vision_look")
            original, binding = frame, frame.window_binding
            points = _target_points(action, params, frame)
            patches = [frame.screen_sample.patch(x, y)[1].hex() for x, y in points] if frame.screen_sample else []
            params["_screen_frame"] = {
                "monitors": frame.monitors, "monitor": frame.monitor, "region": frame.region,
                "width": frame.width, "height": frame.height, "full_size": frame.full_size,
                "window": frame.window.anchor if frame.window else None, "expires": frame.captured_at + max_age,
                "patches": patches,
            }
        params["_binding"] = asdict(binding) if binding else None
        if binding and action != "inspect" and original is None:
            raise PermissionError("单窗口模式需要已分享窗口的截图或控件引用")
        if guide_only and action not in {"inspect", "key", "type", "hotkey"} and original is None:
            raise RuntimeError("只指路模式需要截图或控件定位")
        return ScreenReadback(original, points, params["_settle_ms"]) if original else None

    def clear(self) -> None:
        self._items.clear()

    def publish(self, scope: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        expiry = time.time() + _reference_lifetime()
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
