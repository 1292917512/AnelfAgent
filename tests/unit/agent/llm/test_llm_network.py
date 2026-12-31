"""经真实 LiteLLM 序列化与 HTTP 传输验证模型代理，不访问外部供应商。"""
import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from agent.llm.llm_client import LLMClient, LLMClientConfig
from core.config import ConfigManager


@pytest.fixture
def settings(monkeypatch):
    values = {"proxy_enabled": True, "http_proxy": "http://proxy.test:7890"}
    monkeypatch.setattr(ConfigManager, "get", staticmethod(lambda key, default=None: values.get(key, default)))
    return values


@pytest.mark.parametrize("mode", ["chat_completions", "responses", "encrypted"])
@pytest.mark.parametrize("stream", [True, False])
async def test_tool_reasoning_roundtrip_on_wire(
    settings: dict, monkeypatch: pytest.MonkeyPatch, mode: str, stream: bool,
) -> None:
    """工具轮回传穿过真实 LiteLLM 转换，在 HTTP 层验证内容、配对与来源隔离。"""
    from agent.context.message_schema import normalize_for_send, preserve_reasoning_fields
    from agent.llm.stream_aggregate import aggregate_with_idle_timeout

    requests: list[dict[str, Any]] = []
    encrypted = mode == "encrypted"
    protocol = "chat_completions" if encrypted else mode
    ciphertext = "opaque+ab/XY=="
    text = " A\nB "
    function = {"name": "lookup", "arguments": "{}"}
    tool_call = {"id": "call_1", "type": "function", "function": function}
    native = [
        {"type": "reasoning", "id": "rs_a0123456-1234-4abc-8123-0123456789ab",
         "summary": [{"type": "summary_text", "text": text}]},
        {"type": "function_call", "id": "native_1", "call_id": "call_1", **function},
    ]

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append(body)
        data: dict[str, Any] = {"id": "resp_1", "model": body["model"], "created": 1}
        if protocol == "responses":
            data.update(object="response", created_at=1, status="completed", output=native)
            frames = [{"type": "response.completed", "sequence_number": 1, "response": data}]
        else:
            message: dict[str, Any] = {"role": "assistant", "content": None, "reasoning_content": text, "tool_calls": [tool_call]}
            if encrypted:
                message["encrypted_content"] = ciphertext
            data.update(object="chat.completion", choices=[{"index": 0, "message": message, "finish_reason": "tool_calls"}])
            frames = [
                {**data, "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
                for delta, finish in [
                    ({"role": "assistant", "reasoning_content": text[:2]}, None),
                    ({"reasoning_content": text[2:]}, None),
                    ({"encrypted_content": ciphertext} if encrypted else {}, None),
                    ({"tool_calls": [{"index": 0, **tool_call}]}, None),
                    ({}, "tool_calls"),
                ]
            ]
        if not body.get("stream"):
            return httpx.Response(200, json=data)
        content = "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=content + "data: [DONE]\n\n")

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(respond))
    extra = {"custom": "keep"}
    if encrypted:
        extra["thinking_display"] = "summarized"
    client = LLMClient(LLMClientConfig(
        model="gpt-5-mini", chat_protocol=protocol, supports_reasoning=True, api_key="test-fixture",
        base_url="https://reasoning.example.test/v1", extra_body=extra,
    ))
    history: list[dict] = [{"role": "user", "content": "查询"}]
    tools = [{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}]
    try:
        if stream:
            result = await aggregate_with_idle_timeout(client.chat_stream(history, tools=tools), idle_timeout=10)
        else:
            result = await client.chat(history, tools=tools)
        assistant = {"role": "assistant", "content": result.content, "tool_calls": [result.tool_calls[0].raw]}
        preserve_reasoning_fields(assistant, result, tools_present=True)
        assert assistant["_reasoning_origin"]
        history.extend([assistant, {"role": "tool", "tool_call_id": "call_1", "content": "23"}])
        await client.chat(normalize_for_send(history), tools=tools)
        client.update_config(base_url="https://backup.example.test/v1")
        await client.chat(normalize_for_send(history), tools=tools)
    finally:
        await client.close()

    first, second, backup = requests
    assert bool(first.get("stream")) is stream
    assert "_reasoning_origin" not in json.dumps(requests)
    assert second["custom"] == "keep"
    if protocol == "responses":
        assert second["input"][1:3] == native
        assert [x["type"] for x in backup["input"][1:]] == ["function_call", "function_call_output"]
        assert second["input"][-1]["call_id"] == backup["input"][-1]["call_id"] == "call_1"
    else:
        if encrypted:
            assert second["preserve_thinking"] is True
            assert second["messages"][1]["encrypted_content"] == ciphertext
            assert "reasoning_content" not in second["messages"][1]
        else:
            assert second["messages"][1]["reasoning_content"] == text
        assert not {"reasoning_content", "encrypted_content"}.intersection(backup["messages"][1])
        assert second["messages"][-1] == backup["messages"][-1] == history[-1]


async def test_anthropic_signed_thinking_roundtrip(settings: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent.context.message_schema import preserve_reasoning_fields

    blocks = [
        {"type": "thinking", "thinking": "checking", "signature": "signed-block"},
        {"type": "tool_use", "name": "lookup", "id": "toolu_1", "input": {}},
    ]
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={
            "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-sonnet-4-5",
            "content": blocks, "stop_reason": "tool_use", "usage": {"input_tokens": 10, "output_tokens": 4},
        })

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(respond))
    client = LLMClient(LLMClientConfig(
        api_type="anthropic", model="claude-sonnet-4-5", chat_protocol="chat_completions",
        api_key="test-fixture", base_url="https://signed.example.test/v1", max_tokens=4096,
        supports_reasoning=True, request_params={"thinking": {"type": "enabled", "budget_tokens": 1024}},
    ))
    history: list[dict] = [{"role": "user", "content": "查"}]
    tools = [{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}]
    try:
        result = await client.chat(history, tools=tools)
        assistant = {"role": "assistant", "content": None, "tool_calls": [result.tool_calls[0].raw]}
        preserve_reasoning_fields(assistant, result, tools_present=True)
        history.extend([assistant, {"role": "tool", "tool_call_id": "toolu_1", "content": "23"}])
        await client.chat(history, tools=tools)
    finally:
        await client.close()
    assert all("interleaved-thinking-2025-05-14" in req.headers.get("anthropic-beta", "") for req in requests)
    messages = json.loads(requests[1].content)["messages"]
    assert messages[1]["content"] == blocks
    assert messages[2]["content"][0]["tool_use_id"] == "toolu_1"


@pytest.mark.parametrize("api_type", ["unknown", "chatgpt_plan"])
async def test_probe_rejects_unknown_or_account_only_protocols(api_type: str) -> None:
    from agent.llm.probe import probe_capabilities

    with pytest.raises(ValueError, match="不支持通用模型探测"):
        await probe_capabilities("http://127.0.0.1:1", "", "test", api_type=api_type)


@pytest.mark.parametrize(("api_type", "model", "base", "endpoint"), [
    ("openai", "gpt-4.1", "/v1/chat/completions", "/v1/chat/completions"),
    ("anthropic", "claude-sonnet-4", "/v1/messages", "/v1/messages"),
    ("ollama", "anelf-local-probe:8b", "/v1", "/api/chat"),
    ("cohere", "command-r", "/v2", "/v2/chat"),
    ("perplexity", "sonar", "", "/chat/completions"),
    ("deepseek", "deepseek-chat", "/v1", "/v1/chat/completions"),
    ("cerebras", "llama3.1-8b", "/v1", "/v1/chat/completions"),
    ("sambanova", "custom", "/v1", "/v1/chat/completions"),
    ("volcengine", "ep-custom", "/api/v3", "/api/v3/chat/completions"),
    ("dashscope", "qwen3", "/compatible-mode/v1", "/compatible-mode/v1/chat/completions"),
])
async def test_probe_and_chat_use_same_provider_route(
    settings: dict, monkeypatch: pytest.MonkeyPatch, api_type: str, model: str, base: str, endpoint: str,
) -> None:
    import litellm

    from agent.llm.probe import probe_capabilities

    requests: list[tuple[str | None, str, dict[str, Any]]] = []
    sync_requests: list[str] = []

    def sync_post(*, url: str, **kwargs: Any) -> httpx.Response:
        sync_requests.append(url)
        raise AssertionError("模型请求中不应同步查询远程元数据")

    def factory(*, proxy: str | None = None, **kwargs: Any) -> httpx.MockTransport:
        def respond(request: httpx.Request) -> httpx.Response:
            requests.append((proxy, request.url.path, json.loads(request.content)))
            if api_type == "anthropic":
                return httpx.Response(200, json={"id": "msg_1", "type": "message", "role": "assistant",
                    "model": model, "content": [{"type": "text", "text": "ok"}],
                    "stop_reason": "end_turn", "usage": {"input_tokens": 10, "output_tokens": 1}})
            if api_type == "ollama":
                return httpx.Response(200, json={"model": model, "message": {"role": "assistant", "content": "ok"},
                    "created_at": "2025-01-01T00:00:00Z", "done": True, "prompt_eval_count": 10, "eval_count": 1})
            if api_type == "cohere":
                return httpx.Response(200, json={"id": "msg_1", "finish_reason": "COMPLETE",
                    "message": {"role": "assistant", "content": [{"type": "text", "text": "ok"}]},
                    "usage": {"tokens": {"input_tokens": 10, "output_tokens": 1}}})
            return httpx.Response(200, json={"id": "chatcmpl_1", "object": "chat.completion", "created": 1,
                "model": model, "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 1, "total_tokens": 11}})
        return httpx.MockTransport(respond)

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", factory)
    monkeypatch.setattr(litellm.module_level_client, "post", sync_post)
    url = "http://127.0.0.1:1/tenant" + base
    cfg = LLMClientConfig(api_type=api_type, base_url=url, api_key="test-fixture",
                          model=model, proxy_mode="proxy", max_tokens=32, chat_protocol="chat_completions")
    client = LLMClient(cfg)
    try:
        result = await probe_capabilities(url, cfg.api_key, cfg.litellm_model, api_type=api_type, proxy_mode="proxy")
        # SDK 可能静默移除字段。探测结果必须与真正到达端点的请求一致。
        assert result["supports_tools"] == bool(requests[0][2].get("tools"))
        assert result["supports_vision"] == ("iVBORw0KGgo" in json.dumps(requests[1][2]))
        history = [{"role": "user", "content": "hi"}]
        assert (await client.chat(history)).content == "ok"
        if api_type in {"ollama", "cohere"}:
            cfg.chat_protocol = "responses"
            tools = [{"type": "function", "function": {"name": "test_time", "parameters": {"type": "object"}}}]
            assert (await client.chat(history, tools=tools)).content == "ok"
            assert requests[-1][2].get("tools")
    finally:
        await client.close()
    assert not sync_requests
    assert len(requests) == (4 if api_type in {"ollama", "cohere"} else 3)
    for route, path, body in requests:
        assert (route, path, body.get("model")) == (settings["http_proxy"], "/tenant" + endpoint, model)
        assert not {"client", "http_client", "proxy_mode"}.intersection(body)


@pytest.mark.parametrize(("api_type", "model", "base", "path"), [
    ("ollama", "nomic-embed-text", "/v1", "/api/embed"),
    ("cohere", "embed-v4.0", "/v2/chat", "/v2/embed"),
    ("gemini", "gemini-embedding-001", "/v1beta", "/v1beta/models/gemini-embedding-001:batchEmbedContents"),
    ("openrouter", "vendor/embed", "/api/v1", "/api/v1/embeddings"),
    ("mistral", "mistral-embed", "/v1", "/v1/embeddings"),
    ("dashscope", "text-embedding-v3", "/compatible-mode/v1", "/compatible-mode/v1/embeddings"),
])
async def test_concurrent_embedding_routes(
    settings: dict, monkeypatch: pytest.MonkeyPatch, api_type: str, model: str, base: str, path: str,
) -> None:
    requests: list[tuple[str, str | None]] = []

    def factory(*, proxy: str | None = None, **kwargs: Any) -> httpx.MockTransport:
        async def respond(request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(0)
            requests.append((request.url.path, proxy))
            if api_type == "ollama":
                return httpx.Response(200, json={"model": model, "embeddings": [[0.25]], "prompt_eval_count": 1})
            if api_type == "cohere":
                return httpx.Response(200, json={"id": "e", "texts": ["x"], "embeddings": [[0.25]],
                                                 "meta": {"billed_units": {"input_tokens": 1}}})
            if api_type == "gemini":
                return httpx.Response(200, json={"embeddings": [{"values": [0.25]}]})
            return httpx.Response(200, json={"object": "list", "model": model, "usage": {"prompt_tokens": 1, "total_tokens": 1},
                "data": [{"object": "embedding", "index": 0, "embedding": [0.25]}]})
        return httpx.MockTransport(respond)

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", factory)
    clients = [LLMClient(LLMClientConfig(api_type=api_type, model=model, api_key="test-fixture", proxy_mode=mode,
               base_url=f"http://127.0.0.1:1/{mode}{base}", timeout=6)) for mode in ("direct", "proxy")]
    try:
        for _ in range(2):
            assert await asyncio.gather(*(client.embed(["x"]) for client in clients)) == [[[0.25]], [[0.25]]]
    finally:
        await asyncio.gather(*(client.close() for client in clients))
    assert requests.count(("/direct" + path, None)) == requests.count(("/proxy" + path, settings["http_proxy"])) == 2


@pytest.mark.parametrize("protocol", ["chat_completions", "responses"])
@pytest.mark.parametrize("stream", [True, False])
async def test_usage_is_bound_to_the_original_report(
    settings: dict, monkeypatch: pytest.MonkeyPatch, protocol: str, stream: bool,
) -> None:
    """真实 SDK 会镜像顶层缓存字段，也会在无用量时补入估算，旁路必须按请求隔离。"""
    from agent.llm.stream_aggregate import aggregate_with_idle_timeout
    from agent.llm.types import UsageInfo

    counts = {"prompt_tokens": 800, "completion_tokens": 6, "total_tokens": 806}
    scenarios = [
        {**counts, "cache_read_input_tokens": 500, "cache_creation_input_tokens": 50},
        {**counts, "prompt_tokens_details": {"cached_tokens": 0}},
        {"completion_tokens": 6, "cache_read_input_tokens": 500},
        None,
    ]

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert "logger_fn" not in body
        if protocol == "responses":
            source = scenarios[int(body["input"])]
            aliases = {"prompt_tokens": "input_tokens", "completion_tokens": "output_tokens",
                       "prompt_tokens_details": "input_tokens_details"}
            data = {"object": "response", "id": "resp_1", "model": body["model"], "created_at": 1,
                    "status": "completed", "output": [{"id": "msg_1", "type": "message", "role": "assistant",
                    "content": [{"type": "output_text", "text": "ok", "annotations": []}]}],
                    "usage": {aliases.get(k, k): v for k, v in source.items()} if source else None}
            if not stream:
                return httpx.Response(200, json=data)
            event = {"type": "response.completed", "sequence_number": 1, "response": data}
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  content=f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n")
        usage = scenarios[int(body["messages"][0]["content"])]
        data = {"id": "chatcmpl_1", "created": 1, "model": body["model"]}
        message = {"role": "assistant", "content": "ok"}
        if not stream:
            return httpx.Response(200, json={
                **data, "object": "chat.completion", "usage": usage,
                "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
            })
        chunk = {**data, "object": "chat.completion.chunk"}
        frames = [{**chunk, "choices": [{"index": 0, "delta": delta, "finish_reason": reason}]}
                  for delta, reason in [(message, None), ({}, "stop")]]
        if usage:
            fields = dict(usage)
            completion = fields.pop("completion_tokens")
            frames.extend({**chunk, "choices": [], "usage": part} for part in (fields, {"completion_tokens": completion}))
        content = "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=content + "data: [DONE]\n\n")

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(respond))
    client = LLMClient(LLMClientConfig(
        model="gpt-5-mini", chat_protocol=protocol, api_key="test-fixture",
        base_url="https://usage.example.test/v1",
    ))

    async def fetch(index: int) -> UsageInfo | None:
        history = [{"role": "user", "content": str(index)}]
        if stream:
            result = await aggregate_with_idle_timeout(client.chat_stream(history), idle_timeout=10)
        else:
            result = await client.chat(history)
        assert result.content == "ok"
        return result.usage

    try:
        results = await asyncio.gather(*(fetch(i) for i in range(len(scenarios))))
    finally:
        await client.close()
    assert results == [
        UsageInfo(800, 6, 806, 500, 50, prompt_includes_cache=False), UsageInfo(800, 6, 806),
        UsageInfo(completion_tokens=6, total_tokens=6, cache_observable=False), None,
    ]


@pytest.mark.parametrize("protocol", ["chat_completions", "responses"])
async def test_stopping_after_first_delta_releases_http_stream(
    settings: dict, monkeypatch: pytest.MonkeyPatch, protocol: str,
) -> None:
    """经 LiteLLM 读取首帧后立即停止，不依赖客户端关停、下一次读取或垃圾回收。"""
    closed: list[str] = []

    class PartialBody(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            if protocol == "responses":
                frame = {"type": "response.output_text.delta", "sequence_number": 0, "item_id": "msg_1",
                         "output_index": 0, "content_index": 0, "delta": "ok"}
            else:
                frame = {"id": "chatcmpl_1", "object": "chat.completion.chunk", "created": 1, "model": "gpt-5-mini",
                         "choices": [{"index": 0, "delta": {"role": "assistant", "content": "ok"},
                                      "finish_reason": None}]}
            yield f"data: {json.dumps(frame)}\n\n".encode()
            raise AssertionError("停止后不应再读取数据")

        async def aclose(self) -> None:
            closed.append(protocol)

    def respond(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["stream"]
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=PartialBody())

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(respond))
    client = LLMClient(LLMClientConfig(model="gpt-5-mini", api_key="test-fixture", chat_protocol=protocol,
                                      base_url="https://stop.example.test/v1"))
    try:
        stream = client.chat_stream([{"role": "user", "content": "hello"}])
        assert (await anext(stream)).content == "ok"
        await stream.aclose()
        assert closed == [protocol]
    finally:
        await client.close()


@pytest.mark.parametrize("operation", ["embedding", "text", "responses", "stream"])
async def test_openai_protocols_share_transport(settings, monkeypatch, operation):
    requests = []
    def factory(*, proxy=None, **kwargs):
        def respond(request):
            requests.append((proxy, request.url.path, json.loads(request.content)))
            if operation == "embedding":
                payload = {"object": "list", "data": [{"object": "embedding", "index": 0, "embedding": [0.1, 0.2]}], "model": "text-embedding-3-small", "usage": {"prompt_tokens": 1, "total_tokens": 1}}
            elif operation == "text":
                payload = {"id": "cmpl-1", "object": "text_completion", "created": 1, "model": "gpt-3.5-turbo-instruct", "choices": [{"index": 0, "text": "ok", "finish_reason": "stop", "logprobs": None}]}
            elif operation == "responses":
                payload = {"id": "resp_1", "object": "response", "created_at": 1, "model": "gpt-4.1", "status": "completed", "output": [{"type": "message", "id": "msg_1", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": "ok", "annotations": []}]}]}
            else:
                chunk = {"id": "chatcmpl_1", "object": "chat.completion.chunk", "created": 1, "model": "gpt-4.1", "choices": [{"index": 0, "delta": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]}
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, content="data: " + json.dumps(chunk) + "\n\ndata: [DONE]\n\n")
            return httpx.Response(200, json=payload)
        return httpx.MockTransport(respond)
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", factory)
    model = {"embedding": "text-embedding-3-small", "text": "gpt-3.5-turbo-instruct"}.get(operation, "gpt-4.1")
    client = LLMClient(LLMClientConfig(api_type="openai", base_url="https://protocols.example.test/v1", api_key="test-fixture", model=model, proxy_mode="proxy", chat_protocol="chat_completions"))
    try:
        if operation == "embedding":
            assert await client.embed(["hello"]) == [[0.1, 0.2]]
        elif operation == "text":
            assert (await client.text_completion("hello")).text == "ok"
        elif operation == "responses":
            assert (await client.responses_create(input="hello")).output_text == "ok"
        else:
            deltas = [delta async for delta in client.chat_stream([{"role": "user", "content": "hello"}])]
            assert any(delta.content == "ok" for delta in deltas)
    finally:
        await client.close()
    assert len(requests) == 1 and requests[0][0] == settings["http_proxy"]
    assert not {"client", "http_client", "proxy_mode"}.intersection(requests[0][2])


@pytest.fixture
def responses_requests(settings, monkeypatch):
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append((request.url.path, body.get("reasoning")))
        response = {
            "id": "resp_1", "object": "response", "created_at": 1, "model": body["model"], "status": "completed",
            "output": [{"type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
                        "content": [{"type": "output_text", "text": "ok", "annotations": []}]}],
        }
        if body.get("stream"):
            events = [
                {"type": "response.output_text.delta", "sequence_number": 1, "delta": "ok",
                 "item_id": "msg_1", "output_index": 0, "content_index": 0},
                {"type": "response.completed", "sequence_number": 2, "response": response},
            ]
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  content="".join(f"data: {json.dumps(event)}\n\n" for event in events))
        return httpx.Response(200, json=response)

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(respond))
    return requests


async def test_probe_responses_uses_actual_payload_and_keeps_old_config_on_failure(tmp_path, monkeypatch, responses_requests) -> None:
    from agent.llm.llm_manager import LLMManager
    from agent.llm.protocol import ChatProtocol
    from agent.llm.reasoning import CANONICAL_EFFORTS
    from agent.llm.reply_reasoning import effort_choices

    manager = LLMManager(str(tmp_path / "models.json"))
    manager.add_provider("p", base_url="https://reasoning.example.test/v1", api_key="test-fixture")
    manager.add_model("p", "a", "anelf-probe-reasoner", supports_reasoning=True, chat_protocol="responses")
    client = manager.get_client("a")
    real_stream = LLMClient.chat_stream
    fail = False

    async def stream(self, messages, *, options, request_observer):
        assert self is not client and not self.config.builtin_tools
        if fail:
            raise TimeoutError()
        async for delta in real_stream(self, messages, options=options, request_observer=request_observer):
            yield delta

    monkeypatch.setattr(LLMClient, "chat_stream", stream)
    await manager.generate_thinking("a")
    assert client.reply_efforts.levels == CANONICAL_EFFORTS
    assert len(responses_requests) == len(CANONICAL_EFFORTS)
    fail = True
    with pytest.raises(ValueError, match="超时"):
        await manager.generate_thinking("a", regenerate=True)
    assert client.reply_efforts.levels == CANONICAL_EFFORTS
    assert not effort_choices(client.config, ChatProtocol.CHAT_COMPLETIONS).levels
    await manager.close()


async def test_response_probe_rejects_success_without_an_effort_on_the_wire(responses_requests) -> None:
    from agent.llm.protocol import ChatProtocol
    from agent.llm.reasoning_probe import UnverifiedEffort, verify_effort

    cfg = LLMClientConfig(model="gpt-4.1", supports_reasoning=True, chat_protocol="responses",
                          base_url="https://reasoning.example.test/v1", api_key="test-fixture")
    with pytest.raises(UnverifiedEffort):
        await verify_effort(cfg, ChatProtocol.RESPONSES, "high")
    assert responses_requests == [("/v1/responses", None)]


@pytest.mark.parametrize("stream", [False, True])
async def test_registered_responses_effort_reaches_http_body(tmp_path, responses_requests, stream: bool) -> None:
    """在 LiteLLM 转换后验收档位，不能只检查转换前的请求参数。"""
    from agent.llm.llm_manager import LLMManager
    from agent.llm.reasoning import CANONICAL_EFFORTS, standard_thinking

    manager = LLMManager(str(tmp_path / "models.json"))
    manager._apply_config({"providers": [{
        "id": "p", "api_type": "openai", "base_url": "https://reasoning.example.test/v1",
        "api_key": "test-fixture", "proxy_mode": "proxy",
        "models": [{"id": name, "model": f"anelf-test-{name}-{stream}", "chat_protocol": "responses",
                    "supports_reasoning": enabled, "thinking": standard_thinking(CANONICAL_EFFORTS)}
                   for name, enabled in (("reasoner", True), ("plain", False))],
    }]})
    try:
        messages = [{"role": "user", "content": "hi"}]
        for name, levels in (("reasoner", CANONICAL_EFFORTS), ("plain", ("high",))):
            client = manager.get_enabled_client(name)
            assert client is not None
            for effort in levels:
                options = {"reasoning_effort": effort}
                if stream:
                    assert [delta async for delta in client.chat_stream(messages, options=options)]
                else:
                    assert (await client.chat(messages, options=options)).content == "ok"
    finally:
        await manager.close()
    assert responses_requests == [
        *(("/v1/responses", {"effort": value}) for value in ("none", "minimal", "low", "medium", "high", "xhigh", "max")),
        ("/v1/responses", None),
    ]


async def test_unbound_litellm_callers_route_via_system_policy(settings, monkeypatch):
    """无模型上下文的 litellm 直调方（cognee 记忆投影等）仍可用且按全局代理策略路由。"""
    import litellm

    from agent.llm.network import _SessionClient

    settings["proxy_default_mode"] = "proxy"
    captured = []
    def factory(*, proxy=None, **kwargs):
        def respond(request):
            captured.append((proxy, request.url.host))
            return httpx.Response(200, json={"id": "chatcmpl_1", "object": "chat.completion", "created": 1,
                "model": "gpt-4.1", "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})
        return httpx.MockTransport(respond)
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", factory)

    previous = litellm.aclient_session
    litellm.aclient_session = _SessionClient()
    try:
        response = await litellm.acompletion(
            model="openai/gpt-4.1",
            api_base="https://cognee.example.test/v1",
            api_key="test-fixture-mock-key-001",
            messages=[{"role": "user", "content": "hi"}],
        )
    finally:
        litellm.aclient_session = previous
    assert response.choices[0].message.content == "ok"
    assert captured == [(settings["http_proxy"], "cognee.example.test")]


async def test_cached_sdk_clients_keep_concurrent_model_policies_isolated(settings, monkeypatch):
    routes = []
    def factory(*, proxy=None, **kwargs):
        async def respond(request):
            await asyncio.sleep(0)
            routes.append((json.loads(request.content)["messages"][0]["content"], proxy))
            return httpx.Response(200, json={"id": "c", "object": "chat.completion", "created": 1, "model": "gpt-4.1", "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}]})
        return httpx.MockTransport(respond)
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", factory)
    clients = [LLMClient(LLMClientConfig(api_type="openai", base_url="https://shared.example.test/v1", api_key="test-fixture", model="gpt-4.1", proxy_mode=mode, chat_protocol="chat_completions")) for mode in ("direct", "proxy")]
    try:
        for _ in range(2):
            await asyncio.gather(*(client.chat([{"role": "user", "content": client.config.proxy_mode}]) for client in clients))
    finally:
        await asyncio.gather(*(client.close() for client in clients))
    assert routes.count(("direct", None)) == 2
    assert routes.count(("proxy", settings["http_proxy"])) == 2


@pytest.mark.parametrize(("protocol", "stream", "path"), [
    ("embedding", False, "/v1/embeddings"),
    ("chat_completions", False, "/v1/chat/completions"),
    ("chat_completions", True, "/v1/chat/completions"),
    ("responses", False, "/v1/responses"),
    ("responses", True, "/v1/responses"),
])
async def test_one_wire_attempt_per_429_even_with_sdk_retries(
    settings: dict, monkeypatch: pytest.MonkeyPatch, protocol: str, stream: bool, path: str,
) -> None:
    import litellm

    from agent.llm.admission import RequestDeferred
    from agent.llm.retry import parse_retry_after

    calls: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        assert "x-should-retry" not in request.headers
        assert "max_retries" not in json.loads(request.content)
        return httpx.Response(429, headers={"Retry-After": "120"},
                              json={"error": {"message": "throttled", "code": "rate_limit_exceeded"}})

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **_: httpx.MockTransport(respond))
    monkeypatch.setattr(litellm, "DEFAULT_MAX_RETRIES", 2)
    embedding = protocol == "embedding"
    client = LLMClient(LLMClientConfig(
        base_url="https://retry.example.test/v1", api_key="local-fixture",
        model="text-embedding-3-small" if embedding else "gpt-4.1",
        chat_protocol="chat_completions" if embedding else protocol,
    ))

    async def send() -> None:
        messages = [{"role": "user", "content": "hello"}]
        if embedding:
            await client.embed(["hello"])
        elif stream:
            async for _ in client.chat_stream(messages):
                pytest.fail("限流响应不能产出正文")
        else:
            await client.chat(messages)

    try:
        async with asyncio.timeout(5):
            with pytest.raises(litellm.RateLimitError) as error:
                await send()
            assert parse_retry_after(error.value) == 120
            with pytest.raises(RequestDeferred):
                await send()
        assert calls == [path]
    finally:
        await client.close()
