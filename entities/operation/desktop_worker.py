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
from desktop_actions import TARGET_REFRESH, ActionStopped, DesktopActions, await_input
from desktop_native.controls import Control, TargetChanged, inspect_controls, read_effect, resolve
from desktop_native.text import InputReleaseError
from desktop_platform import control_backend, require_input_access, window_anchor
from desktop_takeover import InputMonitor

from core.desktop_window import WindowBinding, WindowGeometry

if TYPE_CHECKING:
    from mss import MSS


class FrameChanged(Exception):
    """定位用的截屏几何信息已经失效。"""


def shared_window(binding: WindowBinding) -> WindowGeometry:
    anchor = window_anchor()
    return binding.require(WindowGeometry.from_anchor(anchor) if anchor else None)


def require_local_keys(action: str, params: dict[str, Any]) -> None:
    """限定窗口时不开放系统级组合键和多媒体按键。"""
    if action not in {"key", "hotkey"}:
        return
    keys = str(params.get("keys", "")).lower().replace(" ", "")
    local = {"left", "right", "up", "down", "tab", "enter", "esc", "space", "backspace", "delete",
             "home", "end", "pageup", "pagedown"}
    if (keys in local or (len(keys) == 1 and keys.isascii() and keys.isalnum())
            or keys in {"primary+" + key for key in ("a", "c", "v", "x", "z", "y", "s", "f", "shift+z")}):
        return
    raise PermissionError("当前按键超出单窗口模式允许的范围")


class TargetCheck:
    """输入前和长动作中复核焦点，限制窗口查询频率。"""

    def __init__(self, frame: dict[str, Any], binding: WindowBinding | None = None) -> None:
        self.window = frame["window"]
        self.binding = binding
        self.expires = frame["expires"]
        self.last_checked = 0.0

    def __call__(self) -> None:
        if time.time() > self.expires:
            raise FrameChanged("截图引用已过期，请重新调用 vision_look")
        now = time.monotonic()
        if self.binding and shared_window(self.binding).anchor != self.window:
            raise FrameChanged("分享窗口已移动，请重新观察")
        if self.window and not self.binding and now - self.last_checked >= TARGET_REFRESH:
            if window_anchor() != self.window:
                raise FrameChanged("前台窗口或位置已变化，请重新调用 vision_look")
            self.last_checked = now


def map_frame_points(screen: MSS, action: str, params: dict[str, Any],
                     binding: WindowBinding | None = None) -> dict[str, Any]:
    """在首次输入前校验显示布局、截图像素尺寸和两个拖动端点。"""
    from core.display_layout import display_layout
    from core.screen_sample import grab_patch, patch_area, patch_changed, sample_bgrx
    from core.window_capture import capture_window, point_in_window
    frame = params["_screen_frame"]
    monitors = display_layout(screen.monitors)
    if any("scale_percent" in m and m["scale_percent"] is None for m in monitors[1:]):
        raise FrameChanged("无法核实显示器缩放，请重新调用 vision_look")
    if monitors != frame["monitors"]:
        raise FrameChanged("显示器布局已变化，请重新调用 vision_look")
    bounds = monitors[frame["monitor"]]
    window = shared_window(binding) if binding else None
    if window:
        if window.anchor != frame["window"]:
            raise FrameChanged("分享窗口已移动或切换，请重新观察")
        bounds = {"left": window.left, "top": window.top, "width": window.width, "height": window.height}
    width, height = frame["width"], frame["height"]
    if action in {"type", "hotkey", "key"}:
        return params
    full_width, full_height = frame["full_size"] or (width, height)
    size = full_width, full_height
    # 缩放截图须以实际整图尺寸验证比例。拖动的两个端点从同一帧读取。
    shot = None
    if window:
        shot = capture_window(window)
    elif action in {"drag", "move"} or size != (bounds["width"], bounds["height"]):
        shot = screen.grab(bounds)
    if width <= 0 or height <= 0 or (shot is not None and shot.size != size):
        raise FrameChanged("截屏像素尺寸已变化，请重新调用 vision_look")
    offset_x, offset_y = frame["region"][:2] if frame["region"] else (0, 0)
    mapped = dict(params)
    for index, suffix in enumerate(("", "2") if action == "drag" else ("",)):
        x_key, y_key = "x" + suffix, "y" + suffix
        x, y = int(params.get(x_key, 0)), int(params.get(y_key, 0))
        if not (0 <= x < width and 0 <= y < height):
            raise ValueError("坐标超出截图原图尺寸")
        if action != "move":
            rect = patch_area(width, height, x, y)
            left, top, w, h = rect
            area = offset_x + left, offset_y + top, w, h
            if shot is None:
                try:
                    current = grab_patch(screen, bounds, area)
                except RuntimeError as exc:
                    raise FrameChanged(str(exc)) from exc
            else:
                current = sample_bgrx(shot.raw, size, area)
            reference = bytes.fromhex(frame["patches"][index])
            if len(reference) != len(current) or patch_changed(reference, current, rect, x, y):
                raise FrameChanged("目标区域已变化，已停止操作。请重新调用 vision_look 定位")
        x = bounds["left"] + (offset_x + x) * bounds["width"] // full_width
        y = bounds["top"] + (offset_y + y) * bounds["height"] // full_height
        if not any(m["left"] <= x < m["left"] + m["width"] and
                   m["top"] <= y < m["top"] + m["height"] for m in monitors[1:]):
            raise ValueError("坐标位于显示器之间的空白区域")
        if window and not point_in_window(window, x, y):
            raise FrameChanged("目标位置被遮挡或已超出分享窗口，请重新观察")
        mapped[x_key], mapped[y_key] = x, y
    return mapped


def main() -> None:
    stop = threading.Event()
    paused = threading.Event()
    done = threading.Event()
    protocol = sys.stdout

    def emit(payload: dict[str, Any]) -> None:
        print(json.dumps(payload, ensure_ascii=True), flush=True, file=protocol)

    def listen() -> None:
        try:
            for line in sys.stdin:
                control = json.loads(line)
                if control.get("cancel") or type(control.get("pause")) is not bool:
                    break
                if control["pause"]:
                    paused.set()
                else:
                    paused.clear()
        finally:
            stop.set()

    def watchdog() -> None:
        stop.wait()
        if not done.wait(2):
            os._exit(2)

    monitor = InputMonitor(stop)
    engine: DesktopActions | None = None
    action = ""
    semantic = False
    guide = False
    native_started = False
    text_released = True
    outcome: dict[str, Any] = {"event": "result", "status": "failed", "input_released": False}
    try:
        request = json.loads(sys.stdin.readline())
        if request.get("paused"):
            paused.set()
        threading.Thread(target=listen, daemon=True).start()
        threading.Thread(target=watchdog, daemon=True).start()
        action, params = request["action"], request.get("params", {})
        guide = bool(params.get("_guide"))
        binding = WindowBinding(**params["_binding"]) if params.get("_binding") else None
        semantic = action == "inspect" or "_control" in params
        with ExitStack() as resources, redirect_stdout(sys.stderr):
            screen = None
            if "_screen_frame" in params:
                # Windows 在 pyautogui 导入前建立与截屏端一致的 per-monitor DPI 模式。
                from mss import MSS
                screen = resources.enter_context(MSS())
            if action != "release" and (not guide or "_control" in params):
                require_input_access()
            if binding:
                shared_window(binding)
                require_local_keys(action, params)
                if action != "inspect" and "_screen_frame" not in params and "_control" not in params:
                    raise PermissionError("单窗口模式不接受无引用动作")
            if action == "inspect":
                backend = control_backend(resources)
                anchor = shared_window(binding).anchor if binding else window_anchor()
                matched = anchor is not None and backend.matches_window(anchor)
                if binding and not matched:
                    raise PermissionError("无法确认控件属于分享窗口")
                snapshot = inspect_controls(backend, params["query"], params["limit"], stop.is_set)
                if anchor and anchor != (shared_window(binding).anchor if binding else window_anchor()):
                    raise TargetChanged("读取控件期间前台窗口已变化，请重新调用 desktop_inspect")
                if matched:
                    for row in snapshot["controls"]:
                        row["_target"]["screen_window"] = anchor
                if stop.is_set():
                    raise ActionStopped
                outcome.update(status="completed", input_released=True, **snapshot)
                return
            if not guide and action not in {"probe", "release"} and request.get("takeover", True):
                monitor.start()
            if "_control" in params:
                backend = control_backend(resources)
                target = params["_control"]

                def resolve_target() -> Control:
                    item = resolve(backend, target, action)
                    if binding and shared_window(binding).anchor != target.get("screen_window"):
                        raise TargetChanged("控件不属于分享窗口")
                    if target.get("screen_window") and target["screen_window"] != window_anchor():
                        raise TargetChanged("控件所在窗口已变化，请重新调用 desktop_inspect")
                    return item

                if action in {"press", "focus"} and not guide:
                    while True:
                        await_input(stop, paused)
                        item = resolve_target()
                        if not paused.is_set():
                            break
                    invoke = item.press if action == "press" else item.focus
                    if invoke is None:
                        raise TargetChanged("该控件不支持当前动作")
                    if stop.is_set():
                        raise ActionStopped
                    native_started = True
                    if not invoke():
                        raise RuntimeError("应用没有确认控件动作，请重新观察")
                    outcome.update(status="completed", input_released=True, completed=1, total=1)
                    emit({"event": "progress", "completed": 1, "total": 1, "input_outcome": "completed"})
                    outcome.update(read_effect(backend, target, action, stop.wait, params["_settle_ms"]))
                    return
            if guide:
                if "_control" in params:
                    resolve_target()
                elif screen is not None:
                    map_frame_points(screen, action, params, binding)
                    TargetCheck(params["_screen_frame"], binding)()
                elif action not in {"key", "type", "hotkey"}:
                    raise TargetChanged("缺少指路所需的定位引用")
                outcome.update(status="completed", input_released=True)
                return
            keyboard_window = (window_anchor() if action in {"type", "key", "hotkey"}
                               and screen is None and "_control" not in params else None)
            try:
                import pyautogui
            except Exception as exc:
                if sys.platform.startswith("linux") and not os.environ.get("DISPLAY"):
                    raise PermissionError("未连接 X11 桌面，请检查 DISPLAY；当前输入后端不支持纯 Wayland") from exc
                raise

            engine = DesktopActions(pyautogui, stop, emit, paused)
            if action == "type":
                from desktop_platform import text_writer
                engine.write_text = text_writer(str(params.get("text", "")), resources)
            if action == "probe":
                outcome.update(status="completed", screen=list(pyautogui.size()))
            elif action == "release":
                engine.keys = params.get("held_keys", [])
                engine.buttons = params.get("held_buttons", [])
            else:
                await_input(stop, paused)
                if screen is not None:
                    source = params
                    params = map_frame_points(screen, action, source, binding)
                    target_check = TargetCheck(params["_screen_frame"], binding)
                    engine.check_target = target_check

                    def check_pointer() -> None:
                        # MSS 按实例缓存布局。移动、暂停或第一次点击后重新枚举显示器，复用原图基准。
                        with MSS() as current:
                            map_frame_points(current, action, source, binding)
                        if tuple(pyautogui.position()) != (params["x"], params["y"]):
                            raise FrameChanged("鼠标未到达目标位置，请重新观察")
                        target_check.last_checked = 0

                    engine.check_pointer = check_pointer
                elif "_control" in params:
                    last_check = 0.0

                    def check_control() -> None:
                        nonlocal last_check
                        if binding or time.monotonic() - last_check >= TARGET_REFRESH:
                            resolve_target()
                            last_check = time.monotonic()

                    engine.check_target = check_control
                elif keyboard_window:
                    engine.check_target = TargetCheck({"window": keyboard_window, "expires": float("inf")})
                engine.run(action, params)
                if action == "move":
                    reached = tuple(pyautogui.position()) == (params["x"], params["y"])
                    outcome.update(effect="confirmed" if reached else "unchanged", evidence="position")
        outcome["status"] = "completed"
    except (FrameChanged, TargetChanged) as exc:
        outcome.update(status="failed" if engine and engine.started else "not_started", cause="state", error=str(exc))
    except PermissionError as exc:
        text_released = not isinstance(exc, InputReleaseError)
        if engine is not None and engine.started:
            outcome.update(status="failed", cause="permission", error=str(exc))
        else:
            outcome.update(status="not_started", cause="permission", error=str(exc))
    except ActionStopped:
        outcome.update(status="cancelled", cause="user_cancel", error="输入已中断，释放已按下的键")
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
                outcome.update(completed=engine.completed, total=engine.total, input_released=text_released)
        except Exception as exc:
            outcome.update(status="failed", error=f"输入释放失败: {exc}"[:300])
        monitor.close()
        outcome["takeover"] = bool(outcome.get("takeover")) or monitor.taken.is_set()
        outcome["input_outcome"] = (
            "not_started" if guide else
            "completed" if outcome["status"] == "completed" else
            "not_started" if not native_started and (engine is None or not engine.started) else
            "partial" if outcome["status"] == "cancelled" or outcome.get("cause") == "state" else "unknown"
        )
        emit(outcome)
        done.set()


if __name__ == "__main__":
    main()
