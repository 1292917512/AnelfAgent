"""桌面独占执行、接管与停止确认；输入只在受管子进程中发生。

模型可见：有界进度、取消原因、释放状态及看屏事实；输入完成不代表业务目标完成。
Token：每次动作增加约 100–200 token 回执，无额外常驻历史。
缓存：仅工具结果和已有动态操作态势变化，不修改稳定前缀。
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import math
import sys
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from typing import Any

from core.cancellation import ToolCancelled, get_execution_signal
from core.config import get_config_bool, get_config_int
from core.desktop_window import WindowBinding, WindowGeometry, active_window
from core.tool_context import request_trace
from core.tool_errors import ErrorCause, tool_error
from entities._sdk import (
    CapturedFrame,
    ScreenReadback,
    get_current_scope,
    resolve_screen_frame,
    restrict_screen,
    screen_binding,
    voice_desktop_turn,
)

from .desktop_actions import primary_modifier
from .desktop_process import InputPause, run_worker
from .desktop_takeover import automatic_takeover_supported
from .desktop_targets import ControlTargets, TargetPreview

Observer = Callable[[dict[str, Any], ScreenReadback | None], Awaitable[dict[str, Any]]]
_POINTER_ACTIONS = {"click", "right_click", "double_click", "drag", "scroll"}


def _target_points(action: str, params: dict[str, Any], frame: CapturedFrame) -> tuple[tuple[int, int], ...]:
    """把输入、预览、操作前复核和事后回看统一到原图像素坐标。"""
    if action not in _POINTER_ACTIONS:
        return ()
    if frame.screen_sample is None:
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
        points.append((x, y))
    return tuple(points)


def runtime_ready() -> bool:
    return importlib.util.find_spec("pyautogui") is not None


def install_hint() -> str:
    return "桌面运行时不可用；请用 uv sync 同步依赖，并确认显示会话与辅助功能权限"


def _reference_lifetime() -> int:
    return max(5, min(600, get_config_int("operation_frame_max_age_seconds", 120)))


def failure(message: str, *, cause: ErrorCause = ErrorCause.STATE, **fields: Any) -> dict[str, Any]:
    return json.loads(tool_error(message, cause=cause, retryable=False, ok=False, **fields))


@dataclass
class ActiveAction:
    """一次输入及其验证共用的独占租约，不存储输入文本。"""

    operation_id: str
    scope: str
    run_id: str
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    done: asyncio.Event = field(default_factory=asyncio.Event)
    reason: str = ""
    phase: str = "starting"
    progress: dict[str, Any] = field(default_factory=lambda: {"completed": 0, "total": 0})
    receipt: dict[str, Any] = field(default_factory=dict)
    owner_stop_requested: bool = False
    pause: InputPause = field(default_factory=InputPause)
    report: Callable[[int, int, bool], None] | None = None

    def send_progress(self) -> None:
        if self.report and not self.stop.is_set():
            self.report(self.progress["completed"], self.progress["total"], self.phase == "verifying")

    def set_paused(self, paused: bool) -> None:
        if not self.stop.is_set() and self.phase != "verifying":
            self.pause.set(paused)
            self.phase = "paused" if paused else "running"

    def cancel(self, reason: str) -> None:
        if not self.stop.is_set():
            self.reason = reason
        self.phase = "stopping"
        self.stop.set()


class DesktopController:
    """进程内唯一桌面所有者；拒绝排队，取消收束完成前不交出控制权。"""

    def __init__(self) -> None:
        self.active: ActiveAction | None = None
        self.human = False
        self.closed = False
        self.revision = 0
        self._probe: dict[str, Any] = {}
        self._probe_at = 0.0
        self._targets = ControlTargets()
        self.guide_only = False
        self.preview: TargetPreview | None = None

    def state(self) -> dict[str, Any]:
        active = self.active
        return {"state": active.phase if active else ("human" if self.human else "idle"),
                "human": self.human, "revision": self.revision,
                "guide_only": self.guide_only, "window_only": screen_binding() is not None,
                "preview": self.preview.describe() if self.preview else None,
                "platform": sys.platform, "primary_modifier": primary_modifier(sys.platform),
                "automatic_takeover": get_config_bool("operation_user_takeover", True) and automatic_takeover_supported(),
                "active": {"operation_id": active.operation_id, "scope": active.scope, "run_id": active.run_id,
                           "completed": active.progress["completed"], "total": active.progress["total"]} if active else None}

    def quiesce(self) -> None:
        self.closed = True
        self.preview = None
        self._targets.clear()
        if self.active:
            self.active.cancel("系统正在关闭")

    async def close(self) -> None:
        self.quiesce()
        if self.active:
            await self.active.done.wait()

    async def change_policy(self, action: str, revision: int) -> dict[str, Any]:
        """仅 Web 用户可改变分享范围或退出只指路模式，拒绝并发中和过期的切换。"""
        if self.closed or self.active or revision != self.revision:
            return failure("桌面忙或状态已变化，先停止当前动作再切换", control=self.state())
        if action == "pin":
            try:
                binding = await asyncio.to_thread(lambda: WindowBinding.bind(active_window()))
            except PermissionError as exc:
                return failure(str(exc), cause=ErrorCause.PERMISSION, control=self.state())
            if self.closed or self.active or revision != self.revision:
                return failure("选取期间桌面状态已变化，请重新选择", control=self.state())
            restrict_screen(binding)
        elif action == "unpin":
            restrict_screen(None)
        elif action in {"guide", "execute"}:
            self.guide_only = action == "guide"
            restrict_screen(screen_binding())
        else:
            return failure("未知的桌面模式", cause=ErrorCause.PARAM)
        self._targets.clear()
        self.preview = None
        self.revision += 1
        return {"ok": True, "control": self.state()}

    async def control(self, action: str, revision: int) -> dict[str, Any]:
        if revision != self.revision:
            return failure("桌面状态已变化，请重新查询后控制", control=self.state())
        active = self.active
        if action == "release":
            if active:
                return failure("仍在收束桌面动作，不能交回控制权", control=self.state())
            self.human = False
        elif action in {"stop", "takeover"}:
            self._targets.clear()
            self.preview = None
            if action == "takeover":
                self.human = True
            if active:
                active.cancel("用户接管桌面" if action == "takeover" else "请求停止桌面操作")
        else:
            return failure("action 必须为 stop/takeover/release", cause=ErrorCause.PARAM)
        restrict_screen(screen_binding())
        self.revision += 1
        if active:
            await self._stop_owner(active)
            await active.done.wait()
        return {"ok": True, "control": self.state(), "receipt": active.receipt if active else None}

    async def _stop_owner(self, active: ActiveAction) -> None:
        if active.run_id and not active.owner_stop_requested:
            active.owner_stop_requested = True
            from entities._sdk import request_execution_stop
            await request_execution_stop(scope=active.scope, run_id=active.run_id, reason=active.reason)

    async def probe(self) -> dict[str, Any]:
        if time.monotonic() - self._probe_at < 30 and self._probe.get("available"):
            return self._probe
        try:
            result = await asyncio.wait_for(run_worker("probe", {}, stop=asyncio.Event(), update=lambda _: None), 3)
            self._probe = {"available": result.get("status") == "completed", "screen": result.get("screen"),
                           "hint": result.get("error", "")}
        except Exception:
            self._probe = {"available": False, "screen": None, "hint": install_hint()}
        self._probe_at = time.monotonic()
        return self._probe

    async def run(self, action: str, params: dict[str, Any], observer: Observer | None = None) -> dict[str, Any]:
        signal = get_execution_signal()
        if self.closed or self.human or self.active or (signal and signal.cancelled):
            return failure("桌面关闭、被占用、由用户接管或执行已停止；请先查询 operation_status",
                           status="not_started", input_outcome="not_started", control=self.state())
        if not self.guide_only and action not in {"inspect", "press", "focus"} and not runtime_ready():
            return failure(install_hint(), status="not_started", input_outcome="not_started", missing_runtime=True)
        params = {k: v for k, v in params.items() if not k.startswith("_")}
        binding = screen_binding()
        params["_binding"] = asdict(binding) if binding else None
        params["_guide"] = self.guide_only and action != "inspect"
        params["_settle_ms"] = get_config_int("operation_settle_ms", 450)
        scope = (signal.scope if signal else "") or request_trace().get("scope", "") or get_current_scope()
        control_ref = params.get("control_ref")
        if action in {"press", "focus"} or control_ref:
            if params.get("frame_ref") or action not in {"press", "focus", "type"}:
                return failure("控件引用仅用于 press/focus/type，不能与截图引用混用", cause=ErrorCause.PARAM,
                               status="not_started", input_outcome="not_started")
            target = self._targets.lookup(scope, control_ref) if isinstance(control_ref, str) else None
            if not target:
                return failure("请先用 desktop_inspect 获取当前可用控件引用", status="not_started",
                               input_outcome="not_started", completed=0)
            params["_control"] = target
        original: CapturedFrame | WindowGeometry | None = None
        points: tuple[tuple[int, int], ...] = ()
        if "_control" in params and (anchor := params["_control"].get("screen_window")):
            original = WindowGeometry.from_anchor(anchor)
        if params.get("frame_ref") or (not binding and action in _POINTER_ACTIONS):
            frame = resolve_screen_frame(params.get("frame_ref") or None)
            max_age = _reference_lifetime()
            if (frame is None or frame.isolated_window != bool(binding) or not frame.file_current()
                    or not 0 <= time.time() - frame.captured_at <= max_age):
                return failure("截图引用已失效，请重新调用 vision_look", status="not_started",
                               input_outcome="not_started", completed=0)
            original = frame
            try:
                points = _target_points(action, params, frame)
                patches = [frame.screen_sample.patch(x, y)[1].hex() for x, y in points] if frame.screen_sample else []
            except ValueError as exc:
                return failure(str(exc), status="not_started", input_outcome="not_started", completed=0)
            params["_screen_frame"] = {
                "monitors": frame.monitors, "monitor": frame.monitor, "region": frame.region,
                "width": frame.width, "height": frame.height, "full_size": frame.full_size,
                "window": frame.window.anchor if frame.window else None, "expires": frame.captured_at + max_age,
                "patches": patches,
            }
        if binding and action != "inspect" and original is None:
            return failure("单窗口模式需要已分享窗口的截图或控件引用", cause=ErrorCause.PERMISSION,
                           status="not_started", input_outcome="not_started", completed=0)
        if self.guide_only and action not in {"inspect", "key", "type", "hotkey"} and original is None:
            return failure("只指路模式需要截图或控件定位", status="not_started", input_outcome="not_started")
        active = ActiveAction(uuid.uuid4().hex, scope, signal.run_id if signal else "")
        expected = ScreenReadback(original, points, params["_settle_ms"]) if original else None
        preview = TargetPreview.build(active.operation_id, action, params, original)
        voice = None
        if action != "inspect" and not self.guide_only:
            try:
                voice = voice_desktop_turn(scope, request_trace().get("message_id", ""), active.run_id)
            except ValueError as exc:
                return failure(str(exc), status="not_started", input_outcome="not_started", completed=0)
            if voice and voice.shortcut:
                window = original.window if isinstance(original, CapturedFrame) else original
                if voice.shortcut.window != window:
                    return failure("目标不属于口令指定的原窗口，请重新观察", status="not_started",
                                   input_outcome="not_started", completed=0)
            if voice and not voice.attach(active.run_id, active.operation_id, active.cancel, active.set_paused):
                return failure("原语音轮已停止或被取代，请重新观察后操作", status="not_started",
                               input_outcome="not_started", completed=0)
            if voice:
                active.report = voice.progress
        self.active = active
        self.preview = preview
        self.revision += 1
        task = asyncio.create_task(self._perform(active, action, params, observer, expected))
        cancelled = False
        try:
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    cancelled = True
                    active.cancel(signal.reason if signal and signal.cancelled else "调用已取消或超时")
            result = task.result()
            if cancelled:
                raise ToolCancelled(json.dumps(result, ensure_ascii=False))
            return result
        finally:
            self.active = None
            if not active.receipt.get("ok") or active.stop.is_set():
                self.preview = None
            self.revision += 1
            active.done.set()
            if voice:
                voice.finish(active.operation_id, active.receipt)

    async def _perform(self, active: ActiveAction, action: str, params: dict[str, Any],
                       observer: Observer | None, expected: ScreenReadback | None) -> dict[str, Any]:
        signal = get_execution_signal()

        async def watch() -> None:
            if signal is not None:
                await signal.wait()
                active.cancel(signal.reason or "执行已停止")

        def update(data: dict[str, Any]) -> None:
            active.progress.update(data)
            if "completed" in data:
                active.send_progress()
            if data.get("takeover"):
                self._targets.clear()
                restrict_screen(screen_binding())
                self.human = True
                active.cancel("检测到用户输入，已接管桌面")

        watcher = asyncio.create_task(watch())
        budget = get_config_int("operation_action_timeout_seconds", 30)
        timer = asyncio.get_running_loop().call_later(
            min(6, budget) if action == "inspect" else budget, active.cancel, "桌面动作超时")
        active.phase = "paused" if active.pause.paused else "running"
        try:
            try:
                raw = await run_worker(action, params, stop=active.stop, update=update, pause=active.pause,
                                       takeover=get_config_bool("operation_user_takeover", True))
            except Exception as exc:
                raw = {"status": "unknown", "input_released": False, "error": str(exc)[:300]}
            if action in {"inspect", "press", "focus"}:
                raw["input_released"] = True
            elif not raw.get("input_released"):
                try:
                    released = await asyncio.wait_for(run_worker(
                        "release", {key: active.progress.get(key, []) for key in ("held_keys", "held_buttons")},
                        stop=asyncio.Event(), update=lambda _: None, takeover=False), 2)
                    raw["input_released"] = released.get("input_released", False)
                except Exception:
                    raw["input_released"] = False
            status = "cancelled" if active.stop.is_set() else raw.get("status", "unknown")
            result: dict[str, Any] = {
                "ok": status == "completed", "status": status, "operation_id": active.operation_id,
                "completed": active.progress["completed"], "total": active.progress["total"],
                "process_stopped": True, "input_released": bool(raw.get("input_released")),
                "input_outcome": raw.get("input_outcome", active.progress.get("input_outcome", raw.get("status", "unknown"))),
                "verification": "skipped", "effect": raw.get("effect", "unknown"),
                "evidence": raw.get("evidence", "none"),
            }
            if not result["input_released"]:
                self.human = True
                if result["ok"]:
                    result.update(ok=False, status="unknown")
                    raw["error"] = "无法确认输入已释放，请人工接管并检查设备状态"
            if action == "inspect" and result["ok"]:
                result = {"ok": True, "backend": raw["backend"], "truncated": raw["truncated"],
                          "controls": self._targets.publish(active.scope, raw["controls"], _reference_lifetime())}
            elif result["ok"] and params["_guide"]:
                result.update(status="preview", effect="preview", input_outcome="not_started",
                              result="只指路，未发送任何输入。请向用户说明目标和操作方法",
                              target=self.preview.describe() if self.preview else None)
            elif not result["ok"]:
                cause = (ErrorCause.TIMEOUT if active.reason == "桌面动作超时" else
                         ErrorCause.USER_CANCEL if active.stop.is_set() else ErrorCause(raw.get("cause", "internal")))
                result.update(failure(active.reason or raw.get("error") or "桌面执行结果未知",
                                      cause=cause,
                                      hint=("可用 vision_look 观察当前窗口" if action == "inspect" else
                                            "先看屏核对部分结果，再由 AI 决定后续动作；不要直接重放")))
            else:
                result["result"] = ("已核实目标控件或指针状态" if result["effect"] == "confirmed"
                                    else "输入步骤已发出，目标效果需核对。先观察再决定后续动作，禁止直接重放")
            if observer and not params["_guide"] and result["ok"] and not active.stop.is_set():
                active.phase = "verifying"
                active.send_progress()
                observing = asyncio.ensure_future(observer(result, expected))
                stopping = asyncio.create_task(active.stop.wait())
                try:
                    completed, _ = await asyncio.wait({observing, stopping}, return_when=asyncio.FIRST_COMPLETED)
                    if observing in completed:
                        try:
                            result = observing.result()
                        except Exception:
                            result["verification"] = "unavailable"
                    else:
                        result["verification"] = "cancelled"
                finally:
                    for pending in (observing, stopping):
                        if not pending.done():
                            pending.cancel()
                    await asyncio.gather(observing, stopping, return_exceptions=True)
            if active.stop.is_set() and result.get("ok"):
                result.update(failure(active.reason, cause=ErrorCause.USER_CANCEL,
                                      status="cancelled", hint="输入可能已全部发出，先核对目标状态再继续"))
            if result.get("ok") and result.get("evidence") in {"focus", "toggle", "position"} and (
                    result.get("effect") == "unchanged"):
                result.update(outcome="incomplete", retryable=False, result="已发出输入，未观察到预期状态。重新定位后再决定")
            active.receipt = result
            if self.human and active.reason:
                await self._stop_owner(active)
            return result
        except Exception as exc:
            self.human = True
            active.receipt = failure(f"桌面执行故障: {type(exc).__name__}: {exc}",
                                     cause=ErrorCause.INTERNAL, status="unknown", process_stopped=True,
                                     completed=active.progress["completed"], total=active.progress["total"],
                                     input_released=False, verification="skipped")
            return active.receipt
        finally:
            timer.cancel()
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)


_controller = DesktopController()


def get_controller() -> DesktopController:
    return _controller


async def run_action(action: str, params: dict[str, Any], observer: Observer | None = None) -> dict[str, Any]:
    return await get_controller().run(action, params, observer)
