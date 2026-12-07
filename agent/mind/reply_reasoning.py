"""对话思考等级的生命周期与逐轮选择。

模型看到：每轮只覆盖已确认的思考参数，任务与反思不读取会话偏好。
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
from agent.llm.reasoning import CANONICAL_EFFORTS
from agent.llm.reply_reasoning import ReplyPreference
from core.log import log

if TYPE_CHECKING:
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
    model_id: str
    preference: ReplyPreference | None
    plan: ReplyEffortPlan | None

    def select(self, client: LLMClient, number: int) -> ReplyPreference | None:
        """手动优先。关闭、过期或切换模型时不传覆盖，让实际客户端解析自己的默认值。"""
        cfg = client.config
        if cfg.name != self.model_id:
            return None
        if self.preference is not None:
            if self.preference.effort == "model":
                return None
            if self.preference.effort != "auto":
                return self.preference if self.preference.effort in client.reply_efforts.levels else None
        if self.plan is None or not cfg.reply_reasoning_auto or number > cfg.reply_reasoning_auto_rounds:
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
        cfg = client.config
        if preference is not None and preference.model_id != cfg.name:
            preference = None
        automatic = cfg.reply_reasoning_auto and (preference is None or preference.effort == "auto")
        plan = ReplyEffortPlan() if automatic and len(client.reply_efforts.levels) >= 2 else None
        reply = _Reply(cfg.name, preference, plan)
        self._active[scope] = reply
        try:
            yield plan
        finally:
            if self._active.get(scope) is reply:
                del self._active[scope]

    def update(self, scope: str, model_id: str, effort: str | None) -> None:
        """同步当前与排队中的同模型偏好。空闲时不为后续会话留下状态。"""
        preference = ReplyPreference(model_id=model_id, effort=effort) if effort is not None else None
        reply = self._active.get(scope)
        if reply is not None and reply.model_id == model_id:
            reply.preference = preference
        pending = self._pfc.get_pending_signal(scope)
        if pending is not None and (pending.reply_reasoning is None or pending.reply_reasoning.model_id == model_id):
            pending.reply_reasoning = preference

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
        selected = reply.select(client, number)
        if selected is None:
            return base
        source = "会话" if selected is reply.preference else "Jev"
        log(f"回复思考选择 [{selected.model_id}] 来源={source} 档位={selected.effort} 轮次={number}", "DEBUG", tag="模型")
        return {**(base or {}), "_reply_effort": selected}
