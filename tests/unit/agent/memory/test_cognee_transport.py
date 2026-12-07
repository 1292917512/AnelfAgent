"""通过真实 Cognee/LiteLLM 转换验证抽取请求，HTTP 层隔离外部服务。"""
import asyncio
import importlib
import json
import os
from types import SimpleNamespace

import httpx
import litellm
import pytest
from litellm.caching.llm_caching_handler import LLMClientCache
from pydantic import BaseModel

from agent.llm.config import LLMClientConfig
from agent.memory.cognee.config import CogneeChatModelConfig, CogneeConfig
from agent.memory.cognee.llm_bridge import resolve_chat_llm_config


class Extracted(BaseModel):
    fact: str


@pytest.mark.asyncio(loop_scope="module")
@pytest.mark.parametrize("mode,protocol,outcome", [
    (mode, protocol, "success") for mode in ("", "json_mode", "json_schema_mode", "markdown_json_mode", "tools")
    for protocol in ("chat_completions", "responses")
] + [("", "responses", "denied"), ("", "responses", "cancelled")])
async def test_extraction_honors_selected_protocol_and_structured_output(monkeypatch, mode, protocol, outcome):
    from cognee.infrastructure.llm.config import LLMConfig
    from tenacity import stop_after_attempt

    from agent.llm import network
    from agent.memory.cognee import adapters
    from core.config import ConfigManager

    adapters.install()
    ConfigManager.set("proxy_enabled", True)
    ConfigManager.set("http_proxy", "http://proxy.invalid:7890")
    ConfigManager.set("proxy_default_mode", "proxy")

    cfg = LLMClientConfig(name="extractor", model="glm-5.3-flash", api_type="openai",
        base_url="https://model.invalid/api/v1", api_key="test-placeholder", chat_protocol=protocol,
        supports_reasoning=True, reasoning_effort="high", timeout=120)
    manager = SimpleNamespace(get_client=lambda _: SimpleNamespace(config=cfg))
    payload = resolve_chat_llm_config(CogneeChatModelConfig(
        source="model", model_id="extractor", instructor_mode=mode, max_completion_tokens=8192,
    ), manager)
    factory = importlib.import_module(
        "cognee.infrastructure.llm.structured_output_framework.litellm_instructor.llm.get_llm_client"
        if mode else "cognee.infrastructure.llm.structured_output_framework.litellm_native.get_native_client",
    )
    monkeypatch.setattr(factory, "get_llm_context_config", lambda: LLMConfig(**payload))
    gateway = importlib.import_module("cognee.infrastructure.llm.LLMGateway")
    monkeypatch.setattr(gateway, "get_llm_config", lambda: LLMConfig(**payload))
    monkeypatch.setattr("cognee.infrastructure.llm.get_llm_config", lambda: LLMConfig(**payload))
    requests = []
    routes = []
    clients = []
    handler_type = network.ModelHTTPHandler

    def handler(*args):
        client = handler_type(*args)
        clients.append(client)
        return client

    monkeypatch.setattr(network, "ModelHTTPHandler", handler)

    def respond(request):
        body = json.loads(request.content)
        requests.append((request, body))
        if outcome == "cancelled":
            raise asyncio.CancelledError()
        if outcome == "denied":
            return httpx.Response(403, json={"error": {"message": "No permission to access model", "type": "permission_denied"}})
        content = '{"fact":"verified"}'
        if protocol == "responses":
            output = [{"type": "function_call", "id": "fc_1", "call_id": "call_1",
                       "name": "Extracted", "arguments": content, "status": "completed"}] if mode == "tools" else [
                {"type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
                 "content": [{"type": "output_text", "text": content, "annotations": []}]}]
            data = {"id": "resp_1", "object": "response", "created_at": 1, "model": cfg.model,
                    "status": "completed", "output": output,
                    "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}}
        else:
            message = {"role": "assistant", "content": content}
            if mode == "tools":
                message = {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "call_1", "type": "function", "function": {"name": "Extracted", "arguments": content}}]}
            data = {"id": "chatcmpl_1", "object": "chat.completion", "created": 1, "model": cfg.model,
                    "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls" if mode == "tools" else "stop"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}
        return httpx.Response(200, json=data)

    def http_transport(**kwargs):
        routes.append(kwargs.get("proxy"))
        return httpx.MockTransport(respond)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as transport:
        monkeypatch.setattr(litellm, "in_memory_llm_clients_cache", LLMClientCache())
        monkeypatch.setattr(litellm, "aclient_session", transport)
        monkeypatch.setattr(httpx, "AsyncHTTPTransport", http_transport)
        adapter = factory.get_llm_client() if mode else factory.get_native_client()
        monkeypatch.setattr(adapter.acreate_structured_output.retry, "stop", stop_after_attempt(1))
        if outcome == "success":
            result = await gateway.LLMGateway.acreate_structured_output("source", "extract facts", Extracted)
            assert result.fact == "verified"
        else:
            with pytest.raises(asyncio.CancelledError if outcome == "cancelled" else litellm.PermissionDeniedError) as failure:
                await gateway.LLMGateway.acreate_structured_output("source", "extract facts", Extracted)
            assert not adapters.retryable(failure.value)
    assert all(client._client.is_closed for client in clients)
    if protocol == "responses":
        assert routes == ["http://proxy.invalid:7890"]
    assert len(requests) == 1
    request, body = requests[0]
    assert request.url.path == "/api/v1/" + ("responses" if protocol == "responses" else "chat/completions")
    assert body["model"] == cfg.model
    assert "thinking" not in body
    if mode == "markdown_json_mode":
        assert not {"response_format", "tools", "tool_choice"}.intersection(body)
        assert not body.get("text", {}).get("format")
        assert "JSON" in json.dumps(body.get("messages") or body.get("input"))
    if mode == "json_schema_mode":
        fmt = body["text"]["format"] if protocol == "responses" else body["response_format"]
        assert fmt["type"] == "json_schema"
    assert body["max_output_tokens" if protocol == "responses" else "max_tokens"] == 8192
    assert (body["reasoning"]["effort"] if protocol == "responses" else body["reasoning_effort"]) == "high"
    assert cfg.chat_protocol == protocol and cfg.model == "glm-5.3-flash"


async def test_chat_probe_requires_a_connected_sample_and_does_not_open_storage(monkeypatch, tmp_path):
    from unittest.mock import AsyncMock, Mock

    from cognee.infrastructure.llm.LLMGateway import LLMGateway
    from cognee.shared.data_models import KnowledgeGraph
    from pydantic import ValidationError

    from agent.memory.cognee import adapters
    from agent.memory.cognee.sdk_client import SDKClient

    client = SDKClient(CogneeConfig(data_root=str(tmp_path / "untouched")))
    module = Mock()
    monkeypatch.setattr(client, "_load_module", lambda: module)
    adapters.install_llm()
    monkeypatch.setattr(adapters, "install", Mock(side_effect=AssertionError("抽取测试不能初始化存储")))
    monkeypatch.setattr("agent.memory.cognee.sdk_client.validate_sdk",
                        Mock(side_effect=AssertionError("抽取测试无需加载数据库契约")))
    ExtractionGraph = adapters.extraction_graph_model()
    assert issubclass(ExtractionGraph, KnowledgeGraph)
    with pytest.raises(ValidationError):
        ExtractionGraph.model_validate({"entities": [], "relationships": []})
    assert ExtractionGraph.model_validate({"nodes": [], "edges": []}).nodes == []
    graph = ExtractionGraph.model_validate({
        "nodes": [{"id": i, "name": name, "type": "entity", "description": name}
                  for i, name in (("1", "Ada"), ("2", "Acme"))],
        "edges": [{"source_node_id": "1", "target_node_id": "2", "relationship_name": "works_at"}],
    })
    call = AsyncMock(return_value=graph)
    monkeypatch.setattr(LLMGateway, "acreate_structured_output", call)
    payload = {"llm_model": "openai/test", "llm_args": {"timeout": 10}}
    result = await client.probe_chat(payload)
    assert (result["node_count"], result["edge_count"]) == (2, 1)
    assert call.await_args.args[-1] is ExtractionGraph
    assert "Ada works at Acme." == call.await_args.args[0]
    module.config.set_llm_config.assert_called_once_with(payload)
    module.config.set_embedding_config.assert_not_called()
    graph.edges[0].target_node_id = "missing"
    with pytest.raises(ValueError, match="有效关系"):
        await client.probe_chat(payload)
    cognify = AsyncMock()
    monkeypatch.setattr(client, "_call", cognify)
    await client.cognify(datasets=["test"])
    assert cognify.await_args.kwargs["extractor"] == "llm"
    assert cognify.await_args.kwargs["graph_model"] is ExtractionGraph
    assert not (tmp_path / "untouched").exists()


def test_structured_output_errors_exclude_completions_and_validation_input() -> None:
    from instructor.core.exceptions import FailedAttempt, InstructorRetryException
    from pydantic import ValidationError

    from agent.memory.cognee.errors import safe_output_error

    with pytest.raises(ValidationError) as invalid:
        Extracted.model_validate({"text": "private-input"})
    retry = InstructorRetryException("private-error", n_attempts=1, total_usage=0,
        failed_attempts=[FailedAttempt(1, invalid.value, "private-completion")])
    safe = safe_output_error(retry)
    assert isinstance(safe, ValueError) and "fact" in str(safe) and "private-" not in str(safe)
    timeout = TimeoutError()
    retry.failed_attempts = [FailedAttempt(1, timeout, "private-completion")]
    assert safe_output_error(retry) is timeout


@pytest.mark.parametrize("api_type", ["openai", "azure", "anthropic"])
@pytest.mark.parametrize("protocol", ["auto", "responses", "chat_completions"])
def test_model_route_keeps_provider_and_does_not_mutate_config(api_type, protocol):
    cfg = LLMClientConfig(name="extractor", model="deployment", api_type=api_type,
                          chat_protocol=protocol, base_url="https://model.invalid/v1")
    payload = resolve_chat_llm_config(CogneeChatModelConfig(source="model", model_id="extractor"),
        SimpleNamespace(get_client=lambda _: SimpleNamespace(config=cfg)))
    route = "responses/" if api_type != "anthropic" and protocol == "responses" else ""
    assert payload["llm_model"] == f"{api_type}/{route}deployment"
    assert cfg.model == "deployment"


@pytest.mark.parametrize("suffix", ["responses", "chat/completions"])
def test_explicit_endpoint_overrides_protocol_without_double_suffix(suffix):
    cfg = LLMClientConfig(name="extractor", model="deployment", api_type="openai",
        chat_protocol="responses" if suffix == "chat/completions" else "chat_completions",
        base_url=f"https://model.invalid/v1/{suffix}/")
    payload = resolve_chat_llm_config(CogneeChatModelConfig(source="model", model_id="extractor"),
        SimpleNamespace(get_client=lambda _: SimpleNamespace(config=cfg)))
    assert payload["llm_endpoint"] == "https://model.invalid/v1"
    assert payload["llm_model"] == "openai/" + ("responses/" if suffix == "responses" else "") + "deployment"


def test_sdk_switch_clears_stage_overrides_credentials_and_adapter_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    import cognee
    from cognee.infrastructure.llm.config import LLMConfig

    from agent.memory.cognee.sdk_client import SDKClient

    sdk = SDKClient(CogneeConfig())
    active = LLMConfig(llm_extraction_model="old", llm_extraction_endpoint="https://old.invalid",
                       llm_extraction_api_key="previous")
    config_api = importlib.import_module("cognee.api.v1.config.config")
    monkeypatch.setattr(config_api, "get_llm_config", lambda: active)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://original.invalid")
    first = CogneeChatModelConfig(source="custom", provider="anthropic", model="anthropic/claude-test",
        endpoint="https://proxy.invalid/anthropic/v1/messages", instructor_mode="anthropic_tools",
        api_version="previous-version", api_key="previous", extra_args={"extra_headers": {"X-First": "secret"}})
    with monkeypatch.context() as deps:
        deps.setattr("agent.memory.cognee.chat_routing.importlib.util.find_spec", lambda _: object())
        sdk._configure_chat(cognee, resolve_chat_llm_config(first, None))
    assert active.llm_model == "claude-test" and os.environ["ANTHROPIC_BASE_URL"] == "https://proxy.invalid/anthropic"
    assert active.llm_instructor_mode == "anthropic_tools"
    second = CogneeChatModelConfig(source="custom", provider="openai", model="next",
        endpoint="https://new.invalid/v1/responses", api_key="new")
    sdk._configure_chat(cognee, resolve_chat_llm_config(second, None))
    current = active.stage_config("extraction")
    assert (current.llm_provider, current.llm_model, current.llm_endpoint) == (
        "openai", "openai/responses/next", "https://new.invalid/v1")
    assert current.llm_api_key == "new" and current.llm_api_version is None
    assert current.llm_instructor_mode == "" and current.structured_output_framework == "litellm_native"
    assert "extra_headers" not in current.llm_args
    assert os.environ["ANTHROPIC_BASE_URL"] == "https://original.invalid"


@pytest.mark.asyncio(loop_scope="module")
@pytest.mark.parametrize("protocol,model,base,mode,expected_path", [
    ("anthropic", "claude-sonnet-4-5", "/v1/messages", "", "/v1/messages"),
    ("anthropic", "claude-sonnet-4-5", "/proxy/v1", "markdown_json_mode", "/proxy/v1/messages"),
    ("ollama", "qwen3:8b", "/v1", "", "/api/chat"),
    ("ollama", "qwen3:8b", "/api/chat", "json_mode", "/v1/chat/completions"),
    ("mistral", "mistral-small-latest", "/v1", "json_mode", "/v1/chat/completions"),
    ("deepseek", "deepseek-chat", "/v1", "markdown_json_mode", "/v1/chat/completions"),
    ("cohere", "command-r", "/v2", "", "/v2/chat"),
    ("gemini", "gemini-2.5-flash", "/v1beta", "json_mode", "/v1beta/models/gemini-2.5-flash:generateContent"),
    ("azure", "deployment", "/openai/v1/responses", "json_mode", "/openai/v1/responses"),
    ("openrouter", "vendor/model", "/api/v1", "json_mode", "/api/v1/chat/completions"),
])
async def test_provider_wire_route(monkeypatch: pytest.MonkeyPatch, protocol: str, model: str, base: str,
                                   mode: str, expected_path: str) -> None:
    """真实 SDK 完成协议转换后在 HTTP 边界取消，检查目标主机、路径与线上模型名。"""
    from cognee.infrastructure.llm.config import LLMConfig
    from cognee.infrastructure.llm.LLMGateway import LLMGateway

    from agent.memory.cognee import adapters

    adapters.install()
    cfg = LLMClientConfig(name="local", model=model, api_type=protocol, base_url=f"https://model.invalid{base}",
                          api_key="" if protocol == "ollama" else "placeholder")
    payload = resolve_chat_llm_config(CogneeChatModelConfig(source="model", model_id=cfg.name, instructor_mode=mode),
                                      SimpleNamespace(get_client=lambda _: SimpleNamespace(config=cfg)))
    active = LLMConfig(**payload)
    factory = ("litellm_instructor.llm.get_llm_client" if mode else "litellm_native.get_native_client")
    monkeypatch.setattr(f"cognee.infrastructure.llm.structured_output_framework.{factory}.get_llm_context_config",
                        lambda: active)
    monkeypatch.setattr(importlib.import_module("cognee.infrastructure.llm.LLMGateway"), "get_llm_config", lambda: active)
    monkeypatch.setattr("cognee.infrastructure.llm.get_llm_config", lambda: active)
    seen: list[httpx.Request] = []

    async def capture(_self: httpx.AsyncClient, request: httpx.Request, **_kwargs: object) -> httpx.Response:
        seen.append(request)
        raise asyncio.CancelledError

    monkeypatch.setattr(httpx.AsyncClient, "send", capture)
    monkeypatch.setattr(litellm, "in_memory_llm_clients_cache", LLMClientCache())
    with pytest.raises(asyncio.CancelledError):
        await LLMGateway.acreate_structured_output("hello", "extract", Extracted)
    request, = seen
    assert (request.url.host, request.url.path) == ("model.invalid", expected_path)
    if protocol != "gemini":
        assert json.loads(request.content)["model"] == model
