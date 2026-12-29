from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agent.llm.llm_client import (
    API_TYPES,
    LLMClient,
    LLMClientConfig,
    LLMNotConfiguredError,
)


def _response(*, choices: list[Any], usage: Any = None) -> Any:
    return SimpleNamespace(
        choices=choices,
        usage=usage,
        model="test-model",
        model_dump=lambda: {"choices": []},
    )


def test_config_rejects_invalid_values() -> None:
    with pytest.raises(ValueError, match="temperature"):
        LLMClientConfig(temperature=3)
    with pytest.raises(ValueError, match="api_type"):
        LLMClientConfig(api_type="unknown")
    with pytest.raises(ValueError, match="model_types"):
        LLMClientConfig(model_types=["invalid"])


def test_model_prefix_is_not_duplicated() -> None:
    config = LLMClientConfig(model="openai/gpt-4.1", api_type="openai")
    assert config.litellm_model == "openai/gpt-4.1"

    openrouter = LLMClientConfig(
        model="anthropic/claude-sonnet-4",
        api_type="openrouter",
    )
    assert openrouter.litellm_model == "openrouter/anthropic/claude-sonnet-4"


@pytest.mark.parametrize("api_type", API_TYPES)
def test_every_declared_provider_builds_a_model_identifier(api_type: str) -> None:
    config = LLMClientConfig(model="model", api_type=api_type)
    assert config.litellm_model.endswith("/model")

    from agent.llm.protocol import TransportMode, get_provider_capability
    from agent.llm.providers.catalog import CATALOG

    provider = CATALOG[api_type]
    route = get_provider_capability(api_type)
    if not provider.exportable:
        assert route.create is TransportMode.UNSUPPORTED
        return
    assert provider.model_name(config.litellm_model) == config.litellm_model
    assert provider.model_name(config.litellm_model, embedding=True) == config.litellm_embed_model
    assert provider.model_name(config.litellm_embed_model) == config.litellm_model
    if provider.native_responses:
        assert route.create is TransportMode.NATIVE and provider.responses.client == "handler"
    else:
        assert route.create is TransportMode.BRIDGE and provider.responses is provider.chat
    for endpoint in (provider.chat, provider.embedding):
        base = endpoint.api_base(provider.endpoint)
        assert endpoint.api_base(base) == base


def test_build_kwargs_routes_provider_parameters() -> None:
    client = LLMClient(LLMClientConfig(
        model="o3",
        supports_reasoning=True,
        request_params={"api_version": "2025-01-01"},
        extra_body={"custom": True},
        thinking={"param": "reasoning_effort", "map": {"high": "high"}},
    ))

    kwargs = client._build_kwargs(
        [{"role": "user", "content": "hello"}],
        {"reasoning_effort": "high"},
    )

    assert kwargs["api_version"] == "2025-01-01"
    assert kwargs["extra_body"] == {
        "custom": True, "reasoning_split": True, "reasoning_effort": "high",
    }


def test_request_params_cannot_override_reserved_fields() -> None:
    with pytest.raises(ValueError, match="保留参数"):
        LLMClientConfig(
            model="gpt-4.1",
            request_params={"model": "other"},
        )


def test_anthropic_does_not_send_top_p() -> None:
    client = LLMClient(LLMClientConfig(
        model="claude-sonnet-4",
        api_type="anthropic",
    ))
    kwargs = client._build_kwargs(
        [{"role": "user", "content": "hello"}],
        {"top_p": 0.5},
    )
    assert "top_p" not in kwargs


def test_unsupported_reasoning_effort_is_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """supports_reasoning=False 的模型静默忽略任何 effort 注入。"""
    client = LLMClient(LLMClientConfig(
        model="qwen3",
        api_type="ollama",
        supports_reasoning=False,
    ))
    kwargs = client._build_kwargs(
        [{"role": "user", "content": "hello"}],
        {"reasoning_effort": "high"},
    )
    assert "reasoning_effort" not in kwargs
    assert "extra_body" not in kwargs or "reasoning_effort" not in kwargs["extra_body"]


def test_adapt_messages_accepts_multimodal_system_content() -> None:
    client = LLMClient(LLMClientConfig(model="gpt-4.1"))
    adapted = client._adapt_messages([
        {"role": "system", "content": "rules"},
        {"role": "system", "content": [{"type": "text", "text": "more"}]},
        {"role": "user", "content": "hello"},
    ])
    assert adapted[0]["content"] == [
        {"type": "text", "text": "rules"},
        {"type": "text", "text": "more"},
    ]


def test_parse_empty_response_is_structured() -> None:
    client = LLMClient(LLMClientConfig(model="gpt-4.1"))
    result = client._parse_response(_response(choices=[]))
    assert result.content == ""
    assert result.finish_reason == "error"


def test_parse_tool_calls_skips_missing_function() -> None:
    malformed = SimpleNamespace(function=None, id="bad")
    assert LLMClient._parse_tool_calls([malformed]) == []


def test_parse_tool_calls_raw_always_carries_id() -> None:
    """上游端点缺 id 时本地合成 fallback id，且 raw 必须含规范 id 供 assistant 消息配对。"""
    # 对象形态（缺 id）
    obj_tc = SimpleNamespace(
        id=None,
        function=SimpleNamespace(name="read_memory_file", arguments="{}"),
    )
    # dict 形态（缺 id）
    dict_tc = {"type": "function", "function": {"name": "view_memory_outline", "arguments": "{}"}}
    result = LLMClient._parse_tool_calls([obj_tc, dict_tc])
    assert len(result) == 2
    for tc in result:
        assert tc.id, "fallback id 应被合成"
        assert tc.raw.get("id") == tc.id, f"raw 缺规范 id: {tc.raw}"
        assert tc.raw.get("type") == "function"
        assert tc.raw.get("function", {}).get("name") == tc.name


@pytest.mark.asyncio
async def test_unconfigured_client_fails_before_network() -> None:
    client = LLMClient(LLMClientConfig(model="", base_url=""))
    with pytest.raises(LLMNotConfiguredError):
        await client.chat([{"role": "user", "content": "hello"}])


@pytest.mark.asyncio
async def test_tool_choice_rejection_learns_and_downgrades(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """端点 400 拒绝强制 tool_choice：学习 → 降级 auto 重试 → 后续预防性降级。"""
    import litellm

    client = LLMClient(LLMClientConfig(
        model="qwen3.7-plus",
        api_type="anthropic",
        supports_forced_tool_choice=True,
    ))
    seen: list[Any] = []

    async def fake_acompletion(**kwargs: Any) -> Any:
        seen.append(kwargs.get("tool_choice"))
        if kwargs.get("tool_choice") not in (None, "auto", "none"):
            raise litellm.BadRequestError(
                '{"request_id":"ff2a66bb-180f-429b","code":"InvalidParameter",'
                '"message":"The tool_choice parameter does not support being '
                'set to required or object in thinking mode"}',
                model="m", llm_provider="anthropic",
            )
        return "ok"

    monkeypatch.setattr("agent.llm.llm_client.litellm.acompletion", fake_acompletion)

    kwargs = {"model": "m", "messages": [], "tool_choice": "required"}
    from agent.llm.request_observation import RequestObservation

    observation = RequestObservation()
    assert await client._start_completion(kwargs, observation) == "ok"
    first, retry = observation.attempts
    assert [first["attempt"], retry["attempt"]] == [1, 2]
    assert first["fields"]["tool_choice"] != retry["fields"]["tool_choice"]
    assert first["fields"]["messages"] == retry["fields"]["messages"] == []
    assert retry["protocol"] == "chat_completions"
    assert seen == ["required", "auto"]
    assert client._learned_no_forced_tool_choice

    # 学习后 _resolve_tool_choice 预防性降级，不再触发 400
    assert client._resolve_tool_choice("required") == "auto"
    assert client._resolve_tool_choice(
        {"type": "function", "function": {"name": "decide"}}
    ) == "auto"
    assert client._resolve_tool_choice("none") == "none"


@pytest.mark.asyncio
async def test_unrelated_bad_request_is_not_learned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """与 tool_choice 无关的 400 不触发学习、不重试，原样抛出。"""
    import litellm

    client = LLMClient(LLMClientConfig(
        model="qwen3.7-plus",
        api_type="anthropic",
        supports_forced_tool_choice=True,
    ))

    async def fake_acompletion(**kwargs: Any) -> Any:
        raise litellm.BadRequestError(
            '{"code":"InvalidParameter","message":"messages: text content '
            'blocks must be non-empty"}',
            model="m", llm_provider="anthropic",
        )

    monkeypatch.setattr("agent.llm.llm_client.litellm.acompletion", fake_acompletion)

    kwargs = {"model": "m", "messages": [], "tool_choice": "required"}
    with pytest.raises(litellm.BadRequestError):
        await client._start_completion(kwargs)
    assert not client._learned_no_forced_tool_choice


# ==================================================================
# 端点参数学习（temperature/top_p 等被拒参数移除）
# ==================================================================

@pytest.mark.asyncio
async def test_temperature_rejection_learned_and_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """temperature 被拒 → 移除重试并缓存，后续请求预防性跳过。"""
    import litellm

    client = LLMClient(LLMClientConfig(
        model="k3", api_type="openai", temperature=0.7,
    ))

    calls = {"n": 0, "kwargs": []}

    async def fake_acompletion(**kwargs: Any) -> Any:
        calls["n"] += 1
        calls["kwargs"].append(dict(kwargs))
        if calls["n"] == 1:
            raise litellm.BadRequestError(
                "invalid temperature: only 1 is allowed for this model",
                model="k3", llm_provider="openai",
            )
        return SimpleNamespace(choices=[])

    monkeypatch.setattr("agent.llm.llm_client.litellm.acompletion", fake_acompletion)

    kwargs = {"model": "k3", "messages": [], "temperature": 0.7}
    await client._start_completion(kwargs)
    assert calls["n"] == 2
    assert "temperature" not in calls["kwargs"][1]
    assert "temperature" in client._learned_dropped_params

    params = client._gen_params({"temperature": 0.5})
    assert "temperature" not in params


@pytest.mark.asyncio
async def test_top_p_rejection_learned_and_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """top_p 被拒 → 移除重试并缓存。"""
    import litellm

    client = LLMClient(LLMClientConfig(
        model="k3", api_type="openai", top_p=0.9,
    ))

    calls = {"n": 0}

    async def fake_acompletion(**kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise litellm.BadRequestError(
                "invalid top_p: not supported by this endpoint",
                model="k3", llm_provider="openai",
            )
        return SimpleNamespace(choices=[])

    monkeypatch.setattr("agent.llm.llm_client.litellm.acompletion", fake_acompletion)

    kwargs = {"model": "k3", "messages": [], "top_p": 0.9}
    await client._start_completion(kwargs)
    assert calls["n"] == 2
    assert "top_p" in client._learned_dropped_params


@pytest.mark.asyncio
async def test_unrelated_param_rejection_is_not_learned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """参数学习只命中模式匹配的报错；其它 400 仍正常抛、不缓存。"""
    import litellm

    client = LLMClient(LLMClientConfig(
        model="k3", api_type="openai", temperature=0.7,
    ))

    async def fake_acompletion(**kwargs: Any) -> Any:
        raise litellm.BadRequestError(
            "some unrelated request error",
            model="k3", llm_provider="openai",
        )

    monkeypatch.setattr("agent.llm.llm_client.litellm.acompletion", fake_acompletion)

    kwargs = {"model": "k3", "messages": [], "temperature": 0.7}
    with pytest.raises(litellm.BadRequestError):
        await client._start_completion(kwargs)
    assert "temperature" not in client._learned_dropped_params


def test_drop_learned_params_no_op_when_empty() -> None:
    """空学习集合时预防性过滤零开销、kwargs 不变。"""
    client = LLMClient(LLMClientConfig(model="m", api_type="openai"))
    kwargs = {"temperature": 0.7, "top_p": 0.9}
    client._drop_learned_params(kwargs)
    assert kwargs == {"temperature": 0.7, "top_p": 0.9}


@pytest.mark.asyncio
async def test_embedding_uses_proxy_and_provider_params(monkeypatch: pytest.MonkeyPatch) -> None:
    client = LLMClient(LLMClientConfig(
        model="text-embedding-3-small",
        proxy_mode="proxy",
        request_params={"dimensions": 256},
        extra_body={"custom": "value"},
    ))
    call = AsyncMock(return_value=SimpleNamespace(
        data=[{"embedding": [0.1, 0.2]}],
    ))
    monkeypatch.setattr("agent.llm.llm_client.litellm.aembedding", call)

    result = await client.embed(["hello"])

    assert result == [[0.1, 0.2]]
    kwargs = call.await_args.kwargs
    assert "http_client" not in kwargs
    await client.close()
    assert kwargs["dimensions"] == 256
    assert kwargs["extra_body"] == {"custom": "value"}


@pytest.mark.asyncio
async def test_stream_reassembles_tools_and_closes(monkeypatch: pytest.MonkeyPatch) -> None:
    function_a = SimpleNamespace(name="lookup", arguments='{"q":')
    function_b = SimpleNamespace(name=None, arguments='"x"}')
    chunks = [
        SimpleNamespace(
            choices=[SimpleNamespace(
                delta=SimpleNamespace(
                    content="",
                    reasoning_content=None,
                    reasoning_details=None,
                    tool_calls=[SimpleNamespace(index=0, id="call-1", function=function_a)],
                ),
                finish_reason=None,
            )],
            usage=None,
        ),
        SimpleNamespace(
            choices=[SimpleNamespace(
                delta=SimpleNamespace(
                    content="",
                    reasoning_content=None,
                    reasoning_details=None,
                    tool_calls=[SimpleNamespace(index=0, id=None, function=function_b)],
                ),
                finish_reason="tool_calls",
            )],
            usage=None,
        ),
    ]

    class FakeStream:
        def __init__(self) -> None:
            self.closed = False

        def __aiter__(self):
            async def iterator():
                for chunk in chunks:
                    yield chunk
            return iterator()

        async def aclose(self) -> None:
            self.closed = True

    stream = FakeStream()
    monkeypatch.setattr(
        "agent.llm.llm_client.litellm.acompletion",
        AsyncMock(return_value=stream),
    )
    client = LLMClient(LLMClientConfig(model="gpt-4.1"))

    deltas = [delta async for delta in client.chat_stream(
        [{"role": "user", "content": "hello"}],
    )]

    tool_calls = [tool for delta in deltas for tool in delta.tool_calls]
    assert len(tool_calls) == 1
    assert tool_calls[0].arguments == '{"q":"x"}'
    assert stream.closed is True


def test_normalize_tc_index_coerces_mixed_types() -> None:
    """provider 可能把 tool_call.index 返回为字符串，必须归一化为 int。"""
    assert LLMClient._normalize_tc_index(None, 0) == 0
    assert LLMClient._normalize_tc_index(0, 0) == 0
    assert LLMClient._normalize_tc_index("1", 0) == 1
    assert LLMClient._normalize_tc_index("abc", 3) == 3
    assert LLMClient._normalize_tc_index(2.0, 0) == 2


@pytest.mark.asyncio
async def test_stream_mixed_index_types_do_not_crash(monkeypatch: pytest.MonkeyPatch) -> None:
    """复现历史 bug：流式 chunk 中 tool_call.index 混合 int/str 时，
    sorted(tc_bufs) 抛 '<' not supported between instances of 'int' and 'str'。"""
    chunks = [
        SimpleNamespace(
            choices=[SimpleNamespace(
                delta=SimpleNamespace(
                    content="",
                    reasoning_content=None,
                    reasoning_details=None,
                    tool_calls=[
                        SimpleNamespace(index="0", id="call-1", function=SimpleNamespace(
                            name="lookup", arguments='{"q":')),
                        SimpleNamespace(index=1, id="call-2", function=SimpleNamespace(
                            name="send", arguments='{"x":')),
                    ],
                ),
                finish_reason=None,
            )],
            usage=None,
        ),
        SimpleNamespace(
            choices=[SimpleNamespace(
                delta=SimpleNamespace(
                    content="",
                    reasoning_content=None,
                    reasoning_details=None,
                    tool_calls=[
                        SimpleNamespace(index=0, id=None, function=SimpleNamespace(
                            name=None, arguments='1}')),
                        SimpleNamespace(index="1", id=None, function=SimpleNamespace(
                            name=None, arguments='2}')),
                    ],
                ),
                finish_reason="tool_calls",
            )],
            usage=None,
        ),
    ]

    class FakeStream:
        def __aiter__(self):
            async def iterator():
                for chunk in chunks:
                    yield chunk
            return iterator()

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(
        "agent.llm.llm_client.litellm.acompletion",
        AsyncMock(return_value=FakeStream()),
    )
    client = LLMClient(LLMClientConfig(model="gpt-4.1"))

    deltas = [delta async for delta in client.chat_stream(
        [{"role": "user", "content": "hello"}],
    )]

    tool_calls = [tool for delta in deltas for tool in delta.tool_calls]
    assert [t.name for t in tool_calls] == ["lookup", "send"]
    assert tool_calls[0].arguments == '{"q":1}'
    assert tool_calls[1].arguments == '{"x":2}'


@pytest.mark.asyncio
async def test_stream_consumer_cancel_closes_underlying_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chunk = SimpleNamespace(
        choices=[SimpleNamespace(
            delta=SimpleNamespace(
                content="hello",
                reasoning_content=None,
                reasoning_details=None,
                tool_calls=None,
            ),
            finish_reason=None,
        )],
        usage=None,
    )

    class FakeStream:
        def __init__(self) -> None:
            self.closed = False

        def __aiter__(self):
            async def iterator():
                yield chunk
                await asyncio.sleep(60)
            return iterator()

        async def aclose(self) -> None:
            self.closed = True

    stream = FakeStream()
    monkeypatch.setattr(
        "agent.llm.llm_client.litellm.acompletion",
        AsyncMock(return_value=stream),
    )
    client = LLMClient(LLMClientConfig(model="gpt-4.1"))
    generator = client.chat_stream([{"role": "user", "content": "hello"}])

    await anext(generator)
    await generator.aclose()

    assert stream.closed is True


@pytest.mark.asyncio
async def test_anthropic_network_modes_are_concurrent_without_environment_mutation(monkeypatch):
    import os

    monkeypatch.setenv("HTTPS_PROXY", "http://unrelated:7890")
    arrived = asyncio.Event()
    observed = []
    response = _response(choices=[SimpleNamespace(
        message=SimpleNamespace(content="ok", tool_calls=None), finish_reason="stop",
    )])
    async def complete(**kwargs):
        observed.append(kwargs["client"].client._transport.mode())
        if len(observed) == 2:
            arrived.set()
        await asyncio.wait_for(arrived.wait(), 2)
        assert os.environ["HTTPS_PROXY"] == "http://unrelated:7890"
        return response
    monkeypatch.setattr("agent.llm.llm_client.litellm.acompletion", complete)
    clients = [LLMClient(LLMClientConfig(model="claude", api_type="anthropic", proxy_mode=mode))
               for mode in ("direct", "proxy")]
    try:
        await asyncio.gather(*(client.chat([{"role": "user", "content": "hi"}]) for client in clients))
        assert observed == ["direct", "proxy"]
    finally:
        await asyncio.gather(*(client.close() for client in clients))


@pytest.mark.asyncio
async def test_network_mode_update_reuses_client_with_current_policy() -> None:
    client = LLMClient(LLMClientConfig(model="gpt-4.1", proxy_mode="direct"))
    http = client._get_http_client()
    client.update_config(proxy_mode="proxy")
    assert client._get_http_client() is http
    assert http._transport.mode() == "proxy"
    await client.close()
    assert http.is_closed


def _tool() -> list[dict[str, Any]]:
    return [{
        "type": "function",
        "function": {
            "name": "get_time",
            "description": "获取当前时间",
            "parameters": {"type": "object", "properties": {}},
        },
    }]


def test_forced_tool_choice_downgraded_when_unsupported() -> None:
    messages = [{"role": "user", "content": "hi"}]
    kimi = LLMClient(LLMClientConfig(
        model="k3[1m]", api_type="anthropic", supports_forced_tool_choice=False,
    ))
    kwargs = kimi._build_kwargs(messages, tools=_tool(), tool_choice="required")
    assert kwargs["tool_choice"] == "auto"
    # auto / none 与 thinking 兼容，原样保留
    for safe in ("auto", "none"):
        kwargs = kimi._build_kwargs(messages, tools=_tool(), tool_choice=safe)
        assert kwargs["tool_choice"] == safe
    # 默认开启：required 原样透传
    normal = LLMClient(LLMClientConfig(model="claude", api_type="anthropic"))
    kwargs = normal._build_kwargs(messages, tools=_tool(), tool_choice="required")
    assert kwargs["tool_choice"] == "required"


def test_tool_choice_downgrade_logged_once(monkeypatch) -> None:
    """显式配置 supports_forced_tool_choice=False 静默降级（用户已知行为）；
    仅端点 400 学习到的意外降级产生 WARNING（每客户端仅首次）。"""
    import agent.llm.llm_client as client_mod

    warnings: list[str] = []
    monkeypatch.setattr(
        client_mod, "log",
        lambda msg, level="INFO", tag=None: warnings.append(msg) if level == "WARNING" else None,
    )
    # 显式配置：静默降级，无 WARNING
    kimi = LLMClient(LLMClientConfig(
        model="k3[1m]", api_type="anthropic", supports_forced_tool_choice=False,
    ))
    assert kimi._resolve_tool_choice("required") == "auto"
    assert kimi._resolve_tool_choice({"type": "function", "function": {"name": "x"}}) == "auto"
    assert not warnings

    # 学习到的限制（配置预判失败）：WARNING 一次
    learned = LLMClient(LLMClientConfig(model="k3[1m]", api_type="anthropic"))
    learned._learned_no_forced_tool_choice = True
    assert learned._resolve_tool_choice("required") == "auto"
    assert learned._resolve_tool_choice("required") == "auto"
    assert learned._resolve_tool_choice({"type": "function", "function": {"name": "x"}}) == "auto"
    assert learned._resolve_tool_choice("auto") == "auto"  # 非强制值不触发
    assert len(warnings) == 1
    assert "降级" in warnings[0] and "k3[1m]" in warnings[0]


def test_supports_forced_tool_choice_serialization() -> None:
    config = LLMClientConfig(model="m", supports_forced_tool_choice=False)
    assert config.to_dict()["supports_forced_tool_choice"] is False
    assert config.to_model_dict()["supports_forced_tool_choice"] is False
    restored = LLMClientConfig.from_dict(config.to_dict())
    assert restored.supports_forced_tool_choice is False
    # 旧配置无此字段时默认 True
    legacy = {k: v for k, v in config.to_dict().items() if k != "supports_forced_tool_choice"}
    assert LLMClientConfig.from_dict(legacy).supports_forced_tool_choice is True


# ------------------------------------------------------------------
# reasoning_effort：每模型专属 + thinking 契约驱动的下发
# ------------------------------------------------------------------


def test_per_model_reasoning_effort_used_when_caller_omits() -> None:
    """调用方未传 effort 时回落当前协议可用的模型专属等级。"""
    client = LLMClient(LLMClientConfig(
        model="o3", supports_reasoning=True, reasoning_effort="low",
        thinking={"param": "reasoning_effort", "map": {"low": "low"}},
    ))
    kwargs = client._build_kwargs([{"role": "user", "content": "hi"}])
    assert kwargs["extra_body"]["reasoning_effort"] == "low"


def test_caller_effort_overrides_per_model() -> None:
    client = LLMClient(LLMClientConfig(
        model="o3", supports_reasoning=True, reasoning_effort="low",
        thinking={"param": "reasoning_effort", "map": {"low": "low", "high": "high"}},
    ))
    kwargs = client._build_kwargs(
        [{"role": "user", "content": "hi"}], {"reasoning_effort": "high"},
    )
    assert kwargs["extra_body"]["reasoning_effort"] == "high"


def test_invalid_caller_effort_raises() -> None:
    client = LLMClient(LLMClientConfig(model="o3", supports_reasoning=True))
    with pytest.raises(ValueError, match="reasoning_effort"):
        client._build_kwargs(
            [{"role": "user", "content": "hi"}], {"reasoning_effort": "ultra"},
        )


def test_config_normalizes_per_model_effort_in_constructor() -> None:
    """__post_init__ 将非法每模型 effort 归一为空 + 合法值统一小写。"""
    cfg = LLMClientConfig(model="o3", reasoning_effort="garbage")
    assert cfg.reasoning_effort == ""
    cfg = LLMClientConfig(model="o3", reasoning_effort=" XHigh ")
    assert cfg.reasoning_effort == "xhigh"


def test_to_model_dict_only_emits_reasoning_effort_when_non_empty() -> None:
    cfg = LLMClientConfig(model="o3", supports_reasoning=True)
    assert "reasoning_effort" not in cfg.to_model_dict()
    cfg = LLMClientConfig(
        model="o3", supports_reasoning=True, reasoning_effort="high",
    )
    assert cfg.to_model_dict()["reasoning_effort"] == "high"


def test_non_reasoning_model_ignores_effort() -> None:
    """supports_reasoning=False 时静默忽略任何 effort 注入。"""
    client = LLMClient(LLMClientConfig(model="m", supports_reasoning=False))
    kwargs = client._build_kwargs(
        [{"role": "user", "content": "hi"}], {"reasoning_effort": "high"},
    )
    assert "extra_body" not in kwargs or "reasoning_effort" not in kwargs["extra_body"]


def test_off_requires_contract() -> None:
    """未确认关闭能力时不发送 none。"""
    client = LLMClient(LLMClientConfig(model="o3", supports_reasoning=True))
    kwargs = client._build_kwargs(
        [{"role": "user", "content": "hi"}], {"reasoning_effort": "off"},
    )
    assert "reasoning_effort" not in kwargs["extra_body"]


# ------------------------------------------------------------------
# thinking 契约驱动的下发（引擎零模型特判，只读配置）
# ------------------------------------------------------------------


def test_contract_map_levels_via_reasoning_effort() -> None:
    """有档位的契约（GLM-5.3 形态）：按 map 映射到 reasoning_effort。"""
    client = LLMClient(LLMClientConfig(
        model="glm-5.3", supports_reasoning=True,
        thinking={"param": "reasoning_effort",
                  "map": {"low": "low", "medium": "high", "high": "high",
                          "xhigh": "max", "max": "max"},
                  "off": "low"},
    ))
    for effort, native in {"low": "low", "medium": "high", "xhigh": "max",
                           "max": "max"}.items():
        kwargs = client._build_kwargs(
            [{"role": "user", "content": "hi"}], {"reasoning_effort": effort},
        )
        assert kwargs["extra_body"]["reasoning_effort"] == native, effort


def test_contract_identity_seven_levels() -> None:
    """七档同构契约（GLM-5.2 形态）：全档透传，off→none。"""
    client = LLMClient(LLMClientConfig(
        model="glm-5.2", supports_reasoning=True,
        thinking={"param": "reasoning_effort",
                  "map": {"minimal": "minimal", "low": "low", "medium": "medium",
                          "high": "high", "xhigh": "xhigh", "max": "max"},
                  "off": "none"},
    ))
    kwargs = client._build_kwargs(
        [{"role": "user", "content": "hi"}], {"reasoning_effort": "max"},
    )
    assert kwargs["extra_body"]["reasoning_effort"] == "max"
    kwargs = client._build_kwargs(
        [{"role": "user", "content": "hi"}], {"reasoning_effort": "off"},
    )
    assert kwargs["extra_body"]["reasoning_effort"] == "none"


def test_contract_toggle_type_field() -> None:
    """开关型契约（GLM-4.6v 形态）：填嵌套 thinking.type。"""
    client = LLMClient(LLMClientConfig(
        model="glm-4.6v", supports_reasoning=True,
        thinking={"param": "thinking.type", "on": "enabled", "off": "disabled"},
    ))
    kwargs = client._build_kwargs(
        [{"role": "user", "content": "hi"}], {"reasoning_effort": "high"},
    )
    assert kwargs["extra_body"]["thinking"] == {"type": "enabled"}
    kwargs = client._build_kwargs(
        [{"role": "user", "content": "hi"}], {"reasoning_effort": "off"},
    )
    assert kwargs["extra_body"]["thinking"] == {"type": "disabled"}


def test_contract_no_off_skips_param() -> None:
    """无法关闭的契约（K3 形态，无 off）：off 不下发任何思考参数。"""
    client = LLMClient(LLMClientConfig(
        model="k3", supports_reasoning=True,
        thinking={"param": "reasoning_effort",
                  "map": {"low": "low", "high": "high", "max": "max"}},
    ))
    kwargs = client._build_kwargs(
        [{"role": "user", "content": "hi"}], {"reasoning_effort": "off"},
    )
    assert "extra_body" not in kwargs or "reasoning_effort" not in kwargs.get("extra_body", {})


def test_contract_unlisted_level_skips() -> None:
    """契约 map 未列出的档位视为不支持，静默不下发。"""
    client = LLMClient(LLMClientConfig(
        model="m", supports_reasoning=True,
        thinking={"param": "reasoning_effort", "map": {"high": "high"}},
    ))
    kwargs = client._build_kwargs(
        [{"role": "user", "content": "hi"}], {"reasoning_effort": "low"},
    )
    assert "reasoning_effort" not in kwargs.get("extra_body", {})


def test_contract_adaptive_value() -> None:
    """开关型 adaptive 契约（MiniMax-M3 形态）：on 值可以是 adaptive。"""
    client = LLMClient(LLMClientConfig(
        model="MiniMax-M3", supports_reasoning=True,
        thinking={"param": "thinking.type", "on": "adaptive", "off": "disabled"},
    ))
    kwargs = client._build_kwargs(
        [{"role": "user", "content": "hi"}], {"reasoning_effort": "high"},
    )
    assert kwargs["extra_body"]["thinking"] == {"type": "adaptive"}


def test_thinking_payload_merges_with_existing_extra_body() -> None:
    """thinking 适配产物与用户/内置工具的 extra_body 浅合并，不互相覆盖。"""
    client = LLMClient(LLMClientConfig(
        model="m", supports_reasoning=True,
        extra_body={"custom_field": "value"},
        thinking={"param": "thinking.type", "on": "enabled"},
    ))
    kwargs = client._build_kwargs(
        [{"role": "user", "content": "hi"}], {"reasoning_effort": "high"},
    )
    assert kwargs["extra_body"]["thinking"] == {"type": "enabled"}
    assert kwargs["extra_body"]["custom_field"] == "value"


def test_invalid_contract_cannot_enable_overrides() -> None:
    """非法 thinking 契约在配置校验时被清空，忽略档位覆盖。"""
    cfg = LLMClientConfig(
        model="m", supports_reasoning=True,
        thinking={"map": {"high": "high"}},  # 缺 param → 非法
    )
    assert cfg.thinking == {}  # __post_init__ 已清空
    client = LLMClient(cfg)
    kwargs = client._build_kwargs(
        [{"role": "user", "content": "hi"}], {"reasoning_effort": "high"},
    )
    assert "reasoning_effort" not in kwargs["extra_body"]


def test_thinking_contract_serialization() -> None:
    """thinking 契约在 to_model_dict / to_dict 中按需序列化。"""
    spec = {"param": "thinking.type", "on": "enabled", "off": "disabled"}
    cfg = LLMClientConfig(model="m", supports_reasoning=True, thinking=spec)
    assert cfg.to_model_dict()["thinking"] == spec
    assert cfg.to_dict()["thinking"] == spec
    empty = LLMClientConfig(model="m", supports_reasoning=True)
    assert "thinking" not in empty.to_model_dict()
    assert "thinking" not in empty.to_dict()


class TestPromptCacheKey:
    """供应商缓存亲和键：绑定 scope 时携带 prompt_cache_key，未绑定/关闭时不携带。"""

    def _client(self) -> LLMClient:
        return LLMClient(LLMClientConfig(model="gpt-4.1", api_type="openai"))

    def test_scope_bound_carries_key(self) -> None:
        from agent.llm.scope_usage import bind_usage_scope

        token = bind_usage_scope("user_u1")
        try:
            kwargs = self._client()._build_kwargs([{"role": "user", "content": "hi"}])
        finally:
            from agent.llm.scope_usage import usage_scope_var
            usage_scope_var.reset(token)
        from agent.llm.prompt_cache import session_cache_key
        key = kwargs["prompt_cache_key"]
        assert key == session_cache_key("user_u1")
        assert 0 < len(key) <= 64 and "user_u1" not in key and key != session_cache_key("group_u1")

    def test_unbound_scope_omits_key(self) -> None:
        kwargs = self._client()._build_kwargs([{"role": "user", "content": "hi"}])
        assert "prompt_cache_key" not in kwargs

    def test_disabled_by_config(self, monkeypatch) -> None:
        from agent.llm.scope_usage import bind_usage_scope, usage_scope_var

        monkeypatch.setattr(
            "agent.llm.prompt_cache.get_config_bool",
            lambda key, default=False: False if key == "prompt_cache_key_enabled" else default,
        )
        token = bind_usage_scope("user_u1")
        try:
            kwargs = self._client()._build_kwargs([{"role": "user", "content": "hi"}])
        finally:
            usage_scope_var.reset(token)
        assert "prompt_cache_key" not in kwargs

    def test_responses_path_via_extra(self) -> None:
        from agent.llm.scope_usage import bind_usage_scope, usage_scope_var

        token = bind_usage_scope("group_g1")
        try:
            kwargs = self._client()._build_responses_kwargs(
                [{"role": "user", "content": "hi"}], None, None, None)
        finally:
            usage_scope_var.reset(token)
        from agent.llm.prompt_cache import session_cache_key
        assert kwargs["extra"]["prompt_cache_key"] == session_cache_key("group_g1")

    @pytest.mark.parametrize("responses", [False, True])
    def test_request_key_follows_logical_call_and_recovers_from_explicit_rejection(self, responses):
        from agent.llm.prompt_cache import session_cache_key
        from agent.llm.request_observation import RequestObservation

        observer = RequestObservation()
        observer.cache_key = session_cache_key("user_qq:42")
        client = self._client()

        def build(target):
            if responses:
                return target._build_responses_kwargs([], None, None, None, observer=observer)
            return target._build_kwargs([], observer=observer)

        def key(body):
            return (body.get("extra") or {}).get("prompt_cache_key") if responses else body.get("prompt_cache_key")

        request = build(client)
        assert key(request) == observer.cache_key
        assert not key(build(LLMClient(LLMClientConfig(model="dummy", api_type="anthropic"))))
        assert key(build(self._client())) == observer.cache_key

        class Rejection(Exception):
            status_code = 400

        assert not client._learn_param_rejection(Rejection("invalid messages"), request)
        assert client._learn_param_rejection(Rejection("Unsupported parameter: prompt_cache_key"), request)
        assert not key(request) and not key(build(client))
        assert not client._learn_param_rejection(Rejection("Unsupported parameter: prompt_cache_key"), request)
        assert key(build(self._client())) == observer.cache_key

    def test_no_unowned_or_reflection_key_even_with_parent_billing(self):
        from agent.llm.prompt_cache import session_cache_key
        from agent.llm.request_observation import RequestObservation
        from agent.llm.scope_usage import bind_usage_scope, reset_usage_scope
        from core.conversation_scope import bind_scope, reset_scope

        assert not any(session_cache_key(k) for k in ["", "_global", "reflect:billing"])
        token = bind_usage_scope("user_qq:parent")
        try:
            assert "prompt_cache_key" not in self._client()._build_kwargs([], observer=RequestObservation())
            temporary = bind_scope("reflect:private")
            try:
                assert not session_cache_key() and not session_cache_key("user_qq:parent")
            finally:
                reset_scope(temporary)
        finally:
            reset_usage_scope(token)


class TestDescribeOutputBudget:
    """图片/视频描述输出预算：模型级配置 > 全局配置项 > 激进默认。"""

    def test_model_config_takes_priority(self) -> None:
        client = LLMClient(LLMClientConfig(model="k3", api_type="openai", max_tokens=2048))
        assert client._describe_output_budget() == 2048

    def test_global_config_applies_when_model_silent(self) -> None:
        client = LLMClient(LLMClientConfig(model="k3", api_type="openai"))
        assert client._describe_output_budget() == 16384

    def test_global_config_hot_adjustable(self, monkeypatch) -> None:
        client = LLMClient(LLMClientConfig(model="k3", api_type="openai"))
        # get_config_int 经函数内 import 使用，patch core.config 出口
        monkeypatch.setattr("core.config.get_config_int", lambda key, default: 8192 if key == "describe_output_budget" else default)
        assert client._describe_output_budget() == 8192
