"""供应商内置工具（builtin_tools）合并与配置序列化的单元测试。

chat_completions 路径：web_search 转译为 enable_search（chat 端点 tools 仅收
function），其余内置类型跳过；responses 路径：{"type": ...} 声明透传进 tools。
"""

from __future__ import annotations

import json

import httpx
import pytest

from agent.llm.config import LLMClientConfig
from agent.llm.llm_client import LLMClient
from agent.llm.providers import ProviderError
from agent.llm.request_observation import RequestObservation
from agent.llm.stream_aggregate import aggregate_with_idle_timeout


def _fn_tool(name: str) -> dict:
    return {
        "type": "function",
        "function": {"name": name, "description": "", "parameters": {"type": "object"}},
    }


def _client(builtin_tools: list) -> LLMClient:
    return LLMClient(LLMClientConfig(
        name="qwen-max",
        model="qwen-max",
        api_type="dashscope",
        builtin_tools=builtin_tools,
    ))


def test_config_rejects_invalid_builtin_tools() -> None:
    with pytest.raises(ValueError, match="builtin_tools"):
        LLMClientConfig(builtin_tools="web_search")
    with pytest.raises(ValueError, match="builtin_tools"):
        LLMClientConfig(builtin_tools=[""])
    with pytest.raises(ValueError, match="builtin_tools"):
        LLMClientConfig(builtin_tools=[{"name": "web_search"}])


def test_normalized_builtin_tools() -> None:
    cfg = LLMClientConfig(builtin_tools=[
        "web_search",
        {"type": "code_interpreter", "code_interpreter": {"timeout": 30}},
    ])
    normalized = cfg.normalized_builtin_tools()
    assert normalized == [
        {"type": "web_search"},
        {"type": "code_interpreter", "code_interpreter": {"timeout": 30}},
    ]
    # copy-on-write：归一化结果是副本，改写不影响共享配置
    normalized[1]["type"] = "mutated"
    assert cfg.builtin_tools[1]["type"] == "code_interpreter"


# ── chat_completions 路径 ────────────────────────────────────────────


def test_chat_web_search_translates_to_enable_search() -> None:
    client = _client(["web_search"])
    merged, patch = client._merge_builtin_tools([_fn_tool("memorize")])
    assert merged == [_fn_tool("memorize")]
    assert patch == {"enable_search": True}


def test_chat_web_search_search_options_passthrough() -> None:
    client = _client([{"type": "web_search", "search_options": {"forced_search": True}}])
    _, patch = client._merge_builtin_tools([_fn_tool("memorize")])
    assert patch == {"enable_search": True, "search_options": {"forced_search": True}}


def test_chat_drops_conflicting_local_function_schema() -> None:
    """与生效内置工具同名的本地 function 工具被剔除（内置优先），其余保留。"""
    client = _client(["web_search"])
    merged, _ = client._merge_builtin_tools([_fn_tool("web_search"), _fn_tool("web_fetch")])
    assert merged == [_fn_tool("web_fetch")]


def test_chat_unsupported_builtin_types_are_skipped() -> None:
    """chat 端点无对应能力的内置类型跳过（同名本地工具保留），只告警一次。"""
    client = _client(["web_extractor", "code_interpreter", "t2i_search", "i2i_search"])
    tools = [_fn_tool("web_extractor"), _fn_tool("memorize")]
    merged, patch = client._merge_builtin_tools(tools)
    assert merged == tools
    assert patch == {}
    assert client._builtin_chat_warned is True


def test_chat_merge_without_config_returns_same_object() -> None:
    client = _client([])
    tools = [_fn_tool("memorize")]
    merged, patch = client._merge_builtin_tools(tools)
    assert merged is tools
    assert patch == {}


def test_chat_merge_does_not_mutate_inputs() -> None:
    cfg_dict = {"type": "web_search", "search_options": {"forced_search": True}}
    client = _client([cfg_dict])
    tools = [_fn_tool("web_search")]
    merged, _ = client._merge_builtin_tools(tools)
    assert tools == [_fn_tool("web_search")]
    assert client.config.builtin_tools[0] == cfg_dict


def test_build_kwargs_injects_enable_search_not_raw_tool() -> None:
    """wire tools 不含裸 {"type": ...} 声明（chat 端点会 400），搜索经 extra_body 启用。"""
    client = _client(["web_search", "code_interpreter"])
    kwargs = client._build_kwargs(
        [{"role": "user", "content": "hello"}],
        tools=[_fn_tool("web_search"), _fn_tool("memorize")],
    )
    assert kwargs["tools"] == [_fn_tool("memorize")]
    assert kwargs["extra_body"]["enable_search"] is True
    solo = client._build_kwargs([], tools=[_fn_tool("web_search")], tool_choice="auto")
    assert solo["extra_body"]["enable_search"] is True and "tools" not in solo and "tool_choice" not in solo


def test_build_kwargs_user_extra_body_wins_over_translation() -> None:
    """用户 extra_body 显式配置的 enable_search 覆盖内置转译产物。"""
    client = LLMClient(LLMClientConfig(
        name="qwen-max",
        model="qwen-max",
        api_type="dashscope",
        builtin_tools=["web_search"],
        extra_body={"enable_search": False},
    ))
    kwargs = client._build_kwargs(
        [{"role": "user", "content": "hello"}],
        tools=[_fn_tool("memorize")],
    )
    assert kwargs["extra_body"]["enable_search"] is False
    local = [_fn_tool("web_search")]
    assert client._build_kwargs([], tools=local)["tools"] == local


def test_build_kwargs_without_tools_does_not_inject() -> None:
    """折叠/摘要等无 tools 的辅助调用不注入内置工具。"""
    client = _client(["web_search"])
    kwargs = client._build_kwargs([{"role": "user", "content": "hello"}])
    assert "tools" not in kwargs
    assert "enable_search" not in (kwargs.get("extra_body") or {})


# ── responses 路径 ───────────────────────────────────────────────────


def test_responses_merge_appends_builtin_declarations() -> None:
    client = _client(["web_search", "code_interpreter"])
    tools = [_fn_tool("memorize"), _fn_tool("web_fetch")]
    merged = client._merge_responses_builtin_tools(tools)
    assert merged[:2] == tools
    assert merged[2:] == [{"type": "web_search"}, {"type": "code_interpreter"}]


def test_responses_merge_drops_conflicting_local_function_schema() -> None:
    client = _client(["web_search"])
    merged = client._merge_responses_builtin_tools([_fn_tool("web_search"), _fn_tool("web_fetch")])
    assert merged == [_fn_tool("web_fetch"), {"type": "web_search"}]


def test_responses_merge_without_config_returns_same_object() -> None:
    client = _client([])
    tools = [_fn_tool("memorize")]
    assert client._merge_responses_builtin_tools(tools) is tools


# ── 可选工具的路由与降级 ──────────────────────────────────────────────


@pytest.mark.parametrize("provider,endpoint", [
    ("openai", "https://api.openai.com/v1/chat/completions"), ("deepseek", ""), ("anthropic", ""),
])
def test_chat_endpoint_without_declared_search_keeps_local_tools(provider, endpoint):
    client = LLMClient(LLMClientConfig(api_type=provider, base_url=endpoint, model="test", builtin_tools=["web_search"]))
    local = [_fn_tool("web_search")]
    assert client._merge_builtin_tools(local) == (local, {})


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("finish,refusal", [("stop", "declined"), ("content_filter", ""), ("", "")])
async def test_chat_refusal_or_truncation_is_not_retried_as_empty(monkeypatch, stream, finish, refusal):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    message = SimpleNamespace(content="", refusal=refusal)
    response = SimpleNamespace(choices=[SimpleNamespace(message=message, delta=message, finish_reason=finish)])

    async def events():
        yield response

    request = AsyncMock(return_value=events() if stream else response)
    monkeypatch.setattr("litellm.acompletion", request)
    client = _client(["web_search"])
    options = {"messages": [{"role": "user", "content": "test"}], "tools": [_fn_tool("local")]}
    try:
        with pytest.raises(ProviderError) as exc:
            if stream:
                await aggregate_with_idle_timeout(client.chat_stream(**options), idle_timeout=5)
            else:
                await client.chat(**options)
        assert exc.value.code == "builtin_unsafe" and not exc.value.fallback
        request.assert_awaited_once()
    finally:
        await client.close()


@pytest.mark.parametrize("choice", ["required", "none", {"type": "function", "function": {"name": "web_search"}}])
def test_required_and_disabled_tools_never_drop_the_local_schema(choice) -> None:
    client = _client(["web_search"])
    tools = [_fn_tool("web_search")]
    chat = client._build_kwargs([], tools=tools, tool_choice=choice)
    assert chat["tools"] == tools and "enable_search" not in chat.get("extra_body", {})
    for mode in (choice, None):
        # 该提供者经 bridge 传输 Responses，不能发送原生托管工具。
        native = client._build_responses_kwargs([], None, tools, mode)
        assert [t["name"] for t in native["tools"]] == ["web_search"]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("protocol", ["responses", "chat_completions"])
@pytest.mark.parametrize("reject", [False, True])
async def test_builtin_recovery_through_litellm(monkeypatch, stream, protocol, reject) -> None:
    """使用真实协议序列化，覆盖流式与普通 SDK 的同端点恢复。"""
    calls = []
    native = protocol == "responses"
    tool = "file_search" if native else "web_search"
    messages = [{"role": "user", "content": "test"}]
    tools = [_fn_tool(tool), _fn_tool("other")]

    def respond(request):
        body = json.loads(request.content)
        calls.append(body)
        first = len(calls) == 1
        if first and reject:
            return httpx.Response(400, json={"error": {
                "message": "Invalid option", "type": "invalid_request_error",
                "code": "unsupported_parameter", "param": "tools[1].type" if native else "enable_search",
            }})
        reply = {"id": "resp_1", "model": body["model"], "created": 1}
        if native:
            hit = {"type": "file_search_call", "status": "completed", "id": "fs_1", "queries": ["private"]}
            answer = {"type": "message", "role": "assistant", "content": [
                {"type": "output_text", "text": "ok", "annotations": []},
            ]}
            reply.update(object="response", created_at=1, status="completed", output=[hit if first else answer])
            events = [{"type": "response.completed", "sequence_number": 1, "response": reply}]
        else:
            message = {"role": "assistant", "content": "" if first else "ok"}
            choice = {"index": 0, "finish_reason": "stop"}
            reply.update(object="chat.completion", choices=[{**choice, "message": message}])
            events = [{**reply, "object": "chat.completion.chunk", "choices": [{**choice, "delta": message}]}]
        if not body.get("stream"):
            return httpx.Response(200, json=reply)
        frames = "".join(f"data: {json.dumps(frame)}\n\n" for frame in events)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=frames + "data: [DONE]\n\n")

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(respond))
    client = LLMClient(LLMClientConfig(
        model="gpt-4o", api_key="fixture", base_url="https://builtin.example.test/v1",
        chat_protocol=protocol, builtin_tools=[tool],
    ))
    observer = RequestObservation()
    try:
        if stream:
            result = await aggregate_with_idle_timeout(
                client.chat_stream(messages, tools=tools, request_observer=observer), idle_timeout=5,
            )
        else:
            result = await client.chat(messages, tools=tools, request_observer=observer)
        assert result.content == "ok" and observer.attempt_count == len(calls) == 2
        first, second = calls
        assert all(bool(call.get("stream")) is stream for call in calls)
        if native:
            assert first["tools"][-1] == {"type": "file_search"}
            assert [t["name"] for t in second["tools"]] == ["file_search", "other"]
            if not reject:
                assert second["input"][-1]["id"] == "fs_1"
        else:
            assert first["enable_search"] and "enable_search" not in second
            assert [t["function"]["name"] for t in second["tools"]] == ["web_search", "other"]
        assert len(messages) == 1 and client.config.builtin_tools == [tool]
    finally:
        await client.close()


@pytest.mark.parametrize("item", [
    {"type": "code_interpreter_call", "id": "ci_1", "status": "completed"},
    {"type": "message", "content": [{"type": "refusal", "refusal": "declined"}]},
    {"type": "unknown_action"},
])
async def test_unsafe_response_is_not_replayed(monkeypatch, item) -> None:
    from unittest.mock import AsyncMock

    from agent.llm.responses.client import parse_responses_payload

    client = LLMClient(LLMClientConfig(model="test", chat_protocol="responses", builtin_tools=["web_search"]))
    request = AsyncMock(return_value=parse_responses_payload({"status": "completed", "output": [item]}))
    monkeypatch.setattr(client, "responses_create", request)
    with pytest.raises(ProviderError) as exc:
        await client.chat([{"role": "user", "content": "test"}], tools=[_fn_tool("local")])
    assert not exc.value.fallback
    request.assert_awaited_once()


# ── 配置序列化 ───────────────────────────────────────────────────────


def test_builtin_tools_serialization_round_trip() -> None:
    cfg = LLMClientConfig(name="m", builtin_tools=["web_search"])
    assert cfg.to_dict()["builtin_tools"] == ["web_search"]
    assert cfg.to_model_dict()["builtin_tools"] == ["web_search"]
    restored = LLMClientConfig.from_dict(cfg.to_dict())
    assert restored.builtin_tools == ["web_search"]
    # 空配置不写入模型层级序列化（避免配置文件冗余）
    assert "builtin_tools" not in LLMClientConfig(name="m").to_model_dict()
