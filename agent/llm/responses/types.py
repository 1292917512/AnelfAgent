"""Responses API 结果类型。

模型只回放完整批次，截断的调用由执行层按长度恢复。
Token 仅在需要续写时增加，未确认的工具不会产生回放开销。
缓存只影响当前工具链，保留稳定前缀。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from agent.llm.protocol import BUILTIN_ITEMS
from agent.llm.providers import ProviderError
from agent.llm.types import (
    ChatResult,
    ToolCall,
    UsageInfo,
    cache_tokens_from_usage,
    usage_count,
    usage_has_cache_fields,
    usage_prompt_includes_cache,
)

TOOL_ITEM_TYPES = frozenset({"function_call", "custom_tool_call"})


def tool_item_complete(item: dict[str, Any]) -> bool:
    """兼容省略可选状态的网关，显式未完成的调用不参与提前执行或整批派发。"""
    if item.get("type") == "custom_tool_call" and not isinstance(item.get("input"), str):
        return False
    name = item.get("name")
    return (isinstance(name, str) and bool(name.strip())
            and item.get("status") in (None, "", "completed") and not item.get("error"))


@dataclass(slots=True)
class ResponseUsage:
    """Responses usage（兼容 Chat Completions 字段名）。"""

    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    raw: dict[str, Any] = field(default_factory=dict)

    def to_usage_info(self) -> UsageInfo:
        # 输入缺失时无从计算分母，仍保留可用的输出量与总数。原生独占口径允许输入为零。
        has_input = self.input_tokens > 0 or usage_count(self.raw, "input_tokens", "prompt_tokens") is not None
        source = self.raw if has_input else {}
        cache_read, cache_creation = cache_tokens_from_usage(source)
        return UsageInfo(
            prompt_tokens=self.input_tokens,
            completion_tokens=self.output_tokens,
            total_tokens=self.total_tokens or (self.input_tokens + self.output_tokens),
            cache_read_input_tokens=cache_read,
            cache_creation_input_tokens=cache_creation,
            prompt_includes_cache=usage_prompt_includes_cache(source),
            # 与 Chat Completions 路径同纪律：端点未回报缓存字段时标记
            # 不可观测（状态行抑制注入），而非谎报可测的 0% 命中
            cache_observable=usage_has_cache_fields(source),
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

    def __post_init__(self) -> None:
        if self.tool_calls and self._finish_reason() != "tool_calls":
            self.tool_calls = []

    def _finish_reason(self) -> str:
        """终态优先于参数能否解析。残缺批次不能部分执行后再整批续写。"""
        if self.error or self.status not in ("", "completed", "incomplete"):
            return "error"
        if self.status == "incomplete":
            details = (self.raw or {}).get("incomplete_details")
            reason = details.get("reason") if isinstance(details, dict) else ""
            if reason == "content_filter":
                return "content_filter"
            return "length" if reason in (None, "", "max_output_tokens", "max_tokens") else "error"
        for item in self.output:
            if item.get("type") in TOOL_ITEM_TYPES and not tool_item_complete(item):
                return "length" if item.get("status") == "incomplete" and not item.get("error") else "error"
        return "tool_calls" if self.tool_calls else "stop"

    def checked_chat_result(self) -> ChatResult:
        """聊天入口不把已取消或不可续写的响应当作成功文本，保留查询接口的原始状态。"""
        result = self.to_chat_result()
        if result.finish_reason in ("error", "content_filter"):
            details = (self.raw or {}).get("incomplete_details")
            reason = details.get("reason") if isinstance(details, dict) else None
            if reason not in ("content_filter", "interrupted", "cancelled"):
                reason = self.status if self.status in ("cancelled", "failed", "incomplete") else "invalid_output"
            raise ProviderError(f"Responses 未完整结束（{reason}）", code=reason)
        return result

    def _replay_output(self) -> list[dict[str, Any]]:
        """回放沿用执行批次的首个配对位置，原始调用全部保留供执行层判别冲突。"""
        calls = iter(self.tool_calls)
        paired: set[str] = set()
        output = []
        for item in self.output:
            # SDK 补的可选空值（如 status: null）不属于有效输入。
            saved = {k: v for k, v in item.items() if v is not None}
            if item.get("type") in TOOL_ITEM_TYPES and (call := next(calls, None)) is not None:
                if call.id in paired:
                    continue
                paired.add(call.id)
                saved["call_id"] = call.id
            output.append(saved)
        return output

    def to_chat_result(self) -> ChatResult:
        finish = self._finish_reason()
        complete = finish in ("tool_calls", "stop")
        return ChatResult(
            content=self.output_text,
            tool_calls=list(self.tool_calls) if complete else [],
            finish_reason=finish,
            reasoning_content=self.reasoning_content,
            raw=self.raw,
            usage=self.usage.to_usage_info() if self.usage else None,
            model=self.model,
            responses_output=(
                self._replay_output()
                if complete and (self.tool_calls or any(
                    item.get("type") == "reasoning" or item.get("type") in BUILTIN_ITEMS for item in self.output
                ))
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
