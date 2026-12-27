from __future__ import annotations

import base64
import json
from types import SimpleNamespace
from typing import Any

import litellm
import pytest
from helpers.think_loop_fakes import FakeMind, FakeModelInvoker, run_think_loop, tool_result

from agent.llm.config import LLMClientConfig
from agent.llm.probe import _make_test_png
from agent.llm.types import ChatResult
from agent.mind.execution.state import ThinkMode


def _sent_image_urls(messages: list[dict[str, Any]]) -> set[str]:
    urls: set[str] = set()
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, dict) and block.get("type") == "image_url":
                value = block["image_url"]
                urls.add(value["url"] if isinstance(value, dict) else value)
    return urls


class _ImageRejectingInvoker(FakeModelInvoker):
    """第一次拒绝图片载荷，文字恢复请求正常收束。"""

    def __init__(self, mind: FakeMind) -> None:
        super().__init__(mind)
        self.calls: list[list[dict]] = []

    async def invoke(self, messages, tools, anything=None, **kwargs):
        self.calls.append(messages)
        if _sent_image_urls(messages):
            raise litellm.BadRequestError(
                "OpenAIException - 图片输入格式/解析错误",
                model="vision", llm_provider="openai",
            )
        return ChatResult(content="已基于文字证据继续处理。", model="recovery")


async def test_rejected_provider_frame_confirms_only_text() -> None:
    from core.context_provider import ContextMedia, ContextProviderRegistry, ProviderMeta, ProviderSnapshot
    from tests.helpers.vision import small_frame

    receipts: list[frozenset[int]] = []

    async def provide(scope: str) -> ProviderSnapshot:
        return ProviderSnapshot(content="环境", media=[ContextMedia.image(small_frame())], on_presented=receipts.append)

    ContextProviderRegistry.register(ProviderMeta(name="frames", provide_fn=provide))
    mind = FakeMind(default_text=None)
    mind.models.llm = SimpleNamespace(config=LLMClientConfig(name="vision", supports_vision=True))
    invoker = _ImageRejectingInvoker(mind)
    mind.model_invoker = invoker
    await run_think_loop(mind, mode=ThinkMode.REPLY, base_messages=[{"role": "user", "content": "检查"}])
    assert len(invoker.calls) == 3
    assert _sent_image_urls(invoker.calls[0]) and not _sent_image_urls(invoker.calls[-1])
    assert receipts == [frozenset()]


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
    assert all(not _sent_image_urls(call) for call in invoker.calls[2:])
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


@pytest.mark.parametrize("same_batch", [True, False], ids=["mixed-images", "later-replacement"])
async def test_recovery_delivers_the_valid_image_and_keeps_both_originals(same_batch: bool) -> None:
    png = _make_test_png()
    bad, good = ["data:image/png;base64," + base64.b64encode(raw).decode("ascii") for raw in (png[:36], png)]
    result = json.dumps({"success": True, "_multimodal": True, "images": [good]})
    mind = FakeMind(tool_results={"fetch_replacement": result})
    mind.models.llm = SimpleNamespace(config=LLMClientConfig(supports_vision=True))
    attempted: list[set[str]] = []

    class VisionInvoker(FakeModelInvoker):
        async def invoke(self, messages, tools, anything=None, **kwargs):
            urls = _sent_image_urls(messages)
            attempted.append(urls)
            if bad in urls:
                raise litellm.BadRequestError("Invalid image", model="vision", llm_provider="openai")
            if good in urls:
                return ChatResult(content="已查看正常图片", model="vision")
            assert not same_batch and not mind.executed_tools
            return tool_result("", ["fetch_replacement"])

    mind.model_invoker = VisionInvoker(mind)
    images = [bad, good] if same_batch else [bad]
    original = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": url}} for url in images]}]
    completion: dict = {}
    await run_think_loop(mind, base_messages=original, completion=completion, safety_limit=3)
    assert completion["reason"] == "completed"
    assert attempted == ([{bad, good}, {good}] if same_batch else [{bad}, {bad}, set(), {good}])
    assert mind.executed_tools == ([] if same_batch else ["fetch_replacement"])
    assert _sent_image_urls(completion["messages"]) == {bad, good}
