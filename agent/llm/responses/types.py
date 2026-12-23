"""Responses API 结果类型。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from agent.llm.types import (
    ChatResult,
    ToolCall,
    UsageInfo,
    cache_tokens_from_usage,
    usage_has_cache_fields,
    usage_prompt_includes_cache,
)


@dataclass(slots=True)
class ResponseUsage:
    """Responses usage（兼容 Chat Completions 字段名）。"""

    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    raw: dict[str, Any] = field(default_factory=dict)

    def to_usage_info(self) -> UsageInfo:
        cache_read, cache_creation = cache_tokens_from_usage(self.raw)
        return UsageInfo(
            prompt_tokens=self.input_tokens,
            completion_tokens=self.output_tokens,
            total_tokens=self.total_tokens or (self.input_tokens + self.output_tokens),
            cache_read_input_tokens=cache_read,
            cache_creation_input_tokens=cache_creation,
            prompt_includes_cache=usage_prompt_includes_cache(self.raw),
            # 与 Chat Completions 路径同纪律：端点未回报缓存字段时标记
            # 不可观测（状态行抑制注入），而非谎报可测的 0% 命中
            cache_observable=usage_has_cache_fields(self.raw),
        )


@dataclass(slots=True)
class ResponseStreamEvent:
    """规范化后的 Responses SSE 事件。"""

    type: str
    data: dict[str, Any] = field(default_factory=dict)
    is_terminal: bool = False


@dataclass(slots=True)
class ResponseResult:
    """统一 Responses 结果，可转换回 ChatResult。"""

    id: str = ""
    status: str = ""
    model: str = ""
    output_text: str = ""
    reasoning_content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    output: list[dict[str, Any]] = field(default_factory=list)
    usage: Optional[ResponseUsage] = None
    error: Optional[dict[str, Any]] = None
    previous_response_id: str = ""
    transport: str = ""
    raw: Optional[dict[str, Any]] = None

    def to_chat_result(self) -> ChatResult:
        # incomplete 的典型原因是 max_output_tokens 截断：映射为 length
        # 让上层走续写恢复，而不是当成故障报错
        finish = "tool_calls" if self.tool_calls else (
            "length" if self.status == "incomplete"
            else "error" if self.status in {"failed", "cancelled"}
            else "stop"
        )
        return ChatResult(
            content=self.output_text,
            tool_calls=list(self.tool_calls),
            finish_reason=finish,
            reasoning_content=self.reasoning_content,
            raw=self.raw,
            usage=self.usage.to_usage_info() if self.usage else None,
            model=self.model,
            # SDK 给缺失的可选字段补 None，回放时不能把它们变成 status: null 等非法输入。
            responses_output=(
                [{k: v for k, v in item.items() if v is not None} for item in self.output]
                if self.tool_calls or any(item.get("type") == "reasoning" for item in self.output)
                else None
            ),
        )


TERMINAL_EVENT_TYPES = frozenset({
    "response.completed",
    "response.failed",
    "response.incomplete",
    "response.cancelled",
    "error",
    "response.error",
})


def event_is_terminal(event_type: str) -> bool:
    return event_type in TERMINAL_EVENT_TYPES
