from __future__ import annotations

from typing import Any

import litellm
import pytest
from helpers.think_loop_fakes import FakeMind, FakeModelInvoker, run_think_loop

from agent.llm.types import ChatResult
from agent.mind.execution.state import ThinkMode


def _has_image_block(messages: list[dict[str, Any]]) -> bool:
    """测试消息链中是否存在图片块。"""
    return any(
        isinstance(message.get("content"), list)
        and any(
            isinstance(part, dict) and part.get("type") == "image_url"
            for part in message["content"]
        )
        for message in messages
    )


class _ImageRejectingInvoker(FakeModelInvoker):
    """第一次拒绝图片载荷，文字恢复请求正常收束。"""

    def __init__(self, mind: FakeMind) -> None:
        super().__init__(mind)
        self.calls: list[list[dict]] = []

    async def invoke(self, messages, tools, anything=None, **kwargs):
        self.calls.append(messages)
        if _has_image_block(messages):
            raise litellm.BadRequestError(
                "OpenAIException - 图片输入格式/解析错误",
                model="vision", llm_provider="openai",
            )
        return ChatResult(content="已基于文字证据继续处理。", model="recovery")


async def test_image_parse_failure_recovers_without_dropping_original_transcript() -> None:
    mind = FakeMind(default_text=None)
    invoker = _ImageRejectingInvoker(mind)
    mind.model_invoker = invoker
    original = [{
        "role": "user",
        "content": [
            {"type": "text", "text": "请继续分析"},
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,abc"}},
        ],
    }]
    completion: dict = {}

    await run_think_loop(
        mind, mode=ThinkMode.REPLY, base_messages=original,
        completion=completion, safety_limit=2,
    )

    assert completion["reason"] == "completed"
    # 首次请求 + 一次兼容图片块尝试 + 文字证据恢复。
    assert len(invoker.calls) == 3
    assert all(not _has_image_block(call) for call in invoker.calls[2:])
    assert any("视觉输入恢复" in str(message.get("content")) for message in invoker.calls[2])
    original_content = original[0]["content"]
    completion_messages = completion["messages"]
    assert isinstance(original_content, list)
    assert isinstance(completion_messages, list)
    assert original_content[1]["type"] == "image_url"
    assert completion_messages[0]["content"][1]["type"] == "image_url"


class _RecoveryFailureInvoker(FakeModelInvoker):
    """图片恢复链本身失败时，暴露真正的后续异常。"""

    async def invoke(self, messages, tools, anything=None, **kwargs):
        self._mind.llm_calls += 1
        self._mind.sent_messages.append(list(messages))
        if self._mind.llm_calls <= 2:
            raise litellm.BadRequestError(
                "OpenAIException - 图片输入格式/解析错误",
                model="vision", llm_provider="openai",
            )
        raise RuntimeError("文字证据恢复端点不可用")


async def test_image_recovery_propagates_the_actual_recovery_failure() -> None:
    """恢复链不可用时不伪装成功，也不重新抛出最初的图片错误。"""
    mind = FakeMind(default_text=None)
    mind.model_invoker = _RecoveryFailureInvoker(mind)
    original = [{
        "role": "user",
        "content": [{"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,abc"}}],
    }]

    with pytest.raises(RuntimeError, match="文字证据恢复端点不可用"):
        await run_think_loop(
            mind, mode=ThinkMode.REPLY, base_messages=original,
            safety_limit=2,
        )
