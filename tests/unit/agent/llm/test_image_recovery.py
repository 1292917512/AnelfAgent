from __future__ import annotations

from unittest.mock import AsyncMock

import litellm
import pytest

from agent.llm.config import LLMClientConfig
from agent.llm.image_recovery import (
    alternate_image_url_format,
    has_image_inputs,
    image_input_sources,
    images_for_model,
    is_image_input_error,
    repair_chat_image_urls,
    strip_image_inputs_for_recovery,
)


def _messages() -> list[dict]:
    return [{
        "role": "user",
        "content": [
            {"type": "text", "text": "请识别图片"},
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,abc"}},
        ],
    }]


def test_image_input_error_is_scoped_to_messages_with_image_blocks() -> None:
    messages = _messages()
    assert has_image_inputs(messages)
    assert is_image_input_error(RuntimeError("图片输入格式/解析错误"), messages)
    assert not is_image_input_error(RuntimeError("图片输入格式/解析错误"), [{"role": "user", "content": "文本"}])


async def test_chat_url_repair_stays_at_the_rejecting_endpoint(monkeypatch) -> None:
    from agent.llm.llm_client import LLMClient

    client = LLMClient(LLMClientConfig(model="test", api_type="openai"))
    messages = _messages()
    sent: list[list[dict]] = []

    async def send(**request: object) -> str:
        payload = request["messages"]
        assert isinstance(payload, list)
        sent.append(payload)
        if len(sent) == 1:
            raise litellm.BadRequestError("image_url must be a string", model="test", llm_provider="openai")
        return "ok"

    monkeypatch.setattr(litellm, "acompletion", send)
    try:
        assert await client._start_completion({"messages": messages}) == "ok"
        assert sent == [messages, alternate_image_url_format(messages)]
        for error, expected in (("invalid image", 1), ("image_url expected object", 1),
                                ("image_url: expected a string", 2), ("image_url invalid content_type", 1)):
            reject = AsyncMock(side_effect=litellm.BadRequestError(error, model="test", llm_provider="openai"))
            monkeypatch.setattr(litellm, "acompletion", reject)
            with pytest.raises(litellm.BadRequestError):
                await client._start_completion({"messages": messages})
            assert reject.await_count == expected
        assert isinstance(messages[0]["content"][1]["image_url"], dict)
    finally:
        await client.close()


def test_endpoint_repair_only_changes_rejected_shapes_and_preserves_other_failures() -> None:
    messages = _messages()
    messages[0]["content"].append({"type": "image_url", "image_url": "https://example.test/ok.png"})
    for reason, shape in [("image_url 必须是字符串", str),
                          ("Invalid type for 'messages[0].content[1].image_url': expected an object, got string", dict)]:
        adapted = repair_chat_image_urls(RuntimeError(reason), messages)
        assert adapted and all(isinstance(part["image_url"], shape) for part in adapted[0]["content"][1:])
        assert image_input_sources(adapted) == image_input_sources(messages)
        assert repair_chat_image_urls(RuntimeError(reason), adapted) is None
    assert not is_image_input_error(ConnectionError("connection lost loading image_url"), messages)
    assert not is_image_input_error(RuntimeError("content policy: invalid image"), messages)
    assert repair_chat_image_urls(RuntimeError("image_url.url must be a string"), messages) is None


def test_alternate_image_url_format_does_not_mutate_original() -> None:
    messages = _messages()
    alternate = alternate_image_url_format(messages)
    assert alternate is not None
    assert alternate[0]["content"][1]["image_url"] == "data:image/jpeg;base64,abc"
    assert isinstance(messages[0]["content"][1]["image_url"], dict)


def test_strip_image_inputs_keeps_text_and_appends_recovery_note() -> None:
    messages = _messages()
    recovered = strip_image_inputs_for_recovery(messages)
    assert len(recovered) == 2
    content = recovered[0]["content"]
    assert all(part.get("type") != "image_url" for part in content)
    assert any("原图暂未投送" in part.get("text", "") for part in content)
    assert "图片载荷" in recovered[-1]["content"]
    assert "显式指定 provider" in recovered[-1]["content"]
    assert isinstance(messages[0]["content"][1]["image_url"], dict)


def test_switch_adapts_only_incompatible_images_and_keeps_the_source_chain() -> None:
    messages = _messages()
    url = "https://example.test/original.jpg"
    messages[0]["content"].append({"type": "image_url", "image_url": url})
    messages.append({"role": "tool", "content": "原始回执", "tool_call_id": "read"})
    for fmt, expected in (("url", {url}), ("base64", {"data:image/jpeg;base64,abc"})):
        cfg = LLMClientConfig(name="target", supports_vision=True, vision_format=fmt)
        request = images_for_model(messages, cfg)
        assert image_input_sources(request) == expected
        assert len(request) == len(messages) and request[-1] is messages[-1]
        assert request[0]["content"][0] == messages[0]["content"][0]
    assert not has_image_inputs(images_for_model(messages, LLMClientConfig(supports_vision=False)))
    both = LLMClientConfig(supports_vision=True, vision_format="both", image_url_format="flat")
    flat = images_for_model(messages, both)
    assert all(isinstance(part["image_url"], str) for part in flat[0]["content"][1:])
    assert images_for_model(flat, both) is flat
    alternate = alternate_image_url_format(flat)
    assert alternate and alternate[-1] is messages[-1]
    assert strip_image_inputs_for_recovery(flat)[-2] is messages[-1]
    assert isinstance(messages[0]["content"][1]["image_url"], dict)
    assert len(image_input_sources(messages)) == 2
