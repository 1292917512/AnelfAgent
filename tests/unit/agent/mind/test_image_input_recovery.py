from __future__ import annotations

import litellm
from helpers.think_loop_fakes import FakeMind, FakeModelInvoker, run_think_loop

from agent.llm.types import ChatResult
from agent.mind.execution.state import ThinkMode


class _ImageRejectingInvoker(FakeModelInvoker):
    """第一次拒绝图片载荷，文字恢复请求正常收束。"""

    def __init__(self, mind: FakeMind) -> None:
        super().__init__(mind)
        self.calls: list[list[dict]] = []

    async def invoke(self, messages, tools, anything=None, **kwargs):
        self.calls.append(messages)
        if any(
            isinstance(part, dict) and part.get("type") == "image_url"
            for message in messages
            for part in (message.get("content") if isinstance(message.get("content"), list) else [])
        ):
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
    assert all(
        not any(
            isinstance(part, dict) and part.get("type") == "image_url"
            for message in call
            for part in (message.get("content") if isinstance(message.get("content"), list) else [])
        )
    for call in invoker.calls[2:]
    )
    assert any("视觉输入恢复" in str(message.get("content")) for message in invoker.calls[2])
    assert original[0]["content"][1]["type"] == "image_url"
    assert completion["messages"][0]["content"][1]["type"] == "image_url"
