"""主对话的会话模型与回复档位。

模型看到：每轮采用已并入来信的选择和本模型适用的档位、温度，任务与反思不读取会话偏好。
Token 影响：只在回复准备阶段请求一次难度判断，后续轮次只读内存。
缓存影响：偏好按会话和当前回复隔离，不进入历史、工具或提示词。
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from agent.judgment.reply_effort import ReplyEffortPlan
from agent.llm.llm_client import LLMClient
from agent.llm.model_router import Requirements
from agent.llm.providers.speed import SpeedChoice
from agent.llm.reasoning import CANONICAL_EFFORTS
from agent.llm.reply_reasoning import ReplyPreference, ReplyPreferencePatch
from agent.mind.model_route import execution_client, reply_pin, reply_selection, runtime_router, task_model
from core.log import log

if TYPE_CHECKING:
    from agent.mind.model_route import ModelRuntime
    from agent.mind.prefrontal_cortex import PrefrontalCortex


def _suggested_level(suggestion: str, levels: tuple[str, ...], default: str) -> str:
    """建议只能单向调整，例如高档建议不能调低已配置的更高档位。"""
    if suggestion == "high":
        target = next((v for v in ("high", "xhigh", "max") if v in levels), "")
    elif suggestion == "low":
        target = next((v for v in ("low", "minimal", "off") if v in levels), "")
    else:
        return ""
    if not target or default not in levels:
        return target
    delta = CANONICAL_EFFORTS.index(target) - CANONICAL_EFFORTS.index(default)
    if (suggestion == "high" and delta > 0) or (suggestion == "low" and delta < 0):
        return target
    return ""


@dataclass(slots=True)
class _Reply:
    model_id: str = ""
    preference: ReplyPreference | None = None
    plan: ReplyEffortPlan | None = None

    def bind(self, client: LLMClient, preference: ReplyPreference | None, *, preparing: bool = False) -> None:
        """选择跟随实际客户端，首轮判断不能沿用到另一模型。"""
        cfg = client.config
        if cfg.name != self.model_id:
            self.plan = None
        self.model_id = cfg.name
        self.preference = preference if preference and preference.model_id == cfg.name else None
        if preparing:
            effort = self.preference.effort if self.preference else "inherit"
            automatic = cfg.reply_reasoning_auto if effort in ("auto", "inherit") else effort == "session_auto"
            self.plan = ReplyEffortPlan() if automatic and len(client.reply_efforts.levels) >= 2 else None

    def speed(self, client: LLMClient) -> str | None:
        current = self.preference
        if not current or (current.speed_scope and current.speed_scope != client.speed_scope):
            return None
        return current.speed

    def select(self, client: LLMClient, number: int) -> ReplyPreference | None:
        """手动优先。关闭、过期或切换模型时不传覆盖，让实际客户端解析自己的默认值。"""
        cfg = client.config
        if cfg.name != self.model_id:
            return None
        if self.preference is not None:
            if self.preference.effort == "model":
                return None
            if self.preference.effort not in ("auto", "inherit", "session_auto"):
                return self.preference if self.preference.effort in client.reply_efforts.levels else None
        auto = self.preference and self.preference.effort == "session_auto"
        if self.plan is None or not (auto or cfg.reply_reasoning_auto) or number > cfg.reply_reasoning_auto_rounds:
            return None
        levels = client.reply_efforts.levels
        if len(levels) < 2:
            return None
        level = _suggested_level(self.plan.suggestion, levels, cfg.reasoning_effort)
        return ReplyPreference(model_id=self.model_id, effort=level) if level else None


class ReplyReasoning:
    """由 Mind 持有，仅在回复存活期间登记对应会话，不持久化临时选择。"""

    def __init__(self, pfc: PrefrontalCortex) -> None:
        self._pfc = pfc
        self._active: dict[str, _Reply] = {}

    @contextmanager
    def turn(self, scope: str, client: object, preference: ReplyPreference | None) -> Iterator[ReplyEffortPlan | None]:
        """同一会话从认领到回复循环共享一次选择，直接进入循环时由调用方持有。"""
        current = self._active.get(scope)
        if current is not None:
            yield current.plan
            return
        if not isinstance(client, LLMClient):
            yield None
            return
        reply = _Reply()
        reply.bind(client, preference, preparing=True)
        self._active[scope] = reply
        try:
            yield reply.plan
        finally:
            if self._active.get(scope) is reply:
                del self._active[scope]

    def accept_inputs(
        self, scope: str, runtime: ModelRuntime, row_ids: frozenset[int], *, preparing: bool = False,
    ) -> ReplyEffortPlan | None:
        """在装配本批媒体前同步实际接收的会话选择，不改变在途请求和其他会话。"""
        reply = self._active.get(scope)
        if reply is None:
            return None
        pending = self._pfc.get_pending_signal(scope) if row_ids else None
        item = pending.reply_input(row_ids) if pending else None
        if item:
            return self.select_input(scope, runtime, item.reply_reasoning, preparing=preparing)
        return reply.plan

    def select_input(
        self, scope: str, runtime: ModelRuntime, preference: ReplyPreference | None, *, preparing: bool,
    ) -> ReplyEffortPlan | None:
        """一条有效来信同时决定模型和档位。缺省选择恢复跟随路由。"""
        reply = self._active.get(scope)
        if reply is None:
            return None
        selected = reply_selection(scope)
        if selected:
            selected.model_id = reply_pin(preference)
            client = execution_client(runtime, purpose="reply", warn=True)
            if isinstance(client, LLMClient):
                reply.bind(client, preference, preparing=preparing)
        return reply.plan

    def update(self, scope: str, model_id: str, effort: str | None) -> None:
        self.patch(scope, model_id, ReplyPreferencePatch(effort=effort))

    def patch(self, scope: str, model_id: str, change: ReplyPreferencePatch) -> None:
        """同步当前与排队中的同模型偏好。空闲时不为后续会话留下状态。"""
        initial = change.apply(model_id, None)
        reply = self._active.get(scope)
        if reply is not None and reply.model_id == model_id:
            reply.preference = change.apply(model_id, reply.preference) if reply.preference else initial
        pending = self._pfc.get_pending_signal(scope)
        if pending is not None:
            pending.patch_reply(model_id, change)

    def control(
        self, scope: str, runtime: ModelRuntime, model_id: str = "", effort: str = "", speed: str = "",
        follow_routing: bool = False, temperature: float | None = None,
    ) -> dict[str, Any]:
        """工具只修改自己发起的当前回复。验证整组选项后再切换，绝不修改排队的用户输入。"""
        selected = reply_selection(scope)
        reply = self._active.get(scope)
        write = bool(model_id or effort or speed or follow_routing or temperature is not None)
        if not selected or not reply:
            if write:
                raise ValueError("当前没有可调整的主对话回复")
            return {}
        if model_id and follow_routing:
            raise ValueError("指定模型与恢复自动路由不能同时使用")
        pin = "" if follow_routing else model_id or selected.model_id
        client: object
        if model_id:
            client = runtime.llm_manager.get_client(model_id) if runtime.llm_manager else None
        else:
            with task_model(scope, {"_model_id": pin}, purpose="reply"):
                client = execution_client(runtime, purpose="reply")
        if not isinstance(client, LLMClient):
            raise ValueError("指定模型不存在或不支持调整")
        cfg = client.config
        choices = client.reply_capabilities()
        previous = reply.preference if cfg.name == reply.model_id else None
        sampling = previous.temperature if previous and client.accepts_temperature(previous) else None
        if write:
            router = runtime_router(runtime)
            if not router or not cfg.can_be_default_chat:
                raise ValueError("请选择已启用、支持工具的对话模型")
            router.require(client, Requirements(tools=True), "reply", fallback=False)
            if effort and effort not in ("inherit", "model", *choices["reasoning_levels"]):
                raise ValueError(f"该模型可用思考档位为 {choices['reasoning_levels']}，可用 inherit 恢复继承")
            if speed and speed not in ("inherit", "standard", *choices.get("speed_levels", ())):
                raise ValueError(f"该模型可用加速档位为 {choices.get('speed_levels', [])}，可用 inherit 恢复继承")
            if temperature is not None:
                sampling = None if temperature == -1 else temperature
                if sampling is not None and not client.temperature_capability.accepts(sampling):
                    raise ValueError("模型未声明支持该温度，请检查 temperature_capability")
            preference = ReplyPreference.model_validate({
                "model_id": cfg.name, "use_model": bool(pin),
                "effort": effort or (previous.effort if previous else "inherit"),
                "speed": (None if speed == "inherit" else speed) if speed else (reply.speed(client) if previous else None),
                "speed_scope": client.speed_scope,
                "temperature": sampling, "temperature_scope": client.temperature_scope if sampling is not None else "",
            })
            selected.model_id = pin
            reply.bind(client, preference)
            previous = preference
        return {
            "model_id": cfg.name, "pinned": bool(pin), "provider_id": cfg.provider_id, **choices,
            "effort": previous.effort if previous else "inherit",
            "speed": (reply.speed(client) if previous else None) or "inherit",
            "temperature": sampling, "model_temperature": cfg.temperature,
            "reasoning_effort": cfg.reasoning_effort, "reply_reasoning_auto": cfg.reply_reasoning_auto,
        }

    def on_interjection(self, scope: str) -> None:
        """新用户输入超出首轮判断的证据范围，撤回自动降档，保留手动选择和高档建议。"""
        reply = self._active.get(scope)
        if reply is not None and reply.plan is not None and reply.plan.suggestion == "low":
            reply.plan = None

    def options(
        self, scope: str, client: object, number: int, base: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        """使用执行循环的轮次编号，同一轮内的重试不额外消耗轮数。"""
        reply = self._active.get(scope)
        if reply is None or not isinstance(client, LLMClient):
            return base
        if client.config.name != reply.model_id:
            return base
        speed = SpeedChoice.for_reply(client.config, reply.speed(client))
        if speed:
            base = {**(base or {}), "_reply_speed": speed}
        if reply.preference and client.accepts_temperature(reply.preference):
            base = {**(base or {}), "_reply_temperature": reply.preference}
        selected = reply.select(client, number)
        if selected is None:
            return base
        source = "会话" if selected is reply.preference else "判断模型"
        log(f"回复思考选择 [{selected.model_id}] 来源={source} 档位={selected.effort} 轮次={number}", "DEBUG", tag="模型")
        return {**(base or {}), "_reply_effort": selected}
