"""当前对话可用的思考等级与独立的端点验证。

模型看到：验证只发固定短样例，真实回复只修改协议的思考字段。
Token 影响：仅用户主动测试时额外发一次短请求，不探测其他模型。
缓存影响：验证不携带会话或工具，能力记录按端点、模型与协议隔离。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from contextlib import aclosing
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from core.entity import EntityRegistry

from .protocol import ChatProtocol, TransportMode
from .reasoning import CANONICAL_EFFORTS, parse_thinking_spec, resolve_thinking_value, to_litellm_effort
from .request_observation import RequestObservation

if TYPE_CHECKING:
    from .config import LLMClientConfig
    from .llm_client import LLMClient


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


def endpoint_key(cfg: LLMClientConfig, protocol: ChatProtocol) -> str:
    """只持久化校验指纹，切换连接或请求模板后不复用旧验证。"""
    identity = (cfg.provider_id, cfg.name, cfg.api_type, cfg.base_url, cfg.model, cfg.chat_protocol,
                protocol.value, cfg.api_key, cfg.extra_headers, cfg.request_params, cfg.extra_params, cfg.extra_body)
    return hashlib.sha256(json.dumps(identity, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def effort_choices(cfg: LLMClientConfig, protocol: ChatProtocol) -> EffortChoices:
    """只承认当前协议实际能发送的契约值。开关型模型只展示一个开启选项。"""
    if not cfg.supports_reasoning:
        return EffortChoices()
    spec = parse_thinking_spec(cfg.thinking)
    if spec is not None and protocol == ChatProtocol.CHAT_COMPLETIONS:
        # 有些旧协约用最低档模拟关闭，不能将同一个出站值展示成“不思考”。
        has_off = spec.off not in (None, "", spec.on) and spec.off not in spec.map.values()
        off = ("off",) if has_off else ()
        if spec.on and not spec.map:
            return EffortChoices((*off, "high"), switch_only=True)
        return EffortChoices(off + tuple(k for k in CANONICAL_EFFORTS[1:] if resolve_thinking_value(spec, k)))
    if spec is not None and spec.param == "reasoning_effort" and spec.map:
        # Responses 固定走 reasoning.effort，不得把 Chat Completions 专用别名传过去。
        compatible = tuple(k for k in CANONICAL_EFFORTS if resolve_thinking_value(spec, k) == to_litellm_effort(k))
        if compatible:
            return EffortChoices(compatible)
    verified = cfg.reasoning_checks.get(endpoint_key(cfg, protocol), []) if cfg.reasoning_checks else []
    return EffortChoices(tuple(k for k in CANONICAL_EFFORTS if k in verified), testable=True)


def validate_reply_defaults(
    cfg: LLMClientConfig, previous: LLMClientConfig | None = None, *, protocol: ChatProtocol | None = None,
) -> None:
    """只校验新选择，旧配置可继续只编辑其他字段。"""
    choices = effort_choices(cfg, protocol or cfg.resolved_chat_protocol)
    if cfg.reasoning_effort and (not previous or previous.reasoning_effort != cfg.reasoning_effort):
        pending_registration = previous is None and choices.testable and not cfg.thinking
        if cfg.reasoning_effort not in choices.levels and not pending_registration:
            raise ValueError("请先保存模型并验证该思考档位，或配置匹配的思考协约")
    if cfg.reply_reasoning_auto and not (previous and previous.reply_reasoning_auto) and len(choices.levels) < 2:
        raise ValueError("自动分级需要至少两个可用的思考档位")


class _EffortObservation(RequestObservation):
    """验证最后一次实际请求带有指定字段，不能以参数被删除后的成功作为证据。"""

    def __init__(self, protocol: ChatProtocol, effort: str) -> None:
        super().__init__()
        self.protocol = protocol
        self.expected = to_litellm_effort(effort)
        self.sent = False

    async def record(
        self, kwargs: dict[str, Any], protocol: ChatProtocol, api_type: str, *, transport: TransportMode | None = None,
    ) -> None:
        if protocol == ChatProtocol.RESPONSES:
            value = (kwargs.get("reasoning") or {}).get("effort")
        else:
            value = (kwargs.get("extra_body") or {}).get("reasoning_effort", kwargs.get("reasoning_effort"))
        self.sent = protocol == self.protocol and value == self.expected


async def verify_effort(client: LLMClient, effort: str) -> str:
    """隔离测试单档请求。成功表示端点接受参数，不推断供应商内部推理强度。"""
    from .llm_client import LLMClient

    protocol = client.active_chat_protocol
    if effort not in CANONICAL_EFFORTS or not effort_choices(client.config, protocol).testable:
        raise ValueError("当前模型无需或无法测试此档位")
    key = endpoint_key(client.config, protocol)
    probe = LLMClient(config=replace(client.config, chat_protocol=protocol.value, builtin_tools=[]))
    observation = _EffortObservation(protocol, effort)
    text = False
    try:
        async with asyncio.timeout(30), aclosing(probe.chat_stream(
            [{"role": "user", "content": "Reply with only OK."}],
            options={"reasoning_effort": effort, "max_tokens": 512}, request_observer=observation,
        )) as chunks:
            async for chunk in chunks:
                if effort == "off" and (chunk.reasoning_content or chunk.thinking_blocks or chunk.reasoning_details):
                    raise ValueError("请求关闭思考后仍返回了推理内容")
                if chunk.finish_reason in {"length", "content_filter", "error"}:
                    raise ValueError("验证回复不完整，无法确认该档位")
                text |= bool(chunk.content.strip())
        if not observation.sent or not text:
            raise ValueError("未确认思考参数已发送并返回有效正文")
        return key
    finally:
        EntityRegistry.unregister(probe.get_entity_name())
        await probe.close()
