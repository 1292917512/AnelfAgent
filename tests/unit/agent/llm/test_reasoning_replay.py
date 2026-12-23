"""多轮工具推理按实际出站配置回传。"""

from __future__ import annotations

from copy import deepcopy
from unittest.mock import AsyncMock

import litellm
import pytest

from agent.context.message_schema import preserve_reasoning_fields
from agent.llm.llm_client import LLMClient, LLMClientConfig
from agent.llm.prompt_cache import count_breakpoints
from agent.llm.protocol import ChatProtocol
from agent.llm.reasoning import endpoint_key, standard_thinking
from agent.llm.types import ChatResult, ToolCall

_TOOLS = [{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}]


def _client(**overrides: object) -> LLMClient:
    params = dict(model="custom-alias", base_url="https://dashscope.aliyuncs.com/compatible-mode/v1", supports_reasoning=True,
                  thinking=standard_thinking(("off", "low")), chat_protocol="chat_completions")
    return LLMClient(LLMClientConfig(**{**params, **overrides}))


def _history(client: LLMClient) -> list[dict]:
    call = ToolCall.from_function("call_1", "lookup", "{}")
    result = ChatResult(content="查找", reasoning_content=" A\nB ", tool_calls=[call],
                        reasoning_origin=endpoint_key(client.config, ChatProtocol.CHAT_COMPLETIONS))
    assistant = {"role": "assistant", "content": result.content, "tool_calls": [call.raw]}
    preserve_reasoning_fields(assistant, result, tools_present=True)
    return [{"role": "system", "content": "固定"}, {"role": "user", "content": "查"}, assistant,
            {"role": "tool", "tool_call_id": call.id, "content": "23"}]


def test_chat_replay_does_not_leak_or_mutate_the_shared_chain() -> None:
    client = _client()
    history = _history(client)
    original = deepcopy(history)
    for target, options, tools in [
        (_client(base_url="https://b.example.test/v1"), None, _TOOLS),
        (_client(model="other"), None, _TOOLS),
        (client, {"reasoning_effort": "off"}, _TOOLS),
        (client, None, None),
    ]:
        wire = target._build_kwargs(history, options, tools)
        assert wire["messages"][-2] == {k: original[-2][k] for k in ("role", "content", "tool_calls")}
        assert wire["messages"][-1] == original[-1]
        assert "preserve_thinking" not in wire.get("extra_body", {})
    wire = client._build_kwargs(history, {"reasoning_effort": "low"}, _TOOLS)
    assert wire["messages"][-2]["reasoning_content"] == " A\nB "
    assert "_reasoning_origin" not in wire["messages"][-2]
    assert wire["extra_body"]["preserve_thinking"] is True
    assert wire["extra_body"]["reasoning_effort"] == "low"
    assert history == original


@pytest.mark.parametrize("overrides", [
    {"supports_reasoning": False}, {"supports_tools": False},
    {"extra_body": {"enable_thinking": False}}, {"extra_body": {"preserve_thinking": False}},
    {"request_params": {"thinking": {"type": "disabled"}}},
    {"extra_body": {"thinking": {"clear_thinking": True}}},
])
def test_explicit_settings_take_precedence(overrides: dict) -> None:
    client = _client(**overrides)
    wire = client._build_kwargs(_history(client), tools=_TOOLS)
    assert "reasoning_content" not in wire["messages"][-2]
    assert not wire.get("extra_body", {}).get("preserve_thinking")


def test_anthropic_interleaving_is_only_added_for_manual_thinking_with_tools(monkeypatch) -> None:
    monkeypatch.setattr("agent.llm.prompt_cache.anthropic_ttl_beta_headers", lambda _: {"anthropic-beta": "ttl"})
    for mode in ("enabled", "adaptive"):
        client = _client(api_type="anthropic", model="claude", extra_headers={"Anthropic-Beta": "custom"},
                         thinking={"param": "thinking.type", "on": mode, "off": "disabled"})
        for tools in (None, _TOOLS):
            kwargs = client._build_kwargs(_history(client), tools=tools)
            betas = [v for k, v in kwargs["extra_headers"].items() if k.lower() == "anthropic-beta"]
            expected = ["ttl", "custom"]
            if tools and mode == "enabled":
                expected.append("interleaved-thinking-2025-05-14")
            assert len(betas) == 1 and betas[0].split(",") == expected
            assert "reasoning_content" not in kwargs["messages"][-2]


def _bad_request(message: str) -> Exception:
    return litellm.BadRequestError(message, model="model", llm_provider="openai")


async def test_rejected_interleaving_beta_keeps_other_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client(api_type="anthropic", extra_headers={"anthropic-beta": "custom"},
                     thinking={"param": "thinking.type", "on": "enabled"})
    beta = "interleaved-thinking-2025-05-14"
    send = AsyncMock(side_effect=[_bad_request(f"Unsupported beta: {beta}"), "ok"])
    monkeypatch.setattr(litellm, "acompletion", send)
    kwargs = client._build_kwargs(_history(client), tools=_TOOLS)
    assert await client._start_completion(kwargs) == "ok"
    before, after = [c.kwargs["extra_headers"]["anthropic-beta"] for c in send.await_args_list]
    assert before == f"{after},{beta}" and "custom" in after
    assert client._build_kwargs(_history(client), tools=_TOOLS)["extra_headers"]["anthropic-beta"] == after


async def test_independent_rejections_keep_tool_results_and_effort(monkeypatch) -> None:
    client = _client(cache_system_prompt=True)
    history = _history(client)
    send = AsyncMock(side_effect=[
        _bad_request("Unknown parameter: preserve_thinking"),
        _bad_request("messages[2].reasoning_content: extra inputs are not permitted"),
        _bad_request("Unknown parameter: cache_control"), "ok", "ok",
    ])
    monkeypatch.setattr(litellm, "acompletion", send)
    for _ in range(2):
        kwargs = client._build_kwargs(history, {"reasoning_effort": "low"}, _TOOLS)
        assert await client._start_completion(kwargs) == "ok"
    requests = [item.kwargs for item in send.await_args_list]
    assert [count_breakpoints(req["messages"]) for req in requests] == [1, 1, 1, 0, 0]
    assert ["preserve_thinking" in req["extra_body"] for req in requests] == [True, False, False, False, False]
    assert ["reasoning_content" in req["messages"][-2] for req in requests] == [True, True, False, False, False]
    for req in requests:
        assert req["extra_body"]["reasoning_effort"] == "low"
        assert req["messages"][-1] == history[-1]
    assert any("reasoning_content" in issue for issue in client.get_runtime_issues())
    client.update_config(model="qwen3.6-plus")
    assert not client.get_runtime_issues()
    assert client._build_kwargs(_history(client), tools=_TOOLS)["extra_body"]["preserve_thinking"]


@pytest.mark.parametrize("message", [
    "Missing required field: messages[2].reasoning_content",
    "The reasoning_content in thinking mode must be passed back to the API",
    "Unsupported tool_choice, reasoning_content required",
    "cyber_policy: unsupported reasoning_content",
])
async def test_unrelated_errors_do_not_disable_replay(monkeypatch, message: str) -> None:
    client = _client()
    send = AsyncMock(side_effect=_bad_request(message))
    monkeypatch.setattr(litellm, "acompletion", send)
    with pytest.raises(litellm.BadRequestError):
        await client._start_completion(client._build_kwargs(_history(client), tools=_TOOLS))
    send.assert_awaited_once()
    assert not client.get_runtime_issues()
