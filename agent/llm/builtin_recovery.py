"""单次模型请求的内置工具恢复策略，流式与普通对话共用。

模型在只读工具返回空终态后可携带同端点的原生回执继续一次，使用调用方原有的本地工具。
Token 按两次请求分别记账。没有隐式提示词、外部工具执行或额外探测。
缓存仅在本轮该模型降级时改变工具前缀，不修改共享客户端或其他会话的配置。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from agent.llm.builtin_tools import BuiltinPlan
from agent.llm.protocol import BUILTIN_ITEMS, BUILTINS
from agent.llm.providers import ProviderError
from agent.llm.providers.rejections import rejected_parameter
from agent.llm.types import ChatResult, ChatStreamDelta, UsageInfo
from core.log import log

_REJECTIONS = frozenset({
    "unsupported_parameter", "unsupported_value", "unsupported_tool", "tool_not_supported",
    "unknown_parameter",
})
_STOP = ("stop", "end_turn")


def builtin_event(kind: str, data: dict[str, Any]) -> str:
    """识别服务端工具活动。未知调用只使用固定标识，不能把供应商的任意文本写入诊断。"""
    if kind in ("response.output_item.added", "response.output_item.done"):
        item = data.get("item")
        name = item.get("type") if isinstance(item, dict) else None
    elif kind in ("response.completed", "response.incomplete", "response.failed", "response.cancelled",
                  "response.error", "error"):
        payload = data.get("response") or data
        output = payload.get("output") if isinstance(payload, dict) else None
        for item in output if isinstance(output, list) else ():
            if isinstance(item, dict) and (name := _hosted_item(item.get("type"))):
                return name
        return ""
    else:
        name = kind.split(".", 2)[1] if kind.startswith("response.") else None
    return _hosted_item(name)


def _hosted_item(name: Any) -> str:
    if not isinstance(name, str) or name in ("function_call", "custom_tool_call"):
        return ""
    if name in BUILTIN_ITEMS:
        return name
    return "unknown_call" if name.endswith("_call") else ""


def blocked_message(item: dict[str, Any]) -> bool:
    """拒答、错误或未完成的消息不能用早先的文本片段覆盖。"""
    return bool(item.get("error") or item.get("refusal") or item.get("status") not in (None, "", "completed")
                or any(isinstance(p, dict) and p.get("type") == "refusal" for p in item.get("content") or ()))


@dataclass(slots=True)
class BuiltinRun:
    """一个候选的一次调用。只持有协议元数据，回执和待投递片段不进入诊断。"""

    revision: str
    disabled: set[str] = field(repr=False)
    names: frozenset[str] = frozenset()
    rejection_fields: set[str] = field(default_factory=set)
    observed: set[str] = field(default_factory=set)
    completed_events: set[str] = field(default_factory=set)
    reason: str = ""
    manual: bool = False
    published: bool = False
    unsafe: bool = False
    carried: bool = False
    pending: ChatStreamDelta | None = field(default=None, repr=False)
    consumed: list[UsageInfo] = field(default_factory=list, repr=False)
    terminal: bool = False

    @property
    def local_only(self) -> bool:
        return self.revision in self.disabled

    def select(self, plan: BuiltinPlan) -> None:
        if self.local_only:
            return
        self.names = plan.names
        self.manual = plan.manual
        self.rejection_fields = set(plan.patch) | set(self.names)
        self.reason = "unsupported" if plan.skipped and not self.names else ""

    def dispatched(self, kwargs: dict[str, Any]) -> None:
        """只接受实际线上工具索引，命名空间内的本地函数报错不能触发降级。"""
        if not self.names or self.local_only:
            return
        tools = kwargs.get("tools") or ()
        body = kwargs.get("extra_body")
        if isinstance(body, dict) and ("tools" in body or "tool_choice" in body):
            self.manual = True
        if tools and all(isinstance(tool, dict) and tool.get("type") in self.names for tool in tools):
            self.rejection_fields.add("tools")
        for index, tool in enumerate(tools):
            kind = tool.get("type") if isinstance(tool, dict) else None
            if kind in self.names:
                for key in (f"tools[{index}]", f"tools.{index}"):
                    self.rejection_fields.update((key, f"{key}.type"))
            elif kind not in ("function", "custom", "namespace"):
                # 调用方另行传入的服务端工具不归自动策略支配。
                self.manual = True

    def observe_output(self, output: list[dict[str, Any]]) -> None:
        for item in output:
            kind = item.get("type")
            if hosted := _hosted_item(kind):
                self.observed.add(hosted)
                if item.get("status") not in (None, "", "completed", "failed"):
                    self.unsafe = True
            elif kind == "message":
                if blocked_message(item):
                    self.unsafe = True
            elif kind != "reasoning":
                self.unsafe = True

    def rejected(self, exc: Exception) -> bool:
        if not self.names or self.local_only or self.observed or self.published or self.manual or self.unsafe:
            return False
        param, code = rejected_parameter(exc)
        rejected = code in _REJECTIONS or (isinstance(exc, ProviderError) and exc.category == "param_error")
        if not rejected or param not in self.rejection_fields:
            return False
        self._disable("rejected")
        return True

    def _disable(self, reason: str) -> None:
        self.reason = reason
        self.disabled.add(self.revision)
        log(f"内置工具降级 ({reason})，本轮恢复原有本地工具目录", "WARNING", tag="模型")

    def preserve_receipt(self, result: ChatResult | ChatStreamDelta, messages: list[dict]) -> None:
        """同端点的续答要求本地调用时，后续工具轮仍能按序回放最初的只读回执。"""
        if (self.carried and result.tool_calls and result.responses_output
                and result.reasoning_origin == messages[-1].get("_reasoning_origin")):
            result.responses_output = [*messages[-1]["responses_output"], *result.responses_output]

    def defer(self, delta: ChatStreamDelta) -> bool:
        """普通内容即时透传。仅暂存可能需要恢复的空终态及其尾随用量。"""
        if not self.names:
            return False
        if delta.finish_reason:
            self.terminal = True
        if delta.early_tool_calls:
            self.unsafe = True
        if delta.content.strip() or (delta.final_content or "").strip() or delta.tool_calls:
            self.published = True
        if self.published:
            return False
        if delta.finish_reason and delta.finish_reason not in ("length", "max_tokens"):
            self.pending = delta
            return True
        if self.pending and delta.usage and not delta.has_output:
            self.pending.usage = delta.usage
            return True
        return False

    def finish_stream(self, messages: list[dict]) -> list[dict] | None:
        if self.pending:
            return self.recover(self.pending, messages)
        if self.names and not self.terminal and not self.published:
            raise ProviderError("内置工具流未返回完整终态，已停止自动重发", category="protocol", code="builtin_unsafe")
        return None

    def recover(
        self, result: ChatResult | ChatStreamDelta, messages: list[dict],
    ) -> list[dict] | None:
        """只消费已确认的成功终态。未完成、拒答和有副作用的执行不能自动重放。"""
        self.pending = None
        if (not self.names or self.published or result.content.strip() or result.tool_calls
                or result.finish_reason in ("length", "max_tokens")):
            return None
        if result.usage:
            self.consumed.append(result.usage)
        safe = {BUILTINS[key].item for key in self.names if BUILTINS[key].read_only}
        if (result.finish_reason not in _STOP or self.unsafe or self.manual or self.observed - safe
                or any(not BUILTINS[key].read_only for key in self.names)):
            raise ProviderError("内置工具未返回可交付结果，无法确认安全重试，已停止自动重发",
                                category="protocol", code="builtin_unsafe")
        if self.local_only:
            raise ProviderError("恢复本地工具后模型仍未返回正文或工具调用，请检查模型或切换供应商",
                                category="protocol", code="builtin_no_output", fallback=not self.observed)
        self._disable("tool_only" if self.observed else "empty")
        self.terminal = False
        self.completed_events.update(self.observed)
        self.observed.clear()
        output = result.responses_output or []
        if result.reasoning_origin and any(item.get("type") in safe for item in output) and all(
            item.get("type") == "reasoning" or (
                item.get("type") in safe and item.get("id") and item.get("status") == "completed"
                and not item.get("error")
            ) for item in output
        ):
            self.carried = True
            return [*messages, {"role": "assistant", "content": "", "responses_output": output,
                                "_reasoning_origin": result.reasoning_origin}]
        return messages

    def diagnostics(self) -> dict[str, Any]:
        events = self.observed | self.completed_events
        return {
            **({"builtin_tools": sorted(self.names)} if self.names else {}),
            **({"builtin_events": sorted(events)} if events else {}),
            **({"builtin_fallback": self.reason or "turn"} if self.reason or self.local_only else {}),
            **({"intermediate_tokens": sum(u.total_input_tokens + u.completion_tokens for u in self.consumed)}
               if self.consumed else {}),
        }
