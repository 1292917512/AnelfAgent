"""流式增量聚合 — ChatStreamDelta 累积为 ChatResult。

主对话和模型管理器共享正文、工具、推理载体、用量与首响应计时。
增量回调、事件与频道标签清洗由调用方负责。

Model Experience:
- 模型看到什么：后续工具轮可沿原协议接收聚合后的推理字段。
- token 影响：聚合不产生新文本，回传计入后续输入。
- 缓存影响：只处理输出增量，不触碰前缀层。
"""

from __future__ import annotations

import asyncio
import time
from typing import AsyncGenerator, List, Optional

from agent.llm.types import ChatResult, ChatStreamDelta, ToolCall, UsageInfo


class StreamAggregator:
    """增量累积流式片段，build() 产出聚合 ChatResult（含 TTFT）。"""

    def __init__(self) -> None:
        self._content_parts: List[str] = []
        self._reasoning_parts: List[str] = []
        self._tool_calls: List[ToolCall] = []
        self._usage: Optional[UsageInfo] = None
        self._finish_reason: str = ""
        self._thinking_blocks: Optional[List[dict]] = None
        self._reasoning_details: Optional[List[dict]] = None
        self._responses_output: Optional[List[dict]] = None
        self._reasoning_origin = ""
        self._encrypted_content = ""
        self._started = time.monotonic()
        self._first_delta_at: Optional[float] = None

    def feed(self, delta: ChatStreamDelta) -> bool:
        """累积片段，返回是否收到首个有效输出，排除空保活与用量包。"""
        first = self._first_delta_at is None and delta.has_output
        if first:
            self._first_delta_at = time.monotonic()
        if delta.final_content is not None:
            self._content_parts = [delta.final_content]
        elif delta.content:
            self._content_parts.append(delta.content)
        if delta.final_reasoning_content is not None:
            self._reasoning_parts = [delta.final_reasoning_content]
        elif delta.reasoning_content:
            self._reasoning_parts.append(delta.reasoning_content)
        if delta.tool_calls:
            self._tool_calls.extend(delta.tool_calls)
        if delta.usage is not None:
            self._usage = delta.usage
        if delta.finish_reason:
            self._finish_reason = delta.finish_reason
        if delta.thinking_blocks:
            self._thinking_blocks = delta.thinking_blocks
        if delta.reasoning_details:
            self._reasoning_details = delta.reasoning_details
        if delta.responses_output:
            self._responses_output = delta.responses_output
        if delta.reasoning_origin:
            self._reasoning_origin = delta.reasoning_origin
        if delta.encrypted_content:
            self._encrypted_content = delta.encrypted_content
        return first

    def build(self, model: str = "") -> ChatResult:
        """产出聚合结果（raw 为 None：流式路径无原始响应体）。"""
        ttft_ms: Optional[float] = None
        if self._first_delta_at is not None:
            ttft_ms = (self._first_delta_at - self._started) * 1000
        return ChatResult(
            content="".join(self._content_parts),
            tool_calls=self._tool_calls,
            finish_reason=self._finish_reason,
            reasoning_content="".join(self._reasoning_parts),
            usage=self._usage,
            model=model,
            ttft_ms=ttft_ms,
            thinking_blocks=self._thinking_blocks,
            reasoning_details=self._reasoning_details,
            responses_output=self._responses_output,
            reasoning_origin=self._reasoning_origin,
            encrypted_content=self._encrypted_content,
        )


async def aggregate_with_idle_timeout(
    stream_gen: AsyncGenerator[ChatStreamDelta, None],
    *,
    idle_timeout: float,
    model: str = "",
    label: str = "",
    ceiling_mult: int = 20,
    first_response_timeout: float | None = None,
) -> ChatResult:
    """以每 chunk 空闲超时消费流式增量并聚合为 ChatResult。

    空闲窗口内完全无响应才判死；思考/正文增量都算活动——深度思考模型的
    长思考阶段随增量持续回传，不受整窗读超时约束。
    总时长天花板 = 空闲窗口 × ceiling_mult：防端点以"周期性吐字节"的方式
    吊流（每 chunk 都有活动但永不结束），此时空闲超时失效、上层回退链不推进。
    first_response_timeout 单独限制首个思考/正文/工具增量的等待，空保活不算首响应。
    """
    aggregator = StreamAggregator()
    loop = asyncio.get_running_loop()
    overall_deadline = loop.time() + idle_timeout * ceiling_mult
    first_deadline = loop.time() + first_response_timeout if first_response_timeout is not None else None
    who = f" [{label}]" if label else ""
    try:
        while True:
            remaining = overall_deadline - loop.time()
            if remaining <= 0:
                raise asyncio.TimeoutError(f"LLM{who} 流式总时长超限")
            wait_deadline = min(loop.time() + idle_timeout, overall_deadline)
            if first_deadline is not None:
                wait_deadline = min(wait_deadline, first_deadline)
                if first_deadline <= loop.time():
                    raise asyncio.TimeoutError(f"LLM{who} 首响应超时")
            try:
                delta = await asyncio.wait_for(
                    stream_gen.__anext__(), timeout=max(0, wait_deadline - loop.time()),
                )
            except StopAsyncIteration:
                break
            except asyncio.TimeoutError as exc:
                stage = (
                    "流式总时长超限" if wait_deadline == overall_deadline
                    else "首响应超时" if first_deadline is not None
                    else "流式响应超时"
                )
                raise asyncio.TimeoutError(f"LLM{who} {stage}") from exc
            if delta.has_output:
                first_deadline = None
            aggregator.feed(delta)
    finally:
        try:
            await stream_gen.aclose()
        except Exception:
            pass  # 生成器已在取消中收尾或关闭失败，底层流由 chat_stream finally 兜底
    return aggregator.build(model=model)
