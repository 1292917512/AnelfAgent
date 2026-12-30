"""回复速度贯穿模型配置、会话选择、原生协议与 LiteLLM 的 HTTP 边界。"""

import json
from types import SimpleNamespace

import httpx
import pytest

from agent.llm.config import LLMClientConfig
from agent.llm.llm_client import LLMClient
from agent.llm.llm_manager import LLMManager
from agent.llm.providers import ProviderError
from agent.llm.providers.speed import SpeedChoice, capabilities
from agent.llm.reply_reasoning import ReplyPreference, ReplyPreferencePatch
from agent.llm.request_observation import RequestObservation
from agent.llm.stream_aggregate import aggregate_with_idle_timeout
from agent.mind.pending_inputs import PendingInput, PendingSignal
from agent.mind.reply_reasoning import ReplyReasoning
from core.stream_events import public_model_route

OFFICIAL = "https://api.openai.com/v1"
MESSAGES = [{"role": "user", "content": "test"}]


def test_exposed_modes_follow_endpoint_and_explicit_gateway_contract(tmp_path):
    mgr = LLMManager(str(tmp_path / "models.json"))
    mgr.add_provider("api", base_url=OFFICIAL)
    mgr.add_model("api", "main", "gpt-6.3-astra")
    cfg = mgr.get_client("main").config
    assert capabilities(cfg).levels == ("fast",)
    assert "reply_speed" not in cfg.to_model_dict()
    with pytest.raises(ValueError):
        mgr.update_model("main", reply_speed="ultrafast")
    with pytest.raises(ValueError):
        mgr.update_model("main", speed_modes=["ultrafast"])
    assert mgr.update_model("main", reply_speed="fast", speed_fallback=True)
    loaded = LLMManager(mgr.config_path)
    assert loaded.get_client("main").config.reply_speed == "fast"
    assert loaded.get_client("main").config.speed_fallback is True
    assert loaded.copy_model("api", "main", "other")
    assert loaded.get_client("other").config.reply_speed == "standard"
    assert loaded.update_provider("api", base_url="https://gateway.example.test/v1")
    custom = LLMManager(mgr.config_path)
    cfg = custom.get_client("main").config
    assert cfg.reply_speed == "standard" and not cfg.speed_fallback and not capabilities(cfg).levels
    assert custom.update_model("main", speed_modes=["fast"], reply_speed="fast")
    assert capabilities(cfg).levels == ("fast",)
    assert custom.update_model("main", speed_fallback=True)
    assert custom.update_model("main", chat_protocol="responses")
    assert not cfg.speed_modes and cfg.reply_speed == "standard" and not cfg.speed_fallback
    assert custom.update_model("main", speed_modes=["fast"], reply_speed="fast", speed_fallback=True)
    assert custom.update_model("main", speed_modes=[])
    assert not cfg.speed_modes and cfg.reply_speed == "standard" and not cfg.speed_fallback
    assert custom.update_model("main", speed_modes=["fast"], reply_speed="fast", speed_fallback=True)
    assert custom.update_model("main", extra_body={"service_tier": "flex"})
    assert capabilities(cfg).manual and not capabilities(cfg).levels
    assert cfg.reply_speed == "standard" and not cfg.speed_fallback
    for suffix in ("/responses", "/chat/completions"):
        assert capabilities(LLMClientConfig(base_url=OFFICIAL + suffix, model="gpt-6.3-astra")).levels == ("fast",)
    assert not capabilities(LLMClientConfig(api_type="ollama", model="gpt-6.3-astra")).levels
    assert not capabilities(LLMClientConfig(base_url=OFFICIAL, model="gpt-unknown")).levels
    assert not capabilities(LLMClientConfig(base_url=OFFICIAL, model="gpt-6.3-astra", model_types=["embedding"])).levels


def test_active_speed_cannot_follow_a_changed_connection_or_profile():
    client = LLMClient(LLMClientConfig(name="m", model="gpt-6.2-sol", base_url=OFFICIAL))
    scope = client.reply_capabilities()["speed_scope"]
    pref = ReplyPreference(model_id="m", effort="inherit", speed="ultrafast", speed_scope=scope)
    pending = PendingSignal()
    pending.record(PendingInput(1, "queued", "webui", row_id=1, addressed=True, reply_reasoning=pref))
    preferences = ReplyReasoning(SimpleNamespace(get_pending_signal=lambda scope: pending))
    with preferences.turn("one", client, pref):
        client.update_config(timeout=300, speed_fallback=True)
        assert client.speed_scope == scope
        assert preferences.options("one", client, 1, None)["_reply_speed"].level == "ultrafast"
        preferences.update("one", "m", "model")
        assert pending.reply_reasoning.speed_scope == scope
        client.update_config(api_key="rotated")
        assert client.speed_scope != scope
        assert preferences.options("one", client, 2, None) is None
        preferences.patch("one", "m", ReplyPreferencePatch(speed="fast", speed_scope=scope))
        assert preferences.options("one", client, 3, None) is None
        preferences.patch("one", "m", ReplyPreferencePatch(speed="fast", speed_scope=client.speed_scope))
        assert preferences.options("one", client, 4, None)["_reply_speed"].level == "fast"
        assert "speed_scope" not in client.config.to_model_dict()


def test_speed_and_effort_patch_independently_even_during_a_turn():
    client = LLMClient(LLMClientConfig(
        name="m", model="gpt-6.2-sol", base_url=OFFICIAL, reply_speed="fast", supports_reasoning=True,
        thinking={"param": "reasoning_effort", "map": {"high": "high"}},
    ))
    pref = ReplyPreference(model_id="m", use_model=True, effort="high", speed="standard")
    pending = PendingSignal()
    pending.record(PendingInput(1, "queued", "webui", row_id=1, addressed=True, reply_reasoning=pref))
    preferences = ReplyReasoning(SimpleNamespace(get_pending_signal=lambda scope: pending))
    with preferences.turn("one", client, pref):
        assert not preferences.options("one", client, 1, None).get("_reply_speed")
        preferences.patch("one", "m", ReplyPreferencePatch(speed="ultrafast"))
        options = preferences.options("one", client, 2, None)
        assert options["_reply_speed"].level == "ultrafast" and options["_reply_effort"].effort == "high"
        assert pending.reply_reasoning.use_model
        preferences.update("one", "m", None)
        assert pending.reply_reasoning.speed == "ultrafast"
        assert preferences.options("one", client, 3, None)["_reply_speed"].level == "ultrafast"
        assert preferences.options("two", client, 3, None) is None
        preferences.patch("one", "m", ReplyPreferencePatch(speed=None))
        assert preferences.options("one", client, 4, None)["_reply_speed"].level == "fast"
        assert pending.reply_reasoning == ReplyPreference(model_id="m", use_model=True, effort="inherit")
    assert preferences.options("one", client, 1, None) is None


async def test_responses_speed_requires_terminal_evidence(monkeypatch):
    def respond(request):
        response = {"id": "resp_1", "object": "response", "model": "gpt-4o", "created_at": 1, "output": []}
        events = [
            {"type": "response.created", "response": {**response, "status": "in_progress", "service_tier": "fast"}},
            {"type": "response.output_text.delta", "delta": "ok"},
            {"type": "response.completed", "response": {**response, "status": "completed"}},
        ]
        stream = "".join(f"data: {json.dumps(dict(event, sequence_number=i))}\n\n" for i, event in enumerate(events))
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=stream + "data: [DONE]\n\n")

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(respond))
    client = LLMClient(LLMClientConfig(
        model="gpt-4o", base_url="https://speed-receipt.example.test/v1", api_key="fixture", chat_protocol="responses",
        speed_modes=["fast"], reply_speed="fast",
    ))
    observer = RequestObservation()
    opts = {"_reply_speed": SpeedChoice.for_reply(client.config, None)}
    try:
        result = await aggregate_with_idle_timeout(
            client.chat_stream(MESSAGES, options=opts, request_observer=observer), idle_timeout=5,
        )
        assert result.content == "ok"
        assert observer.speed_report["requested_speed"] == "fast" and not observer.speed_report["actual_speed"]
    finally:
        await client.close()


@pytest.mark.parametrize("protocol", ["chat_completions", "responses"])
@pytest.mark.parametrize("stream", [True, False])
async def test_wire_speed_is_opt_in_and_bound_to_one_target(monkeypatch, protocol, stream):
    calls = []

    def respond(request):
        body = json.loads(request.content)
        calls.append(body)
        data = {"id": "resp_1", "model": body["model"], "created": 1, "service_tier": "priority"}
        text = {"type": "output_text", "text": "ok", "annotations": []}
        if protocol == "responses":
            data.update(object="response", created_at=1, status="completed",
                        output=[{"type": "message", "role": "assistant", "content": [text]}])
            frames = [
                {"type": "response.output_text.delta", "sequence_number": 1, "delta": "ok"},
                {"type": "response.completed", "sequence_number": 2, "response": data},
            ]
        else:
            message = {"role": "assistant", "content": "ok"}
            data.update(object="chat.completion", choices=[{"index": 0, "message": message, "finish_reason": "stop"}])
            frames = [{**data, "object": "chat.completion.chunk", "choices": [
                {"index": 0, "delta": delta, "finish_reason": finish},
            ]} for delta, finish in [(message, None), ({}, "stop")]]
        if not body.get("stream"):
            return httpx.Response(200, json=data)
        content = "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=content + "data: [DONE]\n\n")

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(respond))
    client = LLMClient(LLMClientConfig(
        model="gpt-4o", base_url="https://speed.example.test/v1", api_key="fixture", chat_protocol=protocol,
        speed_modes=["fast"], reply_speed="fast",
    ))
    observer = RequestObservation()
    opts = {"_reply_speed": SpeedChoice.for_reply(client.config, None)}
    try:
        if stream:
            output = await aggregate_with_idle_timeout(
                client.chat_stream(MESSAGES, options=opts, request_observer=observer), idle_timeout=5,
            )
        else:
            output = await client.chat(MESSAGES, options=opts, request_observer=observer)
        assert output.content == "ok"
        assert calls[0].get("service_tier") == "fast"
        assert bool(calls[0].get("stream")) is stream
        assert observer.speed is None and observer.speed_report["actual_speed"] == "fast"
        await client.chat(MESSAGES)
        client.update_config(base_url="https://other.example.test/v1")
        await client.chat(MESSAGES, options=opts, request_observer=observer)
        assert observer.speed is None and not observer.speed_report
        assert len(calls) == 3 and all("service_tier" not in c for c in calls[1:])
        assert "_reply_speed" not in json.dumps(calls)
    finally:
        await client.close()


def test_speed_diagnostics_sanitize_unknown_values():
    route = {"model_id": "m", "requested_speed": "fast", "actual_speed": "secret", "speed_downgraded": "yes"}
    safe = public_model_route(route)["route"]
    assert safe["requested_speed"] == "fast" and not safe["actual_speed"] and not safe["speed_downgraded"]


def test_structured_rejection_only_matches_the_acceleration_parameter():
    from agent.llm.providers.openai_speed import OPENAI_SPEED

    exc = ProviderError("untrusted", status=400, code="unsupported_parameter", param="service_tier")
    assert OPENAI_SPEED.rejects(exc)
    assert not OPENAI_SPEED.rejects(ProviderError("service_tier", status=400, code="unsupported_parameter"))
    assert not OPENAI_SPEED.rejects(ProviderError("denied", status=403, code=exc.code, param=exc.param))


@pytest.mark.parametrize("protocol", ["responses", "chat_completions"])
@pytest.mark.parametrize("stream", [True, False])
async def test_structured_speed_rejection_at_litellm_http_boundary(monkeypatch, protocol, stream):
    calls = []

    def respond(request):
        body = json.loads(request.content)
        calls.append(body)
        if len(calls) == 1:
            return httpx.Response(400, json={"error": {
                "type": "invalid_request_error", "message": "This option is unavailable",
                "code": "unsupported_value", "param": "service_tier",
            }})
        result = {"id": "resp_2", "model": body["model"], "created": 1, "service_tier": "default"}
        if protocol == "responses":
            result.update(object="response", created_at=1, status="completed", output=[
                {"type": "message", "role": "assistant",
                 "content": [{"type": "output_text", "text": "ok", "annotations": []}]},
            ])
            events = [{"type": "response.completed", "sequence_number": 1, "response": result}]
        else:
            message = {"role": "assistant", "content": "ok"}
            result.update(object="chat.completion", choices=[{"index": 0, "message": message, "finish_reason": "stop"}])
            events = [{**result, "object": "chat.completion.chunk",
                       "choices": [{"index": 0, "delta": message, "finish_reason": "stop"}]}]
        if body.get("stream"):
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  content="".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n")
        return httpx.Response(200, json=result)

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(respond))
    client = LLMClient(LLMClientConfig(
        model="gpt-4o", base_url="https://speed.example.test/v1", api_key="fixture", chat_protocol=protocol,
        speed_modes=["fast"], reply_speed="fast", speed_fallback=True,
    ))
    observer = RequestObservation()
    opts = {"_reply_speed": SpeedChoice.for_reply(client.config, None)}
    try:
        if stream:
            await aggregate_with_idle_timeout(
                client.chat_stream(MESSAGES, options=opts, request_observer=observer), idle_timeout=5,
            )
        else:
            await client.chat(MESSAGES, options=opts, request_observer=observer)
        assert [item.get("service_tier") for item in calls] == ["fast", None]
        assert all(bool(item.get("stream")) is stream for item in calls)
        assert observer.speed is None and observer.speed_report["speed_downgraded"]
    finally:
        await client.close()


def test_registered_vendor_declares_its_own_parameter_aliases_and_receipts(monkeypatch):
    from dataclasses import replace

    from agent.llm.providers.catalog import CATALOG
    from agent.llm.providers.speed import SpeedAdapter, SpeedRun

    adapter = SpeedAdapter(
        parameter="latency_class", values={"fast": "low"}, models={"vendor/lite": ("fast",)},
        returned={"served-low": "fast"}, rejection_codes=frozenset({"unknown_class"}),
    )
    monkeypatch.setitem(CATALOG, "ollama", replace(CATALOG["ollama"], speed=adapter))
    cfg = LLMClientConfig(name="local", api_type="ollama", model="vendor/lite")
    assert capabilities(cfg).levels == ("fast",)
    assert not capabilities(replace(cfg, model="openai/vendor/lite")).levels
    assert not capabilities(replace(cfg, model="gpt-6.3-astra")).levels
    run = SpeedRun.bind(cfg, {"_reply_speed": SpeedChoice.for_reply(cfg, "fast")})
    assert run is not None
    request = {}
    run.apply(request)
    assert request == {"latency_class": "low"}
    run.observe({"service_tier": "fast"})
    assert not run.actual
    run.observe({"latency_class": "served-low"})
    assert run.actual == "fast"
    assert adapter.rejects(ProviderError("rejected", status=400, code="unknown_class", param="latency_class"))
    assert not adapter.rejects(ProviderError("rejected", status=400, code="unsupported_parameter", param="service_tier"))
