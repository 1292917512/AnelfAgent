"""离线供应商测试。只用临时配置、临时公钥、本机回调与模拟 HTTP，不读取真实账号。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, parse_qsl, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from agent.llm import llm_manager
from agent.llm.config import ModelType
from agent.llm.llm_manager import LLMManager
from agent.llm.model_api import ModelAPI
from agent.llm.providers import ProviderError, get_driver, loopback, openai_oauth, vault
from agent.llm.providers.chatgpt import ChatGPT, request_body
from agent.llm.providers.openai_oauth import ISSUER, PLAN, RESOURCE, TOKEN
from agent.llm.providers.speed import SpeedChoice
from agent.llm.request_observation import RequestObservation
from agent.llm.types import ChatResult


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(vault, "vault_root", lambda: tmp_path / "secure")
    mgr = LLMManager(str(tmp_path / "clients.json"))
    mgr.add_provider("ordinary")
    mgr.add_model("ordinary", "standard", "local", supports_vision=True)
    mgr.add_provider("plan", api_type="chatgpt_plan")
    factory = mgr.get_provider("plan")
    assert factory and not factory.account_enabled
    driver = get_driver(factory)
    assert isinstance(driver, ChatGPT)
    mocked = SimpleNamespace(manager=mgr, driver=driver, path=tmp_path, requests=[], replies=[])

    def handle(req: httpx.Request) -> httpx.Response:
        mocked.requests.append(req)
        assert mocked.replies, f"unexpected {req.method} {req.url.path}"
        reply = mocked.replies.pop(0)
        return reply(req) if callable(reply) else reply

    monkeypatch.setattr(
        openai_oauth, "async_network_client", lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(handle))
    )
    monkeypatch.setattr(llm_manager, "fallback_enabled", lambda _: True)
    return mocked


def setup_models(world) -> None:
    mgr = world.manager
    for mid in ("a", "b"):
        mgr.add_model("plan", mid, "test-" + mid, supports_vision=True)
        assert not mgr.get_client(mid).config.enabled
        mgr.update_model(mid, enabled=True)
    assert mgr.get_default().config.name == "standard"
    assert mgr.get_enabled_client("a") is None
    mgr.update_provider("plan", account_enabled=True)
    assert mgr.get_default().config.name == "standard"
    mgr.set_type_priority("chat", ["a", "b", "standard"])


async def session(world, **extra) -> None:
    async with world.driver.vault.lock():
        world.driver.vault.save(
            {
                "host": "host",
                "client_id": "issued",
                "access_token": "temporary-bearer",
                "refresh_token": "rotate-me",
                "expires": time.time() + 900,
                "scope": PLAN,
                **extra,
            }
        )


def sse(*events: dict) -> httpx.Response:
    return httpx.Response(
        200,
        text="".join("data: " + json.dumps(event) + "\n\n" for event in events),
        headers={"content-type": "text/event-stream; charset=utf-8"},
    )


def test_switch_is_persistent_and_isolates_models(world):
    mgr = world.manager
    setup_models(world)
    assert mgr.get_default().config.name == "a"
    assert mgr.update_model("b", enabled=False)
    mgr.update_provider("plan", account_enabled=False)
    assert mgr.get_default().config.name == "standard"
    assert mgr.get_client("a").config.enabled
    assert mgr.get_fallback_clients(exclude="standard") == []
    assert not mgr.set_default("a")
    assert mgr.resolve_client("test-a") is None
    assert mgr.get_by_type(ModelType.VISION).config.name == "standard"
    saved = LLMManager(mgr.config_path)
    assert saved.get_provider("plan").connection_id == world.driver.vault.key
    assert world.driver.vault.key not in str(saved.list_providers())
    assert saved.get_client_by_id("a") is None
    saved.update_provider("plan", account_enabled=True)
    assert saved.get_client_by_id("a") and not saved.get_client_by_id("b")
    assert saved.get_default().config.name == "standard"
    assert saved.set_default("a")
    assert not saved.copy_model("plan", "a", "b")
    assert saved.copy_model("plan", "a", "copy") and not saved.get_enabled_client("copy")
    assert not LLMManager(mgr.config_path).get_enabled_client("copy")
    assert not world.requests
    assert not (world.path / "secure").exists()


@pytest.mark.parametrize(
    "patch", [{"api_key": "should-not-save"}, {"base_url": "https://example.com"}, {"api_type": "openai"}]
)
def test_fixed_endpoint_and_credentials(world, patch):
    with pytest.raises(ValueError):
        world.manager.update_provider("plan", **patch)
    assert "should-not-save" not in Path(world.manager.config_path).read_text(encoding="utf8")


async def _authorize_in_browser(world, monkeypatch):
    launched = []
    monkeypatch.setattr(loopback.webbrowser, "open", lambda url: launched.append(url) or True)
    driver = world.driver
    await driver.login()
    params = dict(parse_qsl(urlsplit(launched[0]).query))
    assert params["client_id"] == "dynamic_agent_client"
    assert params["agent_name_hint"] == "AnelfAgent" and params["ext_agent_host_id"].startswith("urn:uuid:")
    assert params["resource"] == RESOURCE and PLAN in params["scope"]
    callback = params["redirect_uri"]
    assert callback.startswith("http://127.0.0.1:") and callback.endswith("/auth/callback")
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    claims = {
        "exp": int(time.time() + 600),
        "iat": int(time.time()),
        "sub": "fake",
        "nonce": params["nonce"],
        "iss": ISSUER,
        "aud": "issued",
        "email": "example@test.invalid",
    }
    id_token = jwt.encode(claims, key, algorithm="RS256", headers={"kid": "one"})

    def exchange(req):
        form = dict(parse_qsl(req.content.decode()))
        assert str(req.url) == TOKEN
        assert form["redirect_uri"] == callback and form["client_id"] == "issued" and form["code"] == "fake"
        digest = hashlib.sha256(form["code_verifier"].encode()).digest()
        assert base64.urlsafe_b64encode(digest).decode().rstrip("=") == params["code_challenge"]
        return httpx.Response(
            200,
            json={
                "access_token": "temporary-bearer",
                "refresh_token": "rotate-me",
                "id_token": id_token,
                "token_type": "Bearer",
                "scope": PLAN,
                "expires_in": 3600,
            },
        )

    world.replies.extend([exchange, httpx.Response(200, json={"keys": [{**jwk, "kid": "one", "alg": "RS256"}]})])
    async with httpx.AsyncClient(trust_env=False) as http:
        assert (await http.get(callback, params={"state": "bad"})).status_code == 400
        assert driver.status()["pending"] and not world.requests
        reply = await http.get(callback, params={"state": params["state"], "client_id": "issued", "code": "fake"})
        assert reply.status_code == 200, reply.text
    await asyncio.sleep(0.05)
    assert driver.status()["authorized"] and not driver.status()["pending"]
    return launched, params


async def test_oauth_loopback_verification_rotation_and_signout(world, monkeypatch):
    launched, params = await _authorize_in_browser(world, monkeypatch)
    driver = world.driver
    with pytest.raises(ValueError):
        world.manager.remove_provider("plan")
    assert "temporary-bearer" not in str(driver.status()) + Path(world.manager.config_path).read_text(encoding="utf8")
    if os.name == "nt":
        assert b"temporary-bearer" not in driver.vault.path.read_bytes()
    else:
        assert driver.vault.path.stat().st_mode & 0o077 == 0
    await driver.login()
    second = parse_qs(urlsplit(launched[1]).query)
    assert second["client_id"] == ["issued"] and second["ext_agent_host_id"] == [params["ext_agent_host_id"]]
    assert second["state"] != [params["state"]] and "agent_name_hint" not in second
    await driver.cancel()
    assert world.manager.add_provider("other", api_type="chatgpt_plan")
    other = get_driver(world.manager.get_provider("other"))
    await other.login()
    third = parse_qs(urlsplit(launched[2]).query)
    assert third["client_id"] == ["dynamic_agent_client"] and third["ext_agent_host_id"] == second["ext_agent_host_id"]
    assert not other.status()["authorized"]
    await other.cancel()
    world.replies.extend(
        [httpx.Response(200, json={"revocation_endpoint": ISSUER + "/api/accounts/oauth/revoke"}), httpx.Response(200)]
    )
    assert await driver.logout()
    assert not driver.status()["authorized"]
    assert driver.vault.read()["client_id"] == "issued"
    assert not {"access_token", "refresh_token", "id_token", "email"} & driver.vault.read().keys()
    assert not driver.status()["account"]
    await driver.login()
    returned = parse_qs(urlsplit(launched[-1]).query)
    assert returned["client_id"] == ["issued"] and returned["ext_agent_host_id"] == second["ext_agent_host_id"]
    assert not {"id_token_hint", "agent_name_hint", "prompt"} & returned.keys()
    await driver.cancel()


async def test_signed_callback_to_catalog_and_shared_model_after_restart(world, monkeypatch):
    """完整本地回调与路由，只有外部端点使用模拟响应。"""
    await _authorize_in_browser(world, monkeypatch)
    world.replies.append(httpx.Response(200, json={"models": [{"slug": "demo", "visibility": "list"}]}))
    entry, = await world.driver.catalog()
    world.manager.add_model("plan", "plan/demo", **entry["settings"])
    world.manager.update_model("plan/demo", enabled=True)
    world.manager.update_provider("plan", account_enabled=True)
    restarted = LLMManager(world.manager.config_path)
    first, second = ModelAPI(restarted), ModelAPI(restarted)
    messages = [{"role": "user", "content": "hi"}]
    for api in (first, second):
        world.replies.append(httpx.Response(200, content=(
            b'data: {"type":"response.output_text.delta","delta":"OK"}\n\n'
            b'data: {"type":"response.completed","response":{"status":"completed","output":[]}}\n\n'
        )))
        answer = await api.chat(messages, model_id="plan/demo", stream=True, max_retries=0)
        assert answer.content == "OK" and answer.route["provider_id"] == "plan"
        assert world.requests[-1].headers["authorization"] == "Bearer temporary-bearer"
        assert str(world.requests[-1].url) == RESOURCE + "/responses"
    world.replies.extend([
        httpx.Response(200, json={"revocation_endpoint": ISSUER + "/api/accounts/oauth/revoke"}),
        httpx.Response(200),
    ])
    assert await world.driver.logout()
    sent = len(world.requests)
    for api in (first, second):
        with pytest.raises(ProviderError):
            await api.chat(messages, model_id="plan/demo", stream=True, max_retries=0)
    assert len(world.requests) == sent


async def test_refresh_serialized_across_callers(world):
    await session(world, expires=time.time() - 1)
    world.replies.append(
        httpx.Response(
            200,
            json={"token_type": "Bearer", "expires_in": 3600, "access_token": "renewed", "refresh_token": "rotated"},
        )
    )
    values = await asyncio.gather(*(world.driver.token() for _ in range(4)))
    assert values == ["renewed"] * 4
    assert len(world.requests) == 1 and world.driver.vault.read()["refresh_token"] == "rotated"
    assert b"scope=" not in world.requests[0].content


async def test_invalid_grant_disables_session_only(world):
    await session(world, expires=0)
    world.replies.append(httpx.Response(400, json={"error": "invalid_grant"}))
    with pytest.raises(ProviderError):
        await world.driver.token()
    assert world.driver.vault.read() == {"host": "host", "client_id": "issued"}


async def test_scope_and_catalog(world):
    await session(world, scope="openid email")
    with pytest.raises(ProviderError):
        await world.driver.catalog()
    assert not world.requests
    await session(world)
    world.replies.append(
        httpx.Response(
            200,
            json={
                "models": [
                    {"slug": "hidden", "visibility": "hide"},
                    {
                        "slug": "included",
                        "display_name": "Name",
                        "visibility": "list",
                        "context_window": 1234,
                        "input_modalities": ["text", "image"],
                        "supported_reasoning_levels": [{"effort": "high"}],
                    },
                ]
            },
        )
    )
    entries = await world.driver.catalog()
    assert len(entries) == 1 and entries[0]["display_name"] == "Name"
    assert str(world.requests[0].url) == RESOURCE + "/models"
    assert entries[0]["settings"]["supports_vision"]
    world.manager.add_model("plan", "plan/included", **entries[0]["settings"])
    assert world.manager.get_client("plan/included").reply_efforts.levels == ("high",)


async def test_account_stream_repairs_suffix_and_honors_incomplete_event(world):
    setup_models(world)
    await session(world)
    client = world.manager.get_default()
    world.replies.append(sse(
        {"type": "response.output_text.delta", "delta": "ans"},
        {"type": "response.completed", "response": {"output_text": "answer"}},
    ))
    assert (await client.chat([{"role": "user", "content": "test"}])).content == "answer"
    world.replies.append(sse({"type": "response.incomplete", "response": {
        "incomplete_details": {"reason": "max_output_tokens"},
        "output": [{"type": "function_call", "name": "save", "call_id": "c1", "arguments": "{}"}],
    }}))
    result = await client.chat([{"role": "user", "content": "test"}])
    assert not result.tool_calls and result.finish_reason == "length" and result.responses_output is None


async def test_payload_tool_roundtrip_and_usage(world):
    setup_models(world)
    await session(world)
    client = world.manager.get_default()
    world.manager.update_model(
        "a",
        supports_reasoning=True,
        thinking={"param": "reasoning_effort", "map": {"high": "high"}},
        reasoning_effort="high",
        extra_body={"summary": "auto", "verbosity": "low"},
        builtin_tools=["web_search"],
    )
    tools = [{"type": "function", "function": {"name": name}} for name in ("decide", "other")]
    messages = [
        {"role": "system", "content": "rules"},
        {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]},
    ]
    call = {"type": "function_call", "name": "decide", "namespace": "anelf", "call_id": "c1", "arguments": "{}"}
    output = [{"type": "reasoning", "encrypted_content": "test-encrypted", "summary": []}, call]
    world.replies.append(
        sse(
            {"type": "response.reasoning_summary_text.delta", "delta": "summary"},
            {"type": "response.output_item.done", "item": call},
            {
                "type": "response.completed",
                "response": {
                    "output": output,
                    "usage": {"input_tokens": 10, "output_tokens": 5, "input_tokens_details": {"cached_tokens": 3}},
                },
            },
        )
    )
    observation = RequestObservation()
    result = await client.chat(
        messages,
        tools=tools,
        tool_choice={"type": "function", "function": {"name": "decide"}},
        options={"max_tokens": 200, "temperature": 1, "top_p": 1},
        request_observer=observation,
    )
    assert result.tool_calls[0].id == "c1" and result.reasoning_content == "summary"
    assert result.usage.cache_read_input_tokens == 3
    assert observation.reasoning_effort == "high" and "temporary-bearer" not in str(observation)
    req = world.requests[0]
    assert str(req.url) == RESOURCE + "/responses" and req.headers["authorization"] == "Bearer temporary-bearer"
    body = json.loads(req.content)
    assert body["stream"] and not body["store"] and not {"top_p", "temperature", "max_output_tokens"} & body.keys()
    assert body["input"][0]["content"][0]["type"] == "input_image" and body["instructions"] == "rules"
    assert body["reasoning"] == {"summary": "auto", "effort": "high"} and body["text"]["verbosity"] == "low"
    assert body["tool_choice"] == "required" and len(body["tools"]) == 1
    assert [f["name"] for f in body["tools"][0]["tools"]] == ["decide"]
    replay = request_body(
        client,
        [
            *messages,
            {
                "role": "assistant",
                "responses_output": result.responses_output,
                "_reasoning_origin": result.reasoning_origin,
            },
            {"role": "tool", "tool_call_id": "c1", "content": "ok"},
        ],
        None,
        tools,
        None,
    )
    assert replay["input"][-3:-1] == output and replay["input"][-1]["call_id"] == "c1"
    assert replay["tools"][-1] == {"type": "web_search"}


def _completed(output=(), *, tokens=5, **fields):
    return {"type": "response.completed", "response": {
        "status": "completed", "output": list(output), "usage": {"input_tokens": 100, "output_tokens": tokens},
        **fields,
    }}


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("mode", ["tool_only", "empty", "rejected"])
async def test_plan_builtin_restores_local_tools_for_this_turn_only(world, monkeypatch, stream, mode):
    from unittest.mock import Mock

    from agent.llm import scope_usage

    setup_models(world)
    await session(world)
    mgr = world.manager
    mgr.update_model("a", builtin_tools=["web_search"])
    client = mgr.get_default()
    tools = [{"type": "function", "function": {"name": name}} for name in ("web_search", "notify")]
    messages = [{"role": "user", "content": "check"}]
    entry = {"type": "web_search_call", "id": "ws_1", "action": {"type": "search", "query": "private"},
             "status": "completed"}
    if mode == "tool_only":
        world.replies.append(sse(
            {"type": "response.web_search_call.in_progress"},
            {"type": "response.output_item.done", "output_index": 0, "item": entry},
            _completed(tokens=222),
        ))
    elif mode == "empty":
        world.replies.append(sse(_completed(tokens=222)))
    else:
        world.replies.append(httpx.Response(400, json={"error": {
            "code": "subscription_sharing_unsupported_capability", "param": "tools[1].type",
        }}))
    call = {"type": "function_call", "name": "web_search", "call_id": "local", "arguments": "{}"}
    world.replies.append(sse(_completed([call])))
    disabled = set()
    observer = RequestObservation(builtin_disabled=disabled)
    ledger = Mock()
    monkeypatch.setattr(scope_usage, "current_stats", lambda: ledger)
    monkeypatch.setattr(scope_usage, "current_usage_scope", lambda: "scope")
    result = await mgr.chat_with_fallback(messages, tools=tools, client=client, stream=stream,
                                          request_observer=observer, max_retries=0)
    assert len(world.requests) == 2 and observer.attempt_count == 2
    assert result.route["builtin_fallback"] == mode and not result.route["fallback"]
    assert "private" not in str(mgr.route_history.recent()) and "private" not in str(observer.cache_diagnostics())
    assert result.tool_calls[0].id == "local" and result.usage.completion_tokens == 5
    assert [c.args[1].completion_tokens for c in ledger.record.call_args_list] == ([5] if mode == "rejected" else [222, 5])
    first, recovered = [json.loads(r.content) for r in world.requests]
    assert first["tools"][-1] == {"type": "web_search"}
    assert [t["name"] for t in first["tools"][0]["tools"]] == ["notify"]
    assert len(recovered["tools"]) == 1
    assert [t["name"] for t in recovered["tools"][0]["tools"]] == ["web_search", "notify"]
    assert recovered["input"] == first["input"] + ([entry] if mode == "tool_only" else [])
    assert client.config.builtin_tools == ["web_search"] and len(tools) == 2 and len(messages) == 1
    for isolated in (False, True):
        world.replies.append(sse(_completed(output_text="ok")))
        obs = RequestObservation(builtin_disabled=set() if isolated else disabled)
        assert (await client.chat(messages, tools=tools, request_observer=obs)).content == "ok"
        assert len(json.loads(world.requests[-1].content)["tools"]) == (2 if isolated else 1)


@pytest.mark.parametrize("choice", ["required", "none", {"type": "function", "function": {"name": "web_search"}}])
def test_forced_plan_choice_preserves_local_shadowed_function(world, choice):
    setup_models(world)
    world.manager.update_model("a", builtin_tools=["web_search"])
    body = request_body(world.manager.get_default(), [{"role": "user", "content": "test"}], None,
                        [{"type": "function", "function": {"name": "web_search"}}], choice)
    assert len(body["tools"]) == 1 and body["tools"][0]["tools"][0]["name"] == "web_search"


@pytest.mark.parametrize("allow,metered", [(False, True), (True, False), (True, True)])
async def test_plan_exhausted_empty_output_respects_model_fallback(world, monkeypatch, allow, metered):
    from agent.llm.routing_policy import RoutingPolicy

    setup_models(world)
    await session(world)
    mgr = world.manager
    mgr.update_model("a", builtin_tools=["web_search"])
    mgr.update_model("b", enabled=False)
    mgr.update_routing(RoutingPolicy(allow_metered_fallback=metered))
    monkeypatch.setattr(llm_manager, "fallback_enabled", lambda _: allow)
    backup = AsyncMock(return_value=ChatResult(content="backup"))
    monkeypatch.setattr(mgr.get_client("standard"), "chat", backup)
    hosted = {"type": "web_search_call", "id": "private", "status": "completed"}
    world.replies.extend([sse(_completed([hosted])), sse(_completed())])
    req = mgr.chat_with_fallback([{"role": "user", "content": "test"}],
                                 tools=[{"type": "function", "function": {"name": "web_search"}}])
    if allow and metered:
        result = await req
        assert result.content == "backup" and result.route["fallback"]
        backup.assert_awaited_once()
        assert "private" not in str(backup.await_args.args)
    else:
        with pytest.raises(ProviderError, match="恢复本地工具"):
            await req
        backup.assert_not_awaited()
    assert len(world.requests) == 2
    steps = mgr.route_history.recent()[0]["steps"]
    assert steps[0]["builtin_fallback"] == "tool_only"
    if not metered:
        assert steps[-1]["reason"] == "metered_blocked"


@pytest.mark.parametrize("stream", [True, False])
async def test_invoker_keeps_builtin_recovery_within_one_tool_chain(world, monkeypatch, stream):
    """经主对话入口走完检索、恢复本地工具、回填工具结果和独立下一轮。"""
    from unittest.mock import Mock

    from agent.context.message_schema import preserve_reasoning_fields
    from agent.llm import scope_usage
    from agent.mind.execution.tool_view import ToolView
    from agent.mind.llm_invoker import ModelInvoker

    setup_models(world)
    await session(world)
    mgr = world.manager
    mgr.update_model("a", builtin_tools=["web_search"])
    invoker = ModelInvoker(SimpleNamespace(
        llm=mgr.get_default(), llm_manager=mgr,
        config=SimpleNamespace(llm_timeout=10, llm_max_retries=0, log_ai_output=False),
    ))
    ledger = Mock()
    monkeypatch.setattr(scope_usage, "current_stats", lambda: ledger)
    monkeypatch.setattr(scope_usage, "current_usage_scope", lambda: "isolated")
    messages = [{"role": "user", "content": "test"}]
    tools = [{"type": "function", "function": {"name": "web_search", "parameters": {"type": "object"}}}]
    view = ToolView()
    hosted = {"type": "web_search_call", "id": "ws_ok", "status": "completed"}
    call = {"type": "function_call", "name": "web_search", "call_id": "local", "arguments": "{}"}
    world.replies.extend([
        sse({"type": "response.web_search_call.searching"}, _completed([hosted], tokens=9)),
        sse(_completed([call], tokens=6)), sse(_completed(output_text="done")), sse(_completed(output_text="fresh")),
    ])
    result = await invoker.invoke(messages, tools, tool_view=view, stream=stream)
    assert [tool.id for tool in result.tool_calls] == ["local"]
    assert result.responses_output == [hosted, call]
    assert result.route["builtin_fallback"] == "tool_only" and not result.route["fallback"]
    assert mgr.route_history.recent()[0]["steps"][0]["intermediate_tokens"] == 109
    assistant = {"role": "assistant", "content": "", "tool_calls": [result.tool_calls[0].raw]}
    preserve_reasoning_fields(assistant, result, tools_present=True)
    chain = [*messages, assistant, {"role": "tool", "tool_call_id": "local", "content": "verified"}]
    answer = await invoker.invoke(chain, tools, tool_view=view, stream=stream, iteration=1)
    assert answer.content == "done" and answer.route["builtin_fallback"] == "turn"
    fresh = await invoker.invoke(messages, tools, tool_view=ToolView(), stream=stream)
    assert fresh.content == "fresh" and "builtin_fallback" not in fresh.route
    assert [c.args[1].completion_tokens for c in ledger.record.call_args_list] == [9, 6, 5, 5]
    wires = [json.loads(r.content) for r in world.requests]
    assert [[tool["type"] for tool in body["tools"]] for body in wires] == [
        ["web_search"], ["namespace"], ["namespace"], ["web_search"],
    ]
    assert [item.get("type") for item in wires[2]["input"][-3:]] == [
        "web_search_call", "function_call", "function_call_output",
    ]


@pytest.mark.parametrize("kind", ["output_item.done", "output_text.done", "output_text.delta"])
async def test_plan_builtin_text_can_arrive_before_a_partial_terminal(world, kind):
    setup_models(world)
    await session(world)
    mgr = world.manager
    mgr.update_model("a", builtin_tools=["web_search"])
    item = {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "ok"}]}
    frame = {"type": f"response.{kind}", "output_index": 1}
    frame.update({"item": item} if kind == "output_item.done" else {"delta" if kind.endswith("delta") else "text": "ok"})
    hosted = {"type": "web_search_call", "id": "ws_1", "status": "completed"}
    world.replies.append(sse({"type": "response.web_search_call.searching"}, frame, _completed([hosted])))
    tools = [{"type": "function", "function": {"name": "send_message"}}]
    obs = RequestObservation()
    client = mgr.get_default()
    chunks = [chunk async for chunk in client.chat_stream([{"role": "user", "content": "test"}],
                                                         tools=tools, request_observer=obs)]
    assert not chunks[0].has_output
    assert "".join(chunk.content for chunk in chunks) == "ok"
    assert chunks[-1].finish_reason == "stop" and len(world.requests) == 1
    assert obs.cache_diagnostics()["builtin_events"] == ["web_search_call"]
    assert not obs.builtin_disabled
    saved = {"role": "assistant", "content": "ok", "responses_output": chunks[-1].responses_output,
             "_reasoning_origin": chunks[-1].reasoning_origin}
    replay = request_body(client, [saved], None, tools, None)["input"]
    assert replay[0] == hosted and str(replay).count("ok") == 1


@pytest.mark.parametrize("events", [
    [{"type": "response.web_search_call.in_progress"}],
    [{"type": "response.refusal.done", "refusal": "declined"}],
    [{"type": "response.failed", "response": {
        "error": {"code": "server_error"}, "output": [{"type": "web_search_call", "status": "in_progress"}]}}],
    [{"type": "response.output_item.done", "item": {"type": "unknown_vendor_call"}}, _completed()],
    [{"type": "response.output_text.done", "text": "do not restore"},
     {"type": "response.refusal.done", "refusal": "refused"}, _completed()],
    [{"type": "response.output_text.delta", "delta": "partial"}],
    [{"type": "response.output_item.done", "item": {"type": "function_call", "name": "local",
                                                       "arguments": "{}", "call_id": "only-fragment"}}, _completed()],
])
async def test_plan_started_or_refused_tools_never_trigger_backup(world, monkeypatch, events):
    setup_models(world)
    await session(world)
    mgr = world.manager
    mgr.update_model("a", builtin_tools=["web_search"])
    backup = AsyncMock(return_value=ChatResult(content="unexpected"))
    monkeypatch.setattr(mgr.get_client("standard"), "chat", backup)
    world.replies.append(sse(*events))
    with pytest.raises(ProviderError) as exc:
        await mgr.chat_with_fallback([{"role": "user", "content": "test"}],
                                     tools=[{"type": "function", "function": {"name": "local"}}], max_retries=2)
    assert not exc.value.fallback and len(world.requests) == 1
    backup.assert_not_awaited()


@pytest.mark.parametrize("action", ["close", "reconfigure", "other_turn"])
async def test_recovery_obeys_cancellation_configuration_and_concurrent_turns(world, action):
    setup_models(world)
    await session(world)
    mgr = world.manager
    mgr.update_model("a", builtin_tools=["web_search"])
    client = mgr.get_default()
    messages = [{"role": "user", "content": "first"}]
    tools = [{"type": "function", "function": {"name": "web_search"}}]
    world.replies.append(sse(_completed()))
    stream = client.chat_stream(messages, tools=tools)
    assert not (await anext(stream)).has_output
    try:
        if action == "other_turn":
            world.replies.extend([sse(_completed(output_text="second")), sse(_completed(output_text="first"))])
            assert (await client.chat(messages, tools=tools)).content == "second"
            assert [part.content async for part in stream] == ["first"]
            assert [json.loads(r.content)["tools"][0]["type"] for r in world.requests] == [
                "web_search", "web_search", "namespace",
            ]
        elif action == "reconfigure":
            mgr.update_model("a", builtin_tools=[])
            with pytest.raises(ProviderError) as exc:
                await anext(stream)
            assert exc.value.code == "changed"
    finally:
        await stream.aclose()
    assert len(world.requests) == (3 if action == "other_turn" else 1)


@pytest.mark.parametrize("param,code", [
    ("tools[0].type", "unsupported_parameter"), ("tools", "unsupported_tool"),
    ("tools[1].type", "invalid_request_error"), ("unrelated", "unsupported_parameter"),
])
async def test_mixed_directory_needs_a_precise_builtin_rejection(world, param, code):
    setup_models(world)
    await session(world)
    mgr = world.manager
    mgr.update_model("a", builtin_tools=["web_search"])
    world.replies.append(httpx.Response(400, json={"error": {"param": param, "code": code}}))
    with pytest.raises(ProviderError):
        await mgr.get_default().chat([{"role": "user", "content": "test"}],
                                     tools=[{"type": "function", "function": {"name": "local"}}])
    assert len(world.requests) == 1


async def _speed_session(world, *, retry: bool = False, model: str = "gpt-6.3-astra", mode: str = "fast"):
    await session(world)
    mgr = world.manager
    assert mgr.add_model("plan", "main", model)
    mgr.update_model("main", enabled=True, speed_fallback=retry)
    mgr.update_provider("plan", account_enabled=True)
    client = mgr.get_client("main")
    return dict(
        client=client, messages=[{"role": "user", "content": "hi"}],
        options={"_reply_speed": SpeedChoice.for_reply(client.config, mode)}, purpose="reply", max_retries=0,
    )


@pytest.mark.parametrize("reject", ["tools[0].type", "service_tier", ""])
async def test_builtin_and_speed_have_independent_recovery_and_receipts(world, reject):
    call = await _speed_session(world, retry=True)
    mgr = world.manager
    mgr.update_model("main", builtin_tools=["web_search"])
    call["tools"] = [{"type": "function", "function": {"name": "web_search"}}]
    if reject != "tools[0].type":
        hit = {"type": "web_search_call", "id": "ws_1", "status": "completed"}
        world.replies.append(sse(_completed([hit], service_tier="priority")))
    if reject:
        world.replies.append(httpx.Response(400, json={"error": {
            "code": "subscription_sharing_unsupported_capability", "param": reject,
        }}))
    world.replies.append(sse(_completed(output_text="done")))
    result = await mgr.chat_with_fallback(**call, stream=True)
    bodies = [json.loads(r.content) for r in world.requests]
    assert bodies[0]["tools"] == [{"type": "web_search"}] and bodies[0]["service_tier"] == "priority"
    assert all(b["tools"][0]["type"] == "namespace" for b in bodies[1:])
    assert result.content == "done" and not result.route["fallback"]
    # 首次响应的服务等级只对应检索步骤，不能算作续答的实际速度。
    assert result.route["requested_speed"] == "fast" and not result.route["actual_speed"]
    assert result.route["builtin_fallback"] == ("rejected" if reject == "tools[0].type" else "tool_only")
    if reject == "service_tier":
        assert len(bodies) == 3 and bodies[1].pop("service_tier") == "priority" and bodies[1] == bodies[2]
        assert result.route["speed_downgraded"]
    else:
        assert len(bodies) == 2 and bodies[1]["service_tier"] == "priority" and not result.route["speed_downgraded"]
        assert call["client"].reply_capabilities()["speed_levels"] == ["fast"]


@pytest.mark.parametrize("actual, expected", [("priority", "fast"), ("fast", "fast"), ("default", "standard"), ("", "")])
async def test_speed_uses_official_plan_and_only_trusts_returned_tier(world, actual, expected):
    call = await _speed_session(world)
    world.replies.append(httpx.Response(200, json={"models": [{
        "visibility": "list", "slug": "gpt-6.3-astra",
        "service_tiers": [{"id": "priority"}], "additional_speed_tiers": ["fast"],
    }]}))
    await world.driver.catalog()
    payload = {"output_text": "ok", **({"service_tier": actual} if actual else {})}
    world.replies.append(sse(
        {"type": "response.created", "response": {"service_tier": "priority"}},
        {"type": "response.completed", "response": payload},
    ))
    result = await world.manager.chat_with_fallback(**call, stream=True)
    assert result.content == "ok"
    body = json.loads(world.requests[-1].content)
    assert body["service_tier"] == "priority" and "_reply_speed" not in body
    assert len(world.requests) == 2
    assert result.route["requested_speed"] == "fast" and result.route["actual_speed"] == expected
    assert not result.route["speed_downgraded"]
    assert world.manager.route_history.recent()[0]["steps"][0]["actual_speed"] == expected


@pytest.mark.parametrize("catalog,mode,expected", [
    ({"service_tiers": ["fast"]}, "fast", "fast"),
    ({"service_tiers": ["fast", "priority"]}, "fast", "priority"),
    ({"additional_speed_tiers": ["fast"]}, "fast", "priority"),
    ({"service_tiers": [{"id": "priority"}, {"id": "ultrafast"}]}, "ultrafast", "ultrafast"),
    (None, "fast", "priority"),
])
async def test_plan_speed_resolves_wire_value_from_latest_directory_and_legacy_cache(world, catalog, mode, expected):
    call = await _speed_session(world, model="gpt-6.2-sol", mode=mode)
    model = call["client"].config.model
    if catalog is None:
        await session(world, speed_catalog={model: ["fast"]})
    else:
        world.replies.append(httpx.Response(200, json={"models": [
            {"slug": model, "visibility": "list", **catalog},
        ]}))
        await world.driver.catalog()
    world.replies.append(sse({"type": "response.completed", "response": {
        "output_text": "ok", "service_tier": expected,
    }}))
    result = await world.manager.chat_with_fallback(**call)
    assert json.loads(world.requests[-1].content)["service_tier"] == expected
    assert result.route["actual_speed"] == mode


@pytest.mark.parametrize("stream", [True, False])
async def test_speed_rejection_retries_only_the_same_model_once_by_opt_in(world, stream):
    call = await _speed_session(world, retry=True)
    rejection = {"error": {"code": "subscription_sharing_unsupported_capability", "param": "service_tier"}}
    world.replies.extend([
        httpx.Response(400, json=rejection),
        sse({"type": "response.completed", "response": {"output_text": "ok", "service_tier": "default"}}),
    ])
    result = await world.manager.chat_with_fallback(**call, stream=stream)
    first, second = [json.loads(request.content) for request in world.requests]
    assert first.pop("service_tier") == "priority" and first == second
    assert result.route["actual_speed"] == "standard" and result.route["speed_downgraded"]
    assert not result.route["fallback"] and result.content == "ok"
    assert not world.driver.status()["paused"]
    assert not call["client"].reply_capabilities().get("speed_levels")
    assert not SpeedChoice.for_reply(call["client"].config, "fast")
    assert "speed_denied" not in openai_oauth._signed_out(world.driver.vault.read())
    world.replies.append(httpx.Response(200, json={"models": [
        {"slug": "gpt-6.3-astra", "visibility": "list", "service_tiers": ["fast"]},
    ]}))
    await world.driver.catalog()
    assert call["client"].reply_capabilities()["speed_levels"] == ["fast"]


@pytest.mark.parametrize("permit, param, status", [
    (False, "service_tier", 400), (True, "tools", 400), (True, "service_tier", 403),
])
async def test_speed_decline_never_forwards_to_paid_backup(world, monkeypatch, permit, param, status):
    call = await _speed_session(world, retry=permit)
    backup = AsyncMock(return_value=ChatResult(content="paid"))
    monkeypatch.setattr(world.manager.get_client("standard"), "chat", backup)
    rejection = {"error": {"code": "subscription_sharing_unsupported_capability", "param": param}}
    world.replies.append(httpx.Response(status, json=rejection))
    with pytest.raises(ProviderError):
        await world.manager.chat_with_fallback(**call)
    assert len(world.requests) == 1
    backup.assert_not_called()
    eligible = bool(call["client"].reply_capabilities().get("speed_levels"))
    assert eligible == (param != "service_tier" or status != 400)


async def test_plan_never_replays_speed_after_tool_started(world):
    call = await _speed_session(world, retry=True)
    error = {"code": "subscription_sharing_unsupported_capability", "param": "service_tier"}
    world.replies.append(sse(
        {"type": "response.web_search_call.in_progress"},
        {"type": "response.failed", "response": {"error": error}},
    ))
    with pytest.raises(ProviderError):
        await world.manager.chat_with_fallback(**call, stream=True)
    assert len(world.requests) == 1


async def test_quota_skips_whole_account_then_recovers(world, monkeypatch):
    setup_models(world)
    await session(world)
    client = world.manager.get_default()
    backup = AsyncMock(return_value=ChatResult(content="ok", model="local"))
    monkeypatch.setattr(world.manager.get_client("standard"), "chat", backup)
    world.replies.append(httpx.Response(429, json={"error": {"code": "subscription_sharing_usage_limit_exceeded"}}))
    messages = [{"role": "user", "content": "hello"}]
    for _ in range(2):
        result = await world.manager.chat_with_fallback(messages, client=client, max_retries=2)
        assert result.model == "local"
    assert len(world.requests) == 1 and backup.await_count == 2
    assert world.driver.status()["paused"] and not world.driver.status()["until"]
    assert world.manager.get_default() is client
    monkeypatch.setattr(llm_manager, "fallback_enabled", lambda _: False)
    with pytest.raises(ProviderError):
        await world.manager.chat_with_fallback(messages)
    await world.driver.resume()
    world.replies.append(sse({"type": "response.completed", "response": {"output_text": "restored"}}))
    assert (await world.manager.chat_with_fallback(messages)).content == "restored"
    assert backup.await_count == 2


async def test_explicit_account_resume_is_not_shadowed_by_a_second_model_cooldown(world):
    setup_models(world)
    await session(world)
    client = world.manager.get_default()
    messages = [{"role": "user", "content": "hello"}]
    world.replies.append(httpx.Response(429, json={"error": {"code": "rate_limit_exceeded"}},
                                       headers={"Retry-After": "120"}))
    with pytest.raises(ProviderError):
        await client.chat(messages)
    assert world.driver.status()["paused"]
    await world.driver.resume()
    world.replies.append(sse({"type": "response.completed", "response": {"output_text": "restored"}}))
    assert (await client.chat(messages)).content == "restored"
    assert len(world.requests) == 2


@pytest.mark.parametrize("status, code", [(429, "subscription_sharing_usage_limit_exceeded"), (503, "server_error")])
async def test_retry_after_is_shared_and_expires(world, status, code):
    setup_models(world)
    await session(world)
    world.replies.append(httpx.Response(status, json={"error": {"code": code}}, headers={"Retry-After": "120"}))
    with pytest.raises(ProviderError):
        await world.manager.get_default().chat([{"role": "user", "content": "hello"}])
    assert 117 < world.driver.status()["until"] - time.time() <= 120
    with pytest.raises(ProviderError):
        await world.manager.get_client("b").chat([{"role": "user", "content": "hello"}])
    assert len(world.requests) == 1
    await session(world, paused=True, until=time.time() - 1)
    assert not world.driver.status()["paused"]
    assert await world.driver.token() == "temporary-bearer"


async def test_idle_timeout_after_output_blocks_replay(world, monkeypatch):
    class Stalled(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"type":"response.output_text.delta","delta":"partial"}\n\n'
            await asyncio.Event().wait()

    setup_models(world)
    await session(world)
    backup = AsyncMock()
    monkeypatch.setattr(world.manager.get_client("standard"), "chat_stream", backup)
    world.replies.append(httpx.Response(200, stream=Stalled(), headers={"content-type": "text/event-stream"}))
    with pytest.raises(ProviderError) as failure:
        await world.manager.chat_with_fallback(
            [{"role": "user", "content": "hi"}], stream=True, timeout=0.5, max_retries=0
        )
    assert not failure.value.fallback and len(world.requests) == 1
    backup.assert_not_called()


async def test_unauthorized_never_falls_back_to_paid_model(world, monkeypatch):
    setup_models(world)
    backup = AsyncMock()
    monkeypatch.setattr(world.manager.get_client("standard"), "chat", backup)
    with pytest.raises(ProviderError) as error:
        await world.manager.chat_with_fallback([{"role": "user", "content": "hi"}])
    assert not error.value.fallback and not world.requests
    backup.assert_not_awaited()


@pytest.mark.parametrize("failure", ["partial", "policy", "capability"])
async def test_no_retry_after_output_or_for_rejections(world, monkeypatch, failure):
    setup_models(world)
    await session(world)
    backup = AsyncMock()
    monkeypatch.setattr(world.manager.get_client("standard"), "chat", backup)
    world.replies.append(
        {
            "partial": sse({"type": "response.output_text.delta", "delta": "partial"}),
            "policy": httpx.Response(403, json={"detail": "never echo my secret"}),
            "capability": httpx.Response(400, json={"error": {"code": "subscription_sharing_unsupported_capability"}}),
        }[failure]
    )
    with pytest.raises(ProviderError) as error:
        await world.manager.chat_with_fallback([{"role": "user", "content": "hi"}])
    assert not error.value.fallback and "secret" not in str(error.value)
    assert len(world.requests) == 1
    backup.assert_not_awaited()


@pytest.mark.parametrize("mime", ["", "application/octet-stream", "text/plain", "text/event-stream", "Text/Event-Stream"])
async def test_sse_preserves_first_chunk_without_mime_and_requires_terminal(world, mime):
    setup_models(world)
    await session(world)
    terminal = {"type": "response.completed", "response": {"output": [], "status": "completed"}}

    class Split(httpx.AsyncByteStream):
        async def __aiter__(self):
            for block in (b"da", b"ta: ", b'{"type":"response.output_text.delta","delta":"hello"}\n\n',
                          b"data: " + json.dumps(terminal).encode() + b"\n\n"):
                yield block

    world.replies.append(httpx.Response(200, stream=Split(), headers={"content-type": mime} if mime else {}))
    result = await world.manager.chat_with_fallback([{"role": "user", "content": "hi"}], stream=True)
    assert result.content == "hello" and len(world.requests) == 1
    assert result.route["provider_id"] == "plan"


@pytest.mark.parametrize("reply", [
    httpx.Response(200, content=b"<html>secret-secret</html>"),
    httpx.Response(200, content=b""),
    httpx.Response(200, content=b"data: not-json\n\n"),
    httpx.Response(200, json={"object": "response", "status": "in_progress", "output": []}),
    httpx.Response(200, json={"type": "response.completed", "response": {"status": "completed"}}),
    httpx.Response(403, json={"error": {"code": "subscription_sharing_usage_limit_exceeded"}}),
    httpx.Response(429, json={"error": {"code": "chatpass_v2_scope_not_authorized"}}),
])
async def test_untrusted_body_or_denied_permission_never_causes_spend(world, monkeypatch, reply):
    setup_models(world)
    await session(world)
    backup = AsyncMock()
    monkeypatch.setattr(world.manager.get_client("standard"), "chat", backup)
    world.replies.append(reply)
    with pytest.raises(ProviderError) as error:
        await world.manager.chat_with_fallback([{"role": "user", "content": "hi"}])
    assert not error.value.fallback and "secret" not in str(error.value)
    assert len(world.requests) == 1 and not world.driver.status()["paused"]
    assert world.manager.route_history.recent()[0]["reason"] in {"auth", "protocol"}
    backup.assert_not_awaited()


async def test_new_host_uses_its_own_id_and_never_reuses_a_session(world, monkeypatch):
    launched = []
    monkeypatch.setattr(loopback.webbrowser, "open", lambda url: launched.append(url) or True)
    driver = world.driver
    await driver.login()
    first = dict(parse_qsl(urlsplit(launched[-1]).query))
    await driver.cancel()
    await session(world, host=first["ext_agent_host_id"])
    monkeypatch.setattr(vault, "vault_root", lambda: world.path / "second-machine")
    second = get_driver(world.manager.get_provider("plan"))
    assert not second.status()["authorized"]
    await second.login()
    new = dict(parse_qsl(urlsplit(launched[-1]).query))
    assert new["ext_agent_host_id"] != first["ext_agent_host_id"]
    assert new["client_id"] == "dynamic_agent_client"
    assert new["agent_name_hint"] == first["agent_name_hint"]
    assert not {"id_token_hint", "login_hint"} & new.keys()
    await second.cancel()
    assert driver.status()["authorized"] and not second.status()["authorized"]


async def test_account_speed_permissions_follow_latest_visible_catalog_and_are_local(world):
    await session(world)
    mgr = world.manager
    for slug in ("gpt-6.3-astra", "gpt-6.2-sol", "new-model", "legacy", "unlisted", "malformed"):
        assert mgr.add_model("plan", slug, slug)
    world.replies.append(httpx.Response(200, json={"models": [
        {"slug": "gpt-6.3-astra", "visibility": "list", "service_tiers": [], "additional_speed_tiers": ["fast"]},
        {"slug": "gpt-6.2-sol", "visibility": "list", "service_tiers": [{"id": "priority"}, {"id": "unknown"}]},
        {"slug": "new-model", "visibility": "list", "service_tiers": [{"id": "ultrafast"}]},
        {"slug": "legacy", "visibility": "list", "additional_speed_tiers": ["fast"]},
        {"slug": "malformed", "visibility": "list", "service_tiers": [42, {}, None]},
        {"slug": "unlisted", "visibility": "hide", "service_tiers": ["fast"]},
    ]}))
    await world.driver.catalog()
    fresh = LLMManager(mgr.config_path)
    levels = {item["id"]: item.get("speed_levels", []) for item in fresh.get_provider_models("plan")}
    assert levels == {"gpt-6.3-astra": [], "gpt-6.2-sol": ["fast"], "new-model": ["ultrafast"],
                      "legacy": ["fast"], "unlisted": [], "malformed": []}
    with pytest.raises(ValueError):
        mgr.update_model("gpt-6.3-astra", reply_speed="fast")
    assert mgr.update_model("new-model", reply_speed="ultrafast")
    cfg = mgr.get_client("new-model").config
    assert SpeedChoice.for_reply(cfg, None)
    world.replies.append(httpx.Response(200, json={"models": [
        {"slug": "gpt-6.3-astra", "visibility": "list"},
        {"slug": "new-model", "visibility": "list", "service_tiers": []},
    ]}))
    await world.driver.catalog()
    assert not SpeedChoice.for_reply(cfg, None)
    assert SpeedChoice.for_reply(mgr.get_client("gpt-6.3-astra").config, "fast")
    assert "speed_catalog" not in Path(mgr.config_path).read_text(encoding="utf-8")
    assert "speed_catalog" not in world.driver.status()
    assert "speed_catalog" not in openai_oauth._signed_out(world.driver.vault.read())


async def test_logout_during_catalog_request_cannot_restore_old_session_or_capabilities(world):
    await session(world)

    def sign_out(request):
        world.driver.vault.save({"host": "host"})
        return httpx.Response(200, json={"models": [{"slug": "gpt-6.2-sol", "visibility": "list"}]})

    world.replies.append(sign_out)
    with pytest.raises(ProviderError, match="授权已变化"):
        await world.driver.catalog()
    assert world.driver.vault.read() == {"host": "host"}
