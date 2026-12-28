"""Responses 两种传输共用的增量与终稿核对。

模型只收到完整的历史正文与工具批次，已发出的文字只补缺少的后缀。
Token 开销取决于实际缺失的正文，无额外模型调用。
缓存只追加当前轮的真实输出，终态与诊断不改历史前缀。
"""

from __future__ import annotations

from typing import Any

from agent.llm.builtin_recovery import blocked_message, builtin_event
from agent.llm.protocol import BUILTIN_ITEMS
from agent.llm.request_observation import RequestObservation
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

    def __init__(self, observer: RequestObservation | None = None) -> None:
        self._text: list[str] = []
        self._reasoning: list[str] = []
        self._observer = observer
        self._done: dict[int, dict[str, Any]] = {}
        self._text_done: dict[tuple[int, int], str] = {}
        self._refused = False
        self.replay_blocked = False

    def delta(self, kind: str, data: dict[str, Any]) -> ChatStreamDelta | None:
        observer = self._observer
        hosted = observer.observe_event(kind, data) if observer else builtin_event(kind, data)
        if hosted:
            self.replay_blocked = True
            if kind.startswith(f"response.{hosted}."):
                # 只刷新流的空闲计时，不产生首字、正文、思考或本地工具调用。
                return ChatStreamDelta()
        # 某些网关把已完成的逐项结果从最终 output 省略。只在成功终态补齐，
        # 不从逐项事件构造可执行的函数批次。
        if kind == "response.output_item.done":
            item = data.get("item")
            if isinstance(item, dict):
                item_type = item.get("type")
                if observer and observer.builtin:
                    observer.builtin.observe_output([item])
                if item_type == "message" and blocked_message(item):
                    self._refused = True
                index = data.get("output_index", len(self._done))
                if (type(index) is int and isinstance(item_type, str)
                        and (item_type in BUILTIN_ITEMS or item_type in ("message", "reasoning"))
                        and item.get("status") in (None, "", "completed") and not item.get("error")):
                    self._done[index] = item
        elif kind == "response.output_text.done":
            oi, ci, text = data.get("output_index", 0), data.get("content_index", 0), data.get("text")
            if type(oi) is int and type(ci) is int and isinstance(text, str):
                self._text_done[oi, ci] = text
        elif kind.startswith("response.refusal."):
            self._refused = True
        if self._refused:
            self.replay_blocked = True
            if observer:
                observer.block_replay()
                if observer.builtin:
                    observer.builtin.unsafe = True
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
        if (kind == "response.completed" and not payload.get("error")
                and payload.get("status") in (None, "", "completed") and self._done):
            output = payload.get("output") or []
            if not output:
                restore_text = not self._refused and not payload.get("output_text")
                payload = {**payload, "output": [item for _, item in sorted(self._done.items())
                                                 if item["type"] != "message" or restore_text]}
            elif (isinstance(output, list) and not self._refused and not payload.get("output_text")
                  and all(isinstance(item, dict) and item.get("type") != "message" for item in output)):
                # 有些代理只在终态保留服务端工具。按原序放回已完成正文，不补造本地调用。
                merged = list(output)
                for index, item in sorted(self._done.items()):
                    if item["type"] == "message":
                        merged.insert(index, item)
                payload = {**payload, "output": merged}
        parsed = parse_responses_payload(payload, event_type=kind)
        if self._observer and self._observer.builtin:
            self._observer.builtin.observe_output(parsed.output)
        result = parsed.checked_chat_result()
        if (not result.content and result.finish_reason == "stop" and self._text_done and not self._refused
                and not any(blocked_message(item) for item in parsed.output if item.get("type") == "message")):
            result.content = "".join(self._text_done[i] for i in sorted(self._text_done))
        content, final = _remaining(self._text, result.content)
        reasoning, final_reasoning = _remaining(self._reasoning, result.reasoning_content)
        return ChatStreamDelta(
            content=content, reasoning_content=reasoning,
            final_content=final, final_reasoning_content=final_reasoning,
            tool_calls=result.tool_calls, finish_reason=result.finish_reason, usage=result.usage,
            responses_output=result.responses_output, reasoning_origin=origin,
        )
