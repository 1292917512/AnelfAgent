"""Responses 两种传输共用的增量与终稿核对。

模型只收到完整的历史正文与工具批次，已发出的文字只补缺少的后缀。
Token 开销取决于实际缺失的正文，无额外模型调用。
缓存只追加当前轮的真实输出，终态与诊断不改历史前缀。
"""

from __future__ import annotations

from typing import Any

from agent.llm.types import ChatStreamDelta

from .client import parse_responses_payload


def _remaining(parts: list[str], final: str) -> tuple[str, str | None]:
    """返回待播增量和可选的修订稿。没有终稿时以已发送的片段为准。"""
    if not final:
        return "", None
    sent = "".join(parts)
    if final.startswith(sent):
        return final[len(sent):], None
    return "", final


class ResponseStreamText:
    """只在终态拼接一次增量，防止部分网关只发终稿或漏发最后几段。"""

    def __init__(self) -> None:
        self._text: list[str] = []
        self._reasoning: list[str] = []

    def delta(self, kind: str, data: dict[str, Any]) -> ChatStreamDelta | None:
        value = data.get("delta")
        if not isinstance(value, str) or not value:
            return None
        if kind == "response.output_text.delta":
            self._text.append(value)
            return ChatStreamDelta(content=value)
        if kind in ("response.reasoning_text.delta", "response.reasoning_summary_text.delta"):
            self._reasoning.append(value)
            return ChatStreamDelta(reasoning_content=value)
        return None

    def finish(self, kind: str, payload: dict[str, Any], origin: str) -> ChatStreamDelta:
        result = parse_responses_payload(payload, event_type=kind).checked_chat_result()
        content, final = _remaining(self._text, result.content)
        reasoning, final_reasoning = _remaining(self._reasoning, result.reasoning_content)
        return ChatStreamDelta(
            content=content, reasoning_content=reasoning,
            final_content=final, final_reasoning_content=final_reasoning,
            tool_calls=result.tool_calls, finish_reason=result.finish_reason, usage=result.usage,
            responses_output=result.responses_output, reasoning_origin=origin,
        )
