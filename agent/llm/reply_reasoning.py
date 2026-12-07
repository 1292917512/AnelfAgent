"""由当前协议适用的模型协约解析回复可选档位和会话偏好。

模型看到：仅在适用协约允许时覆盖思考参数，未指定或不可用时继承模型行为。
Token 影响：不增加提示或探测请求，推理用量由实际档位决定。
缓存影响：选择结果不写入会话历史或提示词前缀。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .protocol import ChatProtocol
from .reasoning import CANONICAL_EFFORTS, parse_thinking_spec, resolve_thinking_value, to_litellm_effort

if TYPE_CHECKING:
    from .config import LLMClientConfig


class ReplyPreference(BaseModel):
    """单条消息的回复偏好。缺省继承模型设置，model 显式停用自动分级。"""

    model_config = ConfigDict(frozen=True, extra="forbid")
    model_id: str = Field(min_length=1, max_length=512)
    effort: str

    @field_validator("effort")
    @classmethod
    def validate_effort(cls, value: str) -> str:
        if value not in (*CANONICAL_EFFORTS, "auto", "model"):
            raise ValueError("未知的回复思考等级")
        return value


@dataclass(frozen=True, slots=True)
class EffortChoices:
    levels: tuple[str, ...] = ()
    testable: bool = False
    switch_only: bool = False

    def fields(self) -> dict[str, Any]:
        return {"reasoning_levels": list(self.levels), "reasoning_testable": self.testable,
                "reasoning_switch_only": self.switch_only}


def effort_choices(cfg: LLMClientConfig, protocol: ChatProtocol) -> EffortChoices:
    """只承认当前协议实际能发送的契约值。开关型模型只展示一个开启选项。"""
    if not cfg.supports_reasoning:
        return EffortChoices()
    spec = parse_thinking_spec(cfg.thinking_for(protocol))
    testable = not cfg.thinking or bool(cfg.thinking_endpoint)
    if spec is None:
        return EffortChoices(testable=testable)
    if protocol == ChatProtocol.RESPONSES:
        # Responses 不支持 Chat Completions 的自定义参数和别名。
        compatible = tuple(k for k in CANONICAL_EFFORTS if spec.param == "reasoning_effort"
                           and resolve_thinking_value(spec, k) == to_litellm_effort(k))
        return EffortChoices(compatible, testable=testable)
    # 旧协约可能用最低档模拟关闭。同一出站值只保留一个选项，优先同名档位。
    has_off = spec.off not in (None, "", spec.on) and spec.off not in spec.map.values()
    off = ("off",) if has_off else ()
    if spec.on and not spec.map:
        return EffortChoices((*off, "high"), switch_only=True)
    distinct: dict[str, str] = {}
    for level in CANONICAL_EFFORTS[1:]:
        value = spec.map.get(level)
        if value and (value not in distinct or level == value):
            distinct[value] = level
    return EffortChoices(off + tuple(k for k in CANONICAL_EFFORTS[1:] if k in distinct.values()), testable=testable)


def model_effort(cfg: LLMClientConfig, protocol: ChatProtocol, requested: str = "") -> str | None:
    """在实际出站模型上解析覆盖值，不可用时只继承协约认可的模型默认档。"""
    if not cfg.supports_reasoning or not cfg.thinking:
        return None
    choices = effort_choices(cfg, protocol)
    for level in (requested, cfg.reasoning_effort):
        if level in choices.levels:
            return level
        if level and level != "off" and protocol == ChatProtocol.CHAT_COMPLETIONS:
            # 手写协约中的同值别名可被旧任务引用，但不作为独立的可调档位。
            spec = parse_thinking_spec(cfg.thinking_for(protocol))
            if spec and resolve_thinking_value(spec, level):
                return level
    return None


def validate_reply_defaults(
    cfg: LLMClientConfig, previous: LLMClientConfig | None = None, *, protocol: ChatProtocol | None = None,
) -> None:
    """只校验新选择，旧配置可继续只编辑其他字段。"""
    choices = effort_choices(cfg, protocol or cfg.resolved_chat_protocol)
    if cfg.reasoning_effort and (not previous or previous.reasoning_effort != cfg.reasoning_effort):
        pending_registration = previous is None and choices.testable and not cfg.thinking
        if cfg.reasoning_effort not in choices.levels and not pending_registration:
            raise ValueError("请先配置包含该档位的思考协约")
    if cfg.reply_reasoning_auto and not (previous and previous.reply_reasoning_auto) and len(choices.levels) < 2:
        raise ValueError("自动分级需要至少两个可用的思考档位")
