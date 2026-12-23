"""独立桌面工作进程；stdin 关闭或取消即停止，退出前释放本动作持有的输入。"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from contextlib import ExitStack, redirect_stdout
from typing import TYPE_CHECKING, Any

# 以脚本启动，避免导入实体包触发宿主注册与模型依赖。
from desktop_actions import TARGET_REFRESH, ActionStopped, DesktopActions
from desktop_native.controls import TargetChanged, inspect_controls, resolve
from desktop_platform import control_backend, require_input_access, window_anchor
from desktop_takeover import InputMonitor

if TYPE_CHECKING:
    from mss import MSS


class FrameChanged(Exception):
    """定位用的截屏几何信息已经失效。"""


class TargetCheck:
    """输入前和长动作中复核焦点，限制窗口查询频率。"""

    def __init__(self, frame: dict[str, Any]) -> None:
        self.window = frame["window"]
        self.expires = frame["expires"]
        self.last_checked = 0.0

    def __call__(self) -> None:
        if time.time() > self.expires:
            raise FrameChanged("截图引用已过期，请重新调用 vision_look")
        now = time.monotonic()
        if self.window and now - self.last_checked >= TARGET_REFRESH:
            if window_anchor() != self.window:
                raise FrameChanged("前台窗口或位置已变化，请重新调用 vision_look")
            self.last_checked = now


def map_frame_points(screen: MSS, action: str, params: dict[str, Any]) -> dict[str, Any]:
    """在首次输入前校验显示布局、截图像素尺寸和两个拖动端点。"""
    from core.display_layout import display_layout
    frame = params["_screen_frame"]
    monitors = display_layout(screen.monitors)
    if any("scale_percent" in m and m["scale_percent"] is None for m in monitors[1:]):
        raise FrameChanged("无法核实显示器缩放，请重新调用 vision_look")
    if monitors != frame["monitors"]:
        raise FrameChanged("显示器布局已变化，请重新调用 vision_look")
    bounds = monitors[frame["monitor"]]
    width, height = frame["width"], frame["height"]
    if action in {"type", "hotkey", "key"}:
        return params
    full_width, full_height = frame["full_size"] or (width, height)
    if width <= 0 or height <= 0 or screen.grab(bounds).size != (full_width, full_height):
        raise FrameChanged("截屏像素尺寸已变化，请重新调用 vision_look")
    offset_x, offset_y = frame["region"][:2] if frame["region"] else (0, 0)
    mapped = dict(params)
    for suffix in (("", "2") if action == "drag" else ("",)):
        x_key, y_key = "x" + suffix, "y" + suffix
        x, y = int(params.get(x_key, 0)), int(params.get(y_key, 0))
        if not (0 <= x < width and 0 <= y < height):
            raise ValueError("坐标超出截图原图尺寸")
        x = bounds["left"] + (offset_x + x) * bounds["width"] // full_width
        y = bounds["top"] + (offset_y + y) * bounds["height"] // full_height
        if not any(m["left"] <= x < m["left"] + m["width"] and
                   m["top"] <= y < m["top"] + m["height"] for m in monitors[1:]):
            raise ValueError("坐标位于显示器之间的空白区域")
        mapped[x_key], mapped[y_key] = x, y
    return mapped


def main() -> None:
    stop = threading.Event()
    done = threading.Event()
    protocol = sys.stdout

    def emit(payload: dict[str, Any]) -> None:
        print(json.dumps(payload, ensure_ascii=True), flush=True, file=protocol)

    def listen() -> None:
        sys.stdin.readline()
        stop.set()

    def watchdog() -> None:
        stop.wait()
        if not done.wait(2):
            os._exit(2)

    monitor = InputMonitor(stop)
    engine: DesktopActions | None = None
    action = ""
    semantic = False
    native_started = False
    outcome: dict[str, Any] = {"event": "result", "status": "failed", "input_released": False}
    try:
        request = json.loads(sys.stdin.readline())
        threading.Thread(target=listen, daemon=True).start()
        threading.Thread(target=watchdog, daemon=True).start()
        action, params = request["action"], request.get("params", {})
        semantic = action == "inspect" or "_control" in params
        with ExitStack() as resources, redirect_stdout(sys.stderr):
            screen = None
            if "_screen_frame" in params:
                # Windows 在 pyautogui 导入前建立与截屏端一致的 per-monitor DPI 模式。
                from mss import MSS
                screen = resources.enter_context(MSS())
            if action != "release":
                require_input_access()
            if action == "inspect":
                snapshot = inspect_controls(control_backend(resources), params["query"], params["limit"], stop.is_set)
                if stop.is_set():
                    raise ActionStopped
                outcome.update(status="completed", input_released=True, **snapshot)
                return
            if action not in {"probe", "release"} and request.get("takeover", True):
                monitor.start()
            if "_control" in params:
                backend = control_backend(resources)
                target = params["_control"]
                if action in {"press", "focus"}:
                    item = resolve(backend, target, action)
                    invoke = item.press if action == "press" else item.focus
                    if invoke is None:
                        raise TargetChanged("该控件不支持当前动作")
                    if stop.is_set():
                        raise ActionStopped
                    native_started = True
                    if not invoke():
                        raise RuntimeError("应用没有确认控件动作，请重新观察")
                    outcome.update(status="completed", input_released=True, completed=1, total=1)
                    return
            try:
                import pyautogui
            except Exception as exc:
                if sys.platform.startswith("linux") and not os.environ.get("DISPLAY"):
                    raise PermissionError("未连接 X11 桌面，请检查 DISPLAY；当前输入后端不支持纯 Wayland") from exc
                raise

            engine = DesktopActions(pyautogui, stop, emit)
            if action == "type":
                from desktop_platform import text_writer
                engine.write_text = text_writer(str(params.get("text", "")), resources)
            if action == "probe":
                outcome.update(status="completed", screen=list(pyautogui.size()))
            elif action == "release":
                engine.keys = params.get("held_keys", [])
                engine.buttons = params.get("held_buttons", [])
            else:
                if screen is not None:
                    params = map_frame_points(screen, action, params)
                    engine.check_target = TargetCheck(params["_screen_frame"])
                elif "_control" in params:
                    last_check = 0.0

                    def check_control() -> None:
                        nonlocal last_check
                        if time.monotonic() - last_check >= TARGET_REFRESH:
                            resolve(backend, target, action)
                            last_check = time.monotonic()

                    engine.check_target = check_control
                engine.run(action, params)
        outcome["status"] = "completed"
    except (FrameChanged, TargetChanged) as exc:
        outcome.update(status="failed" if engine and engine.started else "not_started", cause="state", error=str(exc))
    except PermissionError as exc:
        if engine is not None and engine.started:
            outcome.update(status="failed", cause="permission", error=str(exc))
        else:
            outcome.update(status="not_started", cause="permission", error=str(exc), input_released=True)
    except ActionStopped:
        outcome["status"] = "cancelled"
    except Exception as exc:
        outcome["error"] = (f"{type(exc).__name__}: 请核对当前应用的辅助功能支持与权限"
                            if semantic else f"{type(exc).__name__}: {exc}"[:300])
        outcome["cause"] = "param" if isinstance(exc, (ValueError, TypeError)) else "internal"
        if type(exc).__name__ == "FailSafeException":
            outcome.update(status="cancelled", takeover=True)
    finally:
        if engine is None and action and action != "release" and not native_started:
            outcome["input_released"] = True
        try:
            if engine is not None:
                engine.release()
                outcome.update(completed=engine.completed, total=engine.total, input_released=True)
        except Exception as exc:
            outcome.update(status="failed", error=f"输入释放失败: {exc}"[:300])
        monitor.close()
        outcome["takeover"] = bool(outcome.get("takeover")) or monitor.taken.is_set()
        outcome["input_outcome"] = (
            "completed" if outcome["status"] == "completed" else
            "not_started" if not native_started and (engine is None or not engine.started) else
            "partial" if outcome["status"] == "cancelled" or outcome.get("cause") == "state" else "unknown"
        )
        emit(outcome)
        done.set()


if __name__ == "__main__":
    main()
