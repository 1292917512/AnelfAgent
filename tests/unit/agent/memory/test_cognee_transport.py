"""通过真实 Cognee/LiteLLM 转换验证抽取请求，HTTP 层隔离外部服务。"""
import asyncio
import importlib
import json
import os
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import litellm
import pytest
from litellm.caching.llm_caching_handler import LLMClientCache
from pydantic import BaseModel

from agent.llm.config import LLMClientConfig
from agent.llm.llm_client import LLMClient
from agent.llm.model_router import ModelRouter
from agent.llm.routing_policy import RoutingPolicy
from agent.memory.cognee.config import CogneeChatModelConfig, CogneeConfig
from agent.memory.cognee.llm_bridge import resolve_chat_llm_config


def _manager(cfg: LLMClientConfig) -> SimpleNamespace:
    client = LLMClient(cfg)
    return SimpleNamespace(get_client=lambda _: client, router=ModelRouter({}, {}, "", RoutingPolicy()))


class Extracted(BaseModel):
    fact: str


def _use_payload(monkeypatch: pytest.MonkeyPatch, payload: dict[str, Any]) -> ModuleType:
    """在单个用例内为网关和适配器提供同一配置，避免改写 SDK 全局配置。"""
    from cognee.infrastructure.llm.config import LLMConfig

    active = LLMConfig(**payload)
    target = ("litellm_instructor.llm.get_llm_client" if active.llm_instructor_mode
              else "litellm_native.get_native_client")
    factory = importlib.import_module(f"cognee.infrastructure.llm.structured_output_framework.{target}")
    monkeypatch.setattr(factory, "get_llm_context_config", lambda: active)
    monkeypatch.setattr(importlib.import_module("cognee.infrastructure.llm.LLMGateway"), "get_llm_config", lambda: active)
    monkeypatch.setattr("cognee.infrastructure.llm.get_llm_config", lambda: active)
    monkeypatch.setattr(litellm, "in_memory_llm_clients_cache", LLMClientCache())
    return factory


@pytest.mark.asyncio(loop_scope="module")
@pytest.mark.parametrize("mode,protocol,outcome", [
    (mode, protocol, "success") for mode in ("", "json_mode", "json_schema_mode", "markdown_json_mode", "tools")
    for protocol in ("chat_completions", "responses")
] + [("", "responses", "denied"), ("", "responses", "cancelled")])
async def test_extraction_honors_selected_protocol_and_structured_output(monkeypatch, mode, protocol, outcome):
    from cognee.infrastructure.llm.LLMGateway import LLMGateway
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
        supports_reasoning=True, reasoning_effort="high", timeout=120,
        thinking={"param": "reasoning_effort", "map": {"high": "high"}})
    if protocol == "responses":
        cfg.extra_body = {"verbosity": "low"} if mode == "json_mode" else {
            "text": {"format": {"type": "text"}, "verbosity": "low"},
        }
    manager = _manager(cfg)
    payload = resolve_chat_llm_config(CogneeChatModelConfig(
        source="model", model_id="extractor", instructor_mode=mode, max_completion_tokens=8192,
    ), manager)
    factory = _use_payload(monkeypatch, payload)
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
        monkeypatch.setattr(litellm, "aclient_session", transport)
        monkeypatch.setattr(httpx, "AsyncHTTPTransport", http_transport)
        adapter = factory.get_llm_client() if mode else factory.get_native_client()
        monkeypatch.setattr(adapter.acreate_structured_output.retry, "stop", stop_after_attempt(1))
        if outcome == "success":
            result = await LLMGateway.acreate_structured_output("source", "extract facts", Extracted)
            assert result.fact == "verified"
        else:
            with pytest.raises(asyncio.CancelledError if outcome == "cancelled" else litellm.PermissionDeniedError) as failure:
                await LLMGateway.acreate_structured_output("source", "extract facts", Extracted)
            assert not adapters.retryable(failure.value)
    assert all(client._client.is_closed for client in clients)
    if protocol == "responses":
        assert routes == ["http://proxy.invalid:7890"]
    assert len(requests) == 1
    request, body = requests[0]
    assert request.url.path == "/api/v1/" + ("responses" if protocol == "responses" else "chat/completions")
    assert body["model"] == cfg.model
    assert "temperature" not in body
    assert "thinking" not in body
    if protocol == "responses":
        assert body["text"]["verbosity"] == "low"
        if "text" in cfg.extra_body:
            assert cfg.extra_body["text"]["format"] == {"type": "text"}
    if mode == "markdown_json_mode":
        assert not {"response_format", "tools", "tool_choice"}.intersection(body)
        assert not body.get("text", {}).get("format")
        assert "JSON" in json.dumps(body.get("messages") or body.get("input"))
    if mode in {"json_mode", "json_schema_mode"}:
        fmt = body["text"]["format"] if protocol == "responses" else body["response_format"]
        assert fmt["type"] == ("json_object" if mode == "json_mode" else "json_schema")
    assert body["max_output_tokens" if protocol == "responses" else "max_tokens"] == 8192
    assert (body["reasoning"]["effort"] if protocol == "responses" else body["reasoning_effort"]) == "high"
    assert cfg.chat_protocol == protocol and cfg.model == "glm-5.3-flash"


@pytest.mark.asyncio(loop_scope="module")
@pytest.mark.parametrize("status", [400, 422])
async def test_responses_auto_preserves_schema_when_json_object_is_rejected(
    monkeypatch: pytest.MonkeyPatch, status: int,
) -> None:
    from cognee.infrastructure.llm.LLMGateway import LLMGateway

    from agent.memory.cognee import adapters
    from agent.memory.cognee.native_output import NativeOutputAdapter

    adapters.install_llm()
    monkeypatch.setattr(NativeOutputAdapter, "_prompt_only", set())
    cfg = LLMClientConfig(name="kimi", model="k3.1-pro-highspeed", api_type="openai", chat_protocol="responses",
                          base_url="https://model.invalid/coding/v1", api_key="placeholder",
                          supports_reasoning=True, reasoning_effort="max",
                          thinking={"param": "reasoning_effort", "map": {"low": "low", "max": "max"}})
    draft = CogneeChatModelConfig(source="model", model_id=cfg.name, reasoning_effort="low", extra_args={"timeout": 320})
    manager = _manager(cfg)
    _use_payload(monkeypatch, resolve_chat_llm_config(draft, manager))
    sent: list[dict[str, Any]] = []

    async def respond(_self: httpx.AsyncClient, request: httpx.Request, **_kwargs: object) -> httpx.Response:
        assert request.url.path == "/coding/v1/responses"
        body = json.loads(request.content)
        sent.append(body)
        if body.get("text", {}).get("format"):
            if status == 422:
                return httpx.Response(422, request=request, json={"error": {
                    "message": "Invalid selection", "param": "text.format.type", "code": "unsupported_value",
                }})
            return httpx.Response(400, request=request, json={"error": {
                "message": 'invalid_request_error: text.format: unsupported type "json_object"',
                "type": "invalid_request_error",
            }})
        # 第一次纯文本响应缺少必填字段，必须由 SDK 纠错后才能通过。
        content = "{}" if len(sent) == 2 else '{"fact":"verified"}'
        return httpx.Response(200, request=request, json={
            "id": "resp_1", "object": "response", "created_at": 1, "model": cfg.model, "status": "completed",
            "output": [{"type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
                        "content": [{"type": "output_text", "text": content, "annotations": []}]}],
        })

    monkeypatch.setattr(httpx.AsyncClient, "send", respond)
    for _ in range(2):
        result = await LLMGateway.acreate_structured_output("source", "extract", Extracted)
        assert result.fact == "verified"
    assert [body.get("text", {}).get("format", {}).get("type") for body in sent] == ["json_object", None, None, None]
    assert sent[0]["input"] == sent[1]["input"] == sent[3]["input"]
    assert "failed validation" in str(sent[2]["input"])
    for body in sent:
        assert body["model"] == cfg.model and body["reasoning"]["effort"] == "low"
        assert body["max_output_tokens"] == 16384 and "fact" in str(body["input"])


@pytest.mark.asyncio(loop_scope="module")
async def test_native_schema_rejection_is_scoped_and_never_downgrades_explicit_modes(monkeypatch: pytest.MonkeyPatch) -> None:
    from cognee.infrastructure.llm.LLMGateway import LLMGateway

    from agent.memory.cognee import adapters

    adapters.install_llm()
    sent: list[dict[str, Any]] = []

    async def respond(_self: httpx.AsyncClient, request: httpx.Request, **_kwargs: object) -> httpx.Response:
        body = json.loads(request.content)
        sent.append(body)
        if request.url.host == "other.invalid":
            return httpx.Response(400, request=request, json={"error": {
                "message": "unsupported parameter: reasoning.effort (response_format=json_object)",
                "param": "reasoning.effort", "code": "unsupported_parameter",
            }})
        if "response_format" in body:
            return httpx.Response(400, request=request, json={"error": {
                "message": "unsupported parameter: response_format",
                "param": "response_format", "code": "unsupported_parameter",
            }})
        return httpx.Response(200, request=request, json={
            "id": "chatcmpl_1", "object": "chat.completion", "created": 1, "model": body["model"],
            "choices": [{"index": 0, "message": {"role": "assistant", "content": '{"fact":"ok"}'},
                         "finish_reason": "stop"}],
        })

    monkeypatch.setattr(httpx.AsyncClient, "send", respond)
    draft = CogneeChatModelConfig(source="custom", model="gpt-4o-mini", api_key="placeholder",
                                  endpoint="https://one.invalid/v1")

    async def extract() -> Extracted:
        _use_payload(monkeypatch, resolve_chat_llm_config(draft, SimpleNamespace()))
        return await LLMGateway.acreate_structured_output("source", "extract", Extracted)

    assert (await extract()).fact == "ok"
    assert sent[0]["response_format"]["type"] == "json_schema"
    assert "response_format" not in sent[1] and "fact" in str(sent[1]["messages"])
    draft.instructor_mode = "json_mode"
    with pytest.raises(litellm.BadRequestError, match="response_format"):
        await extract()
    assert sent[-1]["response_format"]["type"] == "json_object"
    draft.instructor_mode = ""
    draft.endpoint = "https://other.invalid/v1"
    count = len(sent)
    with pytest.raises(litellm.BadRequestError, match="reasoning"):
        await extract()
    assert len(sent) == count + 1 and "response_format" in sent[-1]


async def test_chat_probe_requires_a_connected_sample_and_does_not_open_storage(monkeypatch, tmp_path):
    from unittest.mock import Mock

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
                  for i, name in (("1", "Ada"), ("2", "Acme"), ("3", "Paris"))],
        "edges": [{"source_node_id": "1", "target_node_id": "2", "relationship_name": "works_at"},
                  {"source_node_id": "3", "target_node_id": "2", "relationship_name": "hosts"}],
    })
    call = AsyncMock(return_value=graph)
    monkeypatch.setattr(LLMGateway, "acreate_structured_output", call)
    payload = {"llm_model": "openai/test", "llm_args": {"timeout": 10}}
    result = await client.probe_chat(payload)
    assert (result["node_count"], result["edge_count"]) == (3, 2)
    assert call.await_args.args[-1] is ExtractionGraph
    assert "Ada works at Acme. Acme is based in Paris." == call.await_args.args[0]
    module.config.set_llm_config.assert_called_once_with(payload)
    module.config.set_embedding_config.assert_not_called()
    graph.edges[0].target_node_id = "3"
    with pytest.raises(ValueError, match="有效关系"):
        await client.probe_chat(payload)
    cognify = AsyncMock()
    monkeypatch.setattr(client, "_call", cognify)
    await client.cognify(datasets=["test"])
    assert cognify.await_args.kwargs["extractor"] == "llm"
    assert cognify.await_args.kwargs["graph_model"] is ExtractionGraph
    assert cognify.await_args.kwargs["early_chunk_indexing"] is False
    assert not (tmp_path / "untouched").exists()


@pytest.mark.asyncio(loop_scope="module")
@pytest.mark.parametrize("mode,protocol", [
    ("json_schema_mode", "responses"), ("json_schema_mode", "chat_completions"), ("", "chat_completions"),
    ("json_mode", "responses"), ("markdown_json_mode", "chat_completions"), ("", "responses"),
    ("tools", "chat_completions"), ("tools", "responses"),
])
async def test_graph_contract_retries_only_invalid_output_on_the_selected_model(monkeypatch, mode, protocol):
    from cognee.infrastructure.llm.extraction import extract_content_graph

    from agent.memory.cognee import adapters
    from agent.memory.cognee.errors import StructuredOutputError, error_details, issue_reason
    from agent.memory.cognee.types import CogneePipelineError

    adapters.install_llm()
    cfg = LLMClientConfig(name="chosen", model="private-extractor", api_type="openai",
                          base_url="https://graph.invalid/v1", api_key="placeholder", chat_protocol=protocol)
    draft = CogneeChatModelConfig(source="model", model_id="chosen", instructor_mode=mode)
    _use_payload(monkeypatch, resolve_chat_llm_config(draft, _manager(cfg)))
    graph = adapters.extraction_graph_model()
    source = "Ada works at Acme."
    nodes = [{"id": key, "name": key, "type": kind, "description": key}
             for key, kind in (("Ada", "Person"), ("Acme", "Company"))]
    edge = {"source_node_id": "Ada", "target_node_id": "Acme", "relationship_name": "works_at"}
    valid = {"nodes": nodes, "edges": [edge]}
    replies = [valid]
    sent: list[dict[str, Any]] = []

    async def respond(_self: httpx.AsyncClient, request: httpx.Request, **_kwargs: object) -> httpx.Response:
        assert request.url.host == "graph.invalid"
        body = json.loads(request.content)
        sent.append(body)
        assert body["model"] == cfg.model
        reply = replies.pop(0)
        content = json.dumps(reply)
        tool = mode == "tools" and reply is not None
        if protocol == "responses":
            output = [{"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": graph.__name__,
                       "arguments": content, "status": "completed"}] if tool else [
                {"type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
                 "content": [{"type": "output_text", "text": content, "annotations": []}]}]
            data = {"id": "resp_1", "object": "response", "created_at": 1, "model": cfg.model,
                    "status": "completed", "output": output}
        else:
            message = {"role": "assistant", "content": None, "tool_calls": [
                {"id": "call_1", "type": "function", "function": {"name": graph.__name__, "arguments": content}}]
            } if tool else {"role": "assistant", "content": content}
            data = {"id": "chatcmpl_1", "object": "chat.completion", "created": 1, "model": cfg.model,
                    "choices": [{"index": 0, "message": message, "finish_reason": "tool_calls" if tool else "stop"}]}
        return httpx.Response(200, request=request, json=data)

    monkeypatch.setattr(httpx.AsyncClient, "send", respond)
    assert len((await extract_content_graph(source, graph)).edges) == 1
    first, = sent
    prompt = str(first.get("messages", first.get("input")))
    assert all(key in prompt for key in edge)
    if mode == "json_schema_mode":
        schema = first["text"]["format"] if protocol == "responses" else first["response_format"]["json_schema"]
        assert schema["strict"] is True
        for obj in [schema["schema"], *schema["schema"]["$defs"].values()]:
            assert obj["additionalProperties"] is False and set(obj["properties"]) == set(obj["required"])
    for bad in ({"nodes": [nodes[0]] * 2, "edges": []},
                {"nodes": nodes, "edges": [{**edge, "target_node_id": "unknown"}]}):
        sent.clear()
        replies.extend([bad, valid])
        assert (await extract_content_graph(source, graph)).edges[0].relationship_name == "works_at"
        assert len(sent) == 2
        if bad["edges"]:
            correction = str(sent[1].get("messages", sent[1].get("input")))
            assert "edges.0.target_node_id" in correction and "unknown_node_id" in correction
    for bad, field in [
        ({"nodes": [{"name": "private-completion"}], "edges": []}, "nodes.0.id"),
        ({"nodes": nodes, "edges": [{"source": "private-completion"}]}, "edges.0.source_node_id"),
    ]:
        sent.clear()
        replies.extend([bad, bad])
        with adapters.extraction_batch():
            with pytest.raises(StructuredOutputError) as failed:
                await extract_content_graph(source, graph)
            with pytest.raises(StructuredOutputError):
                await extract_content_graph("queued", graph)
        assert len(sent) == 2
        assert field in str(sent[1]) and source in str(sent[1]) and "private-completion" not in str(sent[1])
        wrapped = CogneePipelineError("worker", *error_details(failed.value))
        assert field in str(wrapped) and "missing" in str(wrapped) and "private-completion" not in str(wrapped)
        assert issue_reason(str(wrapped)) == "structure"
    if mode == "tools":
        sent.clear()
        replies.extend([None, None])
        with pytest.raises(StructuredOutputError):
            await extract_content_graph(source, graph)
        assert len(sent) == 2 and "exactly one" in str(sent[1])
    replies.append({"nodes": [], "edges": []})
    with adapters.extraction_batch():
        assert not (await extract_content_graph("...", graph)).edges


@pytest.mark.asyncio(loop_scope="module")
@pytest.mark.parametrize("mode", ["", "json_schema_mode"])
async def test_graph_accepts_only_explicit_strict_rejection_for_one_route(monkeypatch, mode):
    from cognee.infrastructure.llm.extraction import extract_content_graph

    from agent.memory.cognee import adapters

    adapters.install_llm()
    seen = []

    async def respond(_self: httpx.AsyncClient, request: httpx.Request, **_kwargs: object) -> httpx.Response:
        body = json.loads(request.content)
        strict = bool(body["response_format"]["json_schema"].get("strict"))
        seen.append((request.url.host, body["model"], strict))
        if request.url.host == "strict.invalid" and strict:
            return httpx.Response(400, request=request, json={"error": {
                "message": "Unsupported parameter: response_format.json_schema.strict",
                "param": "response_format.json_schema.strict", "code": "unsupported_parameter",
            }})
        return httpx.Response(200, request=request, json={
            "id": "chatcmpl_1", "object": "chat.completion", "created": 1, "model": body["model"],
            "choices": [{"index": 0, "message": {"role": "assistant", "content": '{"nodes":[],"edges":[]}'},
                         "finish_reason": "stop"}],
        })

    monkeypatch.setattr(httpx.AsyncClient, "send", respond)
    model = "gpt-4o-mini" if not mode else "other-deployment"
    for host in ("strict.invalid", "strict.invalid", "compatible.invalid"):
        draft = CogneeChatModelConfig(source="custom", model=model, api_key="placeholder",
                                      endpoint=f"https://{host}/v1", instructor_mode=mode)
        _use_payload(monkeypatch, resolve_chat_llm_config(draft, SimpleNamespace()))
        assert not (await extract_content_graph("...", adapters.extraction_graph_model())).nodes
    assert seen == [("strict.invalid", model, True), ("strict.invalid", model, False),
                    ("strict.invalid", model, False), ("compatible.invalid", model, True)]


@pytest.mark.asyncio(loop_scope="module")
@pytest.mark.parametrize("mode", ["", "json_schema_mode", "json_mode", "markdown_json_mode", "tools"])
@pytest.mark.parametrize("protocol", ["chat_completions", "responses"])
async def test_graph_never_reasks_truncated_filtered_or_unrelated_http_failures(monkeypatch, mode, protocol):
    from cognee.infrastructure.llm.extraction import extract_content_graph

    from agent.memory.cognee import adapters
    from agent.memory.cognee.errors import FilteredOutputError, OutputLimitError

    adapters.install_llm()
    model = LLMClientConfig(name="extract", model="gpt-4o-mini", api_type="openai", api_key="placeholder",
                            base_url="https://stop.invalid/v1", chat_protocol=protocol)
    draft = CogneeChatModelConfig(source="model", model_id=model.name, instructor_mode=mode)
    _use_payload(monkeypatch, resolve_chat_llm_config(draft, _manager(model)))
    sent: list[str | int] = []

    async def respond(_self: httpx.AsyncClient, request: httpx.Request, **_kwargs: object) -> httpx.Response:
        sent.append(reason)
        if isinstance(reason, int):
            return httpx.Response(reason, request=request, json={"error": {
                "message": "unsupported parameter: reasoning.effort (strict mode)",
                "param": "reasoning.effort", "code": "unsupported_parameter",
            }})
        # 即使部分响应恰好能解析成空图，也不能发布成成功。
        content = '{"nodes":[],"edges":[]}'
        if protocol == "responses":
            refused = reason == "refusal"
            status = "completed" if refused else "incomplete"
            piece = ({"type": "refusal", "refusal": "private-refusal"} if refused else
                     {"type": "output_text", "text": content, "annotations": []})
            return httpx.Response(200, request=request, json={
                "id": "resp_1", "object": "response", "created_at": 1, "model": model.model, "status": status,
                "incomplete_details": None if refused else {"reason": "max_output_tokens" if reason == "length" else reason},
                "output": [{"type": "message", "id": "msg_1", "role": "assistant", "status": status, "content": [piece]}],
            })
        message = {"role": "assistant", "content": content}
        if reason == "refusal":
            message["refusal"] = "private-refusal"
        return httpx.Response(200, request=request, json={
            "id": "chatcmpl_1", "object": "chat.completion", "created": 1, "model": model.model,
            "choices": [{"index": 0, "message": message, "finish_reason": "stop" if reason == "refusal" else reason}],
        })

    monkeypatch.setattr(httpx.AsyncClient, "send", respond)
    for reason, error in [("length", OutputLimitError), ("content_filter", FilteredOutputError),
                          ("refusal", FilteredOutputError), (400, litellm.BadRequestError),
                          (403, litellm.PermissionDeniedError)]:
        sent.clear()
        with pytest.raises(error) as failure:
            await extract_content_graph("test", adapters.extraction_graph_model())
        assert sent == [reason] and "private-refusal" not in str(failure.value)


def test_graph_endpoints_require_an_id_or_exact_unambiguous_name() -> None:
    from pydantic import ValidationError

    from agent.memory.cognee.errors import correction_feedback
    from agent.memory.cognee.graph_validation import extraction_graph_model

    graph = extraction_graph_model()
    nodes = [{"id": key, "name": name, "type": "place", "description": name}
             for key, name in (("1", "西湖"), ("2", "杭州"), ("杭州", "杭州市"), ("3", "西湖"))]
    edge = {"source_node_id": "杭州", "target_node_id": "杭州市", "relationship_name": "related"}
    result = graph.model_validate({"nodes": nodes, "edges": [edge]})
    assert result.edges[0].source_node_id == result.edges[0].target_node_id == "杭州"
    for value in ("西湖", " 杭州", "private-missing"):
        with pytest.raises(ValidationError) as invalid:
            graph.model_validate({"nodes": nodes, "edges": [{**edge, "source_node_id": value}]})
        feedback = correction_feedback(invalid.value)
        assert "edges.0.source_node_id (unknown_node_id)" in feedback and value not in feedback


async def test_truncated_graph_splits_once_and_keeps_all_evidence_or_fails() -> None:
    from agent.memory.cognee.errors import OutputLimitError, StructuredOutputError
    from agent.memory.cognee.extraction import chunk_budget, extract_graph
    from agent.memory.cognee.graph_validation import extraction_graph_model

    assert chunk_budget({"llm_max_completion_tokens": 16384}, 32768) == 4096
    args = {"extra_body": {"thinking": {"budget_tokens": 1024}}}
    assert chunk_budget({"llm_max_completion_tokens": 8192, "llm_args": args}, 4096) == 768
    assert chunk_budget({"llm_max_completion_tokens": 320}, 65536) <= 160
    graph = extraction_graph_model()

    def part(person: str, place_id: str):
        nodes = [{"id": key, "name": name, "type": kind, "description": name}
                 for key, name, kind in (("1", person, "person"), (place_id, "Paris", "city"))]
        return graph.model_validate({"nodes": nodes, "edges": [
            {"source_node_id": "1", "target_node_id": "Paris", "relationship_name": "visited"},
        ]})

    left, right = "Ada visited Paris. " * 50 + "\n", "Lin visited Paris. " * 50
    first = part("Ada", "2")
    run = AsyncMock(side_effect=[OutputLimitError(), first, part("Lin", "3")])
    result = await extract_graph(left + right, run)
    assert [call.args[0] for call in run.await_args_list] == [left + right, left, right]
    names = {node.id: node.name for node in result.nodes}
    assert len(names) == 3 and first.nodes[0].id == "1"
    assert [(names[e.source_node_id], names[e.target_node_id]) for e in result.edges] == [
        ("Ada", "Paris"), ("Lin", "Paris")]
    for error in (StructuredOutputError("invalid"), OutputLimitError()):
        run = AsyncMock(side_effect=[OutputLimitError(), first, error])
        with pytest.raises(type(error)):
            await extract_graph(left + right, run)
        assert run.await_count == 3
    for source in ("short", "x" * 1024):
        run = AsyncMock(side_effect=OutputLimitError())
        with pytest.raises(OutputLimitError):
            await extract_graph(source, run)
        assert run.await_count == 1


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
        _manager(cfg))
    route = "responses/" if api_type != "anthropic" and protocol == "responses" else ""
    assert payload["llm_model"] == f"{api_type}/{route}deployment"
    assert cfg.model == "deployment"


@pytest.mark.parametrize("suffix", ["responses", "chat/completions"])
def test_explicit_endpoint_overrides_protocol_without_double_suffix(suffix):
    cfg = LLMClientConfig(name="extractor", model="deployment", api_type="openai",
        chat_protocol="responses" if suffix == "chat/completions" else "chat_completions",
        base_url=f"https://model.invalid/v1/{suffix}/")
    payload = resolve_chat_llm_config(CogneeChatModelConfig(source="model", model_id="extractor"),
        _manager(cfg))
    assert payload["llm_endpoint"] == "https://model.invalid/v1"
    assert payload["llm_model"] == "openai/" + ("responses/" if suffix == "responses" else "") + "deployment"


def test_sdk_switch_clears_stage_overrides_credentials_and_adapter_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    import cognee
    from cognee.infrastructure.llm.config import LLMConfig

    from agent.memory.cognee.sdk_client import SDKClient

    sdk = SDKClient(CogneeConfig())
    active = LLMConfig(llm_extraction_model="old", llm_extraction_endpoint="https://old.invalid",
                       llm_extraction_api_key="previous", llm_query_model="old-query",
                       llm_summarization_model="old-summary", llm_query_endpoint="https://ignored.invalid",
                       fallback_model="fallback", fallback_api_key="unwanted", fallback_endpoint="https://old.invalid")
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
    assert not (active.fallback_model or active.fallback_api_key or active.fallback_endpoint)
    for stage in ("summarization", "query"):
        staged = active.stage_config(stage)
        assert (staged.llm_model, staged.llm_endpoint, staged.llm_api_key) == (
            current.llm_model, current.llm_endpoint, "new")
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
    ("volcengine", "ep-custom", "/api/v3", "json_schema_mode", "/api/v3/chat/completions"),
    ("sambanova", "custom", "/v1", "tools", "/v1/chat/completions"),
    ("cohere", "command-r", "/v2", "json_schema_mode", "/v2/chat"),
    ("cohere", "command-r", "/v2", "tools", "/v2/chat"),
])
async def test_provider_wire_route(monkeypatch: pytest.MonkeyPatch, protocol: str, model: str, base: str,
                                   mode: str, expected_path: str) -> None:
    """真实 SDK 完成协议转换后在 HTTP 边界取消，检查目标主机、路径与线上模型名。"""
    from cognee.infrastructure.llm.LLMGateway import LLMGateway

    from agent.memory.cognee import adapters

    adapters.install()
    cfg = LLMClientConfig(name="local", model=model, api_type=protocol, base_url=f"https://model.invalid{base}",
                          api_key="" if protocol == "ollama" else "placeholder")
    payload = resolve_chat_llm_config(CogneeChatModelConfig(source="model", model_id=cfg.name, instructor_mode=mode),
                                      _manager(cfg))
    _use_payload(monkeypatch, payload)
    seen: list[httpx.Request] = []

    async def capture(_self: httpx.AsyncClient, request: httpx.Request, **_kwargs: object) -> httpx.Response:
        seen.append(request)
        raise asyncio.CancelledError

    monkeypatch.setattr(httpx.AsyncClient, "send", capture)
    with pytest.raises(asyncio.CancelledError):
        await LLMGateway.acreate_structured_output("hello", "extract", Extracted)
    request, = seen
    assert (request.url.host, request.url.path) == ("model.invalid", expected_path)
    body = json.loads(request.content)
    assert "fact" in str(body) and "allowed_openai_params" not in body
    if mode == "json_schema_mode":
        assert "fact" in str(body["response_format"]["json_schema"])
    if mode == "tools":
        assert "fact" in str(body["tools"]) and body["tool_choice"]
    if protocol != "gemini":
        assert body["model"] == model
