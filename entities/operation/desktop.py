"""桌面独占执行、接管与停止确认；输入只在受管子进程中发生。

模型可见：有界进度、取消原因、释放状态及看屏事实；输入完成不代表业务目标完成。
Token：每次动作增加约 100–200 token 回执，无额外常驻历史。
缓存：仅工具结果和已有动态操作态势变化，不修改稳定前缀。
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from core.async_helper import wait_or_abort
from core.cancellation import ToolCancelled, get_execution_signal
from core.config import get_config_bool, get_config_int
from core.desktop_window import WindowBinding, active_window
from core.tool_context import request_trace
from core.tool_errors import ErrorCause, tool_error
from entities._sdk import (
    ScreenReadback,
    get_current_scope,
    restrict_screen,
    screen_binding,
    voice_desktop_turn,
)

from .desktop_actions import primary_modifier
from .desktop_process import InputPause, run_worker
from .desktop_takeover import automatic_takeover_supported
from .desktop_targets import DesktopTargets, TargetPreview

Observer = Callable[[dict[str, Any], ScreenReadback | None], Awaitable[dict[str, Any]]]


def runtime_ready() -> bool:
    return importlib.util.find_spec("pyautogui") is not None


def install_hint() -> str:
    return "桌面运行时不可用；请用 uv sync 同步依赖，并确认显示会话与辅助功能权限"


def failure(message: str, *, cause: ErrorCause = ErrorCause.STATE, **fields: Any) -> dict[str, Any]:
    return json.loads(tool_error(message, cause=cause, retryable=False, ok=False, **fields))


@dataclass
class ActiveAction:
    """一次输入及其验证共用的独占租约，不存储输入文本。"""

    operation_id: str
    scope: str
    run_id: str
    invalidate_targets: Callable[[], None]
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
        if self.stop.is_set():
            return
        self.reason = reason
        self.phase = "stopping"
        self.stop.set()
        self.invalidate_targets()


class DesktopController:
    """进程内唯一桌面所有者；拒绝排队，取消收束完成前不交出控制权。"""

    def __init__(self) -> None:
        self.active: ActiveAction | None = None
        self.human = False
        self.closed = False
        self.revision = 0
        self._probe: dict[str, Any] = {}
        self._probe_at = 0.0
        self._targets = DesktopTargets()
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
        if self.closed:
            return
        self.closed = True
        if self.active:
            self.active.cancel("系统正在关闭")
        else:
            self._reset_targets(screen_binding())

    async def close(self) -> None:
        self.quiesce()
        if self.active:
            await self.active.done.wait()

    def _reset_targets(self, binding: WindowBinding | None) -> None:
        """控制权或分享范围改变时，控件、指路预览和画面引用同步失效。"""
        self._targets.clear()
        self.preview = None
        restrict_screen(binding)

    async def change_policy(self, action: str, revision: int) -> dict[str, Any]:
        """仅 Web 用户可改变分享范围或退出只指路模式，拒绝并发中和过期的切换。"""
        if self.closed or self.active or revision != self.revision:
            return failure("桌面忙或状态已变化，先停止当前动作再切换", control=self.state())
        binding = screen_binding()
        if action == "pin":
            try:
                binding = await asyncio.to_thread(lambda: WindowBinding.bind(active_window()))
            except PermissionError as exc:
                return failure(str(exc), cause=ErrorCause.PERMISSION, control=self.state())
            if self.closed or self.active or revision != self.revision:
                return failure("选取期间桌面状态已变化，请重新选择", control=self.state())
        elif action == "unpin":
            binding = None
        elif action in {"guide", "execute"}:
            self.guide_only = action == "guide"
        else:
            return failure("未知的桌面模式", cause=ErrorCause.PARAM)
        self._reset_targets(binding)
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
            if action == "takeover":
                self.human = True
            if active:
                active.cancel("用户接管桌面" if action == "takeover" else "请求停止桌面操作")
        else:
            return failure("action 必须为 stop/takeover/release", cause=ErrorCause.PARAM)
        if not active:
            self._reset_targets(screen_binding())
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
        trace = request_trace()
        scope = (signal.scope if signal else "") or trace.get("scope", "") or get_current_scope()
        try:
            expected = self._targets.prepare(scope, action, params, guide_only=self.guide_only)
        except (ValueError, PermissionError, RuntimeError) as exc:
            cause = (ErrorCause.PARAM if isinstance(exc, ValueError) else
                     ErrorCause.PERMISSION if isinstance(exc, PermissionError) else ErrorCause.STATE)
            return failure(str(exc), cause=cause, status="not_started", input_outcome="not_started", completed=0)
        active = ActiveAction(uuid.uuid4().hex, scope, signal.run_id if signal else "",
                              invalidate_targets=lambda: self._reset_targets(screen_binding()))
        preview = TargetPreview.build(active.operation_id, action, params, expected)
        voice = None
        if action != "inspect" and not self.guide_only:
            try:
                voice = voice_desktop_turn(scope, trace.get("message_id", ""), active.run_id)
            except ValueError as exc:
                return failure(str(exc), status="not_started", input_outcome="not_started", completed=0)
            if voice:
                if not voice.attach(active.run_id, active.operation_id, active.cancel, active.set_paused,
                                    window=expected.window if expected else None):
                    return failure("原语音轮或目标窗口已变化，请重新观察后操作", status="not_started",
                                   input_outcome="not_started", completed=0)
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
            if not active.receipt.get("ok"):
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
            if data.get("takeover") and not self.human:
                self.human = True
                active.cancel("检测到用户输入，已接管桌面")

        watcher = asyncio.create_task(watch()) if signal is not None else None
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
            if params["_guide"] or action in {"inspect", "press", "focus"}:
                raw["input_released"] = True
            elif not raw.get("input_released"):
                raw["input_released"] = await self._recover_inputs(active)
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
                          "controls": self._targets.publish(active.scope, raw["controls"])}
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
                try:
                    observed, stopped = await wait_or_abort(observer(result, expected), active.stop)
                    if stopped:
                        result["verification"] = "cancelled"
                    elif observed is not None:
                        result = observed
                except Exception:
                    result["verification"] = "unavailable"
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
            if self.human and not active.stop.is_set():
                active.invalidate_targets()
            if watcher is not None:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)

    @staticmethod
    async def _recover_inputs(active: ActiveAction) -> bool:
        """仅补偿明确属于当前动作的按键，空记录无法证明失联时已松键。"""
        held = {key: active.progress.get(key, []) for key in ("held_keys", "held_buttons")}
        if not any(held.values()):
            return False
        try:
            released = await asyncio.wait_for(run_worker(
                "release", held, stop=asyncio.Event(), update=lambda _: None, takeover=False), 2)
        except Exception:
            return False
        return released.get("status") == "completed" and bool(released.get("input_released"))


_controller = DesktopController()


def get_controller() -> DesktopController:
    return _controller


async def run_action(action: str, params: dict[str, Any], observer: Observer | None = None) -> dict[str, Any]:
    return await get_controller().run(action, params, observer)
