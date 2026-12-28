"""通过实际工具注册表验证回复控制、供应商和路由。凭据与配置均隔离在临时目录。"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from core.conversation_scope import bind_scope, reset_scope
from core.entity import EntityRegistry
from entities.model_control import tools as _tools  # noqa: F401


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    from agent.llm.llm_manager import LLMManager
    from agent.llm.providers import vault
    from agent.mind.reply_reasoning import ReplyReasoning
    from agent.runtime import singleton

    monkeypatch.setattr(vault, "vault_root", lambda: tmp_path / "secure")
    mgr = LLMManager(str(tmp_path / "models.json"))
    mgr.add_provider("api", base_url="https://api.openai.com/v1", api_key="fixture-secret-key")
    mgr.add_model("api", "default", "gpt-6.3-astra", supports_tools=True, supports_reasoning=True,
                  thinking={"param": "reasoning_effort", "map": {"low": "low", "high": "high"}})
    mgr.add_provider("local", api_type="ollama")
    mgr.add_model("local", "other", "gpt-6.3-astra", supports_tools=True)
    monkeypatch.setattr("agent.llm.get_llm_manager", lambda: mgr)
    runtime = SimpleNamespace(llm=mgr.get_default(), llm_manager=mgr)
    pending = SimpleNamespace(reply_reasoning=None)
    runtime.mind = SimpleNamespace(
        models=runtime, model_invoker=SimpleNamespace(session_params={}),
        reply_reasoning=ReplyReasoning(SimpleNamespace(get_pending_signal=lambda scope: pending)),
    )
    runtime.pending = pending
    monkeypatch.setattr(singleton, "require_runtime", lambda: runtime)
    monkeypatch.setattr(singleton, "get_runtime", lambda: runtime)
    return runtime


async def call(name: str, **data: Any) -> dict[str, Any]:
    raw = await EntityRegistry.execute_tool(name, json.dumps(data))
    for secret in ("fixture-secret-key", "private@example.test", "temporary-bearer", "private-host"):
        assert secret not in raw
    return json.loads(raw)


def test_tool_schema_and_approval_metadata() -> None:
    schema = {entry["function"]["name"]: entry["function"]["parameters"]
              for entry in EntityRegistry.get_tool_schemas_by_group("model_control")}
    assert set(schema["set_reply_preference"]["properties"]) >= {"model_id", "effort", "speed", "follow_routing"}
    assert "scope" not in schema["set_reply_preference"]["properties"]
    assert "api_key" not in schema["provider_action"]["properties"]
    assert "list_provider_models" in schema and "get_model_routing" in schema
    assert schema["update_model_routing"]["properties"]["changes"]["type"] == "object"
    for name in ("provider_action", "update_model_routing", "probe_model_efforts", "patch_model_config"):
        tool = EntityRegistry.get(name)
        assert tool and tool.meta["risk"] == "CRITICAL"


async def test_ai_reads_and_updates_model_through_the_same_contract(env: SimpleNamespace) -> None:
    from agent.llm.llm_manager import LLMManager

    models = (await call("list_models"))["priorities"]["chat"]
    assert models[0]["speed_levels"] == ["fast"] and not models[1].get("speed_levels")
    info = await call("list_models", model_name="default")
    assert info["reasoning_levels"] == ["low", "high"] and info["availability"] == "ready"
    assert info["config"]["reply_speed"] == "standard"
    for field, value in (("reply_speed", "fast"), ("speed_fallback", "true"), ("reply_reasoning_auto", "true"),
                         ("reply_reasoning_auto_rounds", "3"), ("reasoning_effort", "high")):
        result = await call("update_model_config", model_name="default", field=field, value=value)
        assert result.get("ok"), result
    old = Path(env.llm_manager.config_path).read_bytes()
    for name, field, value in (("other", "reply_speed", "fast"), ("other", "speed_fallback", "true"),
                               ("default", "speed_modes", '["fast"]'), ("default", "reply_speed", "ultrafast"),
                               ("default", "reasoning_effort", "max"), ("default", "reply_reasoning_auto_rounds", "0"),
                               ("default", "thinking", '{"param":"unsupported"}')):
        assert "error" in await call("update_model_config", model_name=name, field=field, value=value)
    assert Path(env.llm_manager.config_path).read_bytes() == old
    mgr = LLMManager(env.llm_manager.config_path)
    client = mgr.get_client("default")
    assert client and client.config.reply_speed == "fast" and client.config.speed_fallback
    assert client.config.reply_reasoning_auto and client.config.reply_reasoning_auto_rounds == 3
    assert client.config.reasoning_effort == "high"
    assert (await call("provider_action", provider_id="api", action="disable"))["active"] is False
    assert env.llm_manager.default_name == "other"
    assert (await call("provider_action", provider_id="api", action="enable"))["active"] is True
    assert env.llm_manager.default_name == "other"


async def test_atomic_patch_validates_together_and_never_echoes_private_fields(env: SimpleNamespace) -> None:
    mgr = env.llm_manager
    mgr.add_provider("gateway", base_url="https://gateway.invalid/v1")
    mgr.add_model("gateway", "custom", "model", extra_headers={"X-Custom": "fixture-secret-key"},
                  extra_body={"nested": {"token": "temporary-bearer"}}, request_params={"seed": 3})
    details = await call("list_models", model_name="custom")
    assert details["config"]["extra_headers"] == {"X-Custom": "****"}
    initial = details["config_revision"]
    before = Path(mgr.config_path).read_bytes()

    async def apply(changes: dict[str, Any], version: str = initial) -> dict[str, Any]:
        return await call("patch_model_config", model_name="custom", expected_revision=version, changes=changes)

    for invalid in ({"temperature": 3}, {"top_p": None, "unknown": True}, {"base_url": "private-host"},
                    {"extra_headers": {"X-Secret": "****"}}, {"request_params": {"api_key": "fixture-secret-key"}},
                    {"reply_speed": "fast"}, {"enabled": None}, {"config_revision": initial}):
        assert "error" in await apply({"timeout": 19, **invalid})
    assert Path(mgr.config_path).read_bytes() == before
    ok = await apply({"temperature": 0, "speed_modes": ["fast"], "reply_speed": "fast",
                      "speed_fallback": True, "extra_body": {"response": "json"}})
    assert ok.get("ok") and ok["config_revision"] != initial
    assert "error" in await apply({"enabled": False})
    cfg = mgr.get_client("custom").config
    assert cfg.speed_fallback and cfg.reply_speed == "fast" and cfg.temperature == 0 and cfg.enabled
    assert cfg.extra_headers == {"X-Custom": "fixture-secret-key"} and cfg.request_params == {"seed": 3}
    assert (await apply({"temperature": None}, ok["config_revision"]))["ok"] and cfg.temperature is None


async def test_current_reply_controls_apply_to_next_call_with_no_global_leak(env: SimpleNamespace) -> None:
    from agent.mind.model_route import ModelRequest, execution_client, reply_model, task_model

    controls = env.mind.reply_reasoning
    before = Path(env.llm_manager.config_path).read_bytes()
    token = bind_scope("one")
    try:
        with reply_model(env, "one", None) as first, controls.turn("one", first, None):
            result = await call("set_reply_preference", speed="fast", effort="high")
            assert result.get("ok"), result
            assert result["reply"]["speed"] == "fast"
            assert (await call("get_current_model"))["active_reply"]["effort"] == "high"
            options = controls.options("one", first, 2, None)
            assert options and options["_reply_effort"].effort == "high" and options["_reply_speed"].level == "fast"
            assert "error" in await call("set_reply_preference", model_id="other", speed="fast")
            assert "error" in await call("set_reply_preference", model_id="other", follow_routing=True)
            assert "error" in await call("set_reply_preference", scope="two", speed="fast")
            assert execution_client(env) is first
            with task_model("one", {}, purpose="delegation"):
                assert "error" in await call("set_reply_preference", model_id="other")
            changed = await asyncio.create_task(call("set_reply_preference", model_id="other"))
            assert changed["reply"]["pinned"] and changed["reply"]["speed"] == "inherit"
            target = ModelRequest.resolve(env, {}, None).client
            assert target is env.llm_manager.get_client("other") and controls.options("one", target, 3, None) is None
            assert env.pending.reply_reasoning is None
            assert env.llm is first and env.llm_manager.default_name == "default"
            other = bind_scope("two")
            try:
                with reply_model(env, "two", None) as second, controls.turn("two", second, None):
                    assert second is first and controls.options("two", second, 2, None) is None
            finally:
                reset_scope(other)
            assert execution_client(env) is target
            assert not (await call("set_reply_preference", follow_routing=True))["reply"]["pinned"]
            assert execution_client(env) is first
        assert "error" in await call("set_reply_preference", speed="fast")
        assert (await call("set_reply_preference"))["active"] is False
    finally:
        reset_scope(token)
    assert Path(env.llm_manager.config_path).read_bytes() == before


async def test_route_patch_keeps_cost_rules_and_rejects_stale_write(env: SimpleNamespace) -> None:
    from agent.llm.llm_manager import LLMManager

    snapshot = await call("get_model_routing")
    assert snapshot["history"] == []
    one = await call("update_model_routing", revision=snapshot["revision"], changes={
        "allow_metered_fallback": False, "providers": {"api": {"allow_background": False}},
        "purposes": {"reply": {"models": ["other"], "include_remaining": False}},
    })
    assert one.get("ok"), one
    assert "error" in await call("update_model_routing", revision=snapshot["revision"],
                                 changes={"allow_metered_fallback": True})
    for bad in ({"providers": None}, {"purposes": {"reply": {"models": ["missing"]}}},
                {"providers": {"missing": {}}}, {"purposes": {"typo": {}}}, {"allow_metered_fallback": 1}):
        assert "error" in await call("update_model_routing", revision=one["revision"], changes=bad)
    two = await call("update_model_routing", revision=one["revision"], changes={
        "purposes": {"reply": {"effort": "low"}}, "providers": {"api": {"accept_fallback": False}},
    })
    assert not two["policy"]["allow_metered_fallback"]
    assert not two["policy"]["providers"]["api"]["allow_background"]
    assert not two["policy"]["purposes"]["reply"]["include_remaining"]
    assert two["policy"]["purposes"]["reply"]["models"] == ["other"]
    loaded = LLMManager(env.llm_manager.config_path)
    assert loaded.routing_settings()["policy"] == two["policy"]
    trace = env.llm_manager.route_history.begin("reply")
    trace.attempt(env.llm, loaded.router.policy)
    trace.builtin = {"builtin_tools": ["web_search"], "builtin_fallback": "empty", "intermediate_tokens": 15}
    trace.complete()
    recent = (await call("get_model_routing", history_limit=1))["history"][0]
    assert recent["model_id"] == "default" and recent["builtin_fallback"] == "empty"
    assert recent["steps"][0]["intermediate_tokens"] == 15
    assert "error" in await call("get_model_routing", history_limit=11)


async def test_account_lifecycle_with_local_approval_and_no_token_exposure(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent.llm.providers import get_driver
    from agent.llm.providers.chatgpt import ChatGPT
    from agent.llm.providers.openai_oauth import PLAN

    login = AsyncMock()
    monkeypatch.setattr(ChatGPT, "login", login)
    catalog = AsyncMock(return_value=[{"id": "gpt-6.3-astra", "settings": {"supports_reasoning": True}}])
    monkeypatch.setattr(ChatGPT, "catalog", catalog)
    definitions = (await call("list_provider_models"))["api_types"]
    assert any(entry["value"] == "chatgpt_plan" and entry["auth"] == "account" for entry in definitions)
    assert (await call("add_provider", provider_id="p", api_type="chatgpt_plan"))["provider"]["active"] is False
    denied = await call("provider_action", provider_id="p", action="enable")
    assert "error" in denied and "登录" in str(denied)
    assert (await call("provider_action", provider_id="p", action="login"))["ok"]
    login.assert_awaited_once()
    driver = get_driver(env.llm_manager.get_provider("p"))
    assert isinstance(driver, ChatGPT)
    async with driver.vault.lock():
        driver.vault.save({"host": "private-host", "access_token": "temporary-bearer", "email": "private@example.test",
                           "scope": PLAN, "expires": time.time() + 600, "paused": True})
    status = await call("provider_action", provider_id="p", action="status")
    assert status["account"]["authorized"] and status["account"]["paused"] and not status["active"]
    assert not (await call("provider_action", provider_id="p", action="resume"))["account"]["paused"]
    models = await call("list_provider_models", provider_id="p", query="astra")
    assert models["total"] == 1
    assert models["models"][0]["suggested_id"] == "p/gpt-6.3-astra" and not models["models"][0]["already_added"]
    added = await call("add_model", provider_id="p", model_id="chosen", model=models["models"][0]["id"],
                       supports_reasoning=True, thinking={"param": "reasoning_effort", "map": {"high": "high"}})
    assert added.get("ok") and not added["enabled"]
    indexed = (await call("list_provider_models", provider_id="p"))["models"][0]
    assert indexed["already_added"] and indexed["suggested_id"] == "chosen"
    assert (await call("provider_action", provider_id="p", action="enable"))["active"]
    assert (await call("update_model_config", model_name="chosen", field="enabled", value="true"))["ok"]
    info = await call("list_models", model_name="chosen")
    assert info["speed_levels"] == ["fast"] and info["provider"]["builtin_tools"] == ["web_search"]
    for tools in (["web_search"], []):
        changed = await call("update_model_config", model_name="chosen", field="builtin_tools",
                             value=json.dumps(tools), expected_revision=info["config_revision"])
        assert changed["ok"]
        info = await call("list_models", model_name="chosen")
        assert info["config"]["builtin_tools"] == tools and info["speed_levels"] == ["fast"]
    assert "error" in await call("update_model_config", model_name="chosen", field="chat_protocol",
                                 value="chat_completions")
    assert (await call("list_models"))["current_default"] == "default"
    assert (await call("switch_model", model_name="chosen"))["ok"]
    assert (await call("provider_action", provider_id="p", action="disable"))["account"]["authorized"]
    assert not (await call("provider_action", provider_id="p", action="logout"))["account"]["signed_in"]
    assert not (await call("list_models", model_name="chosen")).get("speed_levels")
    assert "access_token" not in driver.vault.read()
    assert (await call("remove_provider", provider_id="p"))["ok"]


async def test_settings_signal_coalesces_thread_writes_and_does_not_publish_on_failure(env: SimpleNamespace) -> None:
    from agent.llm.changes import watch_model_changes

    notified = asyncio.Event()
    snapshots = []

    def changed() -> None:
        snapshots.append(env.llm.config.reply_speed)
        notified.set()

    with watch_model_changes(changed):
        await asyncio.to_thread(env.llm_manager.update_model, "default", reply_speed="fast")
        await asyncio.to_thread(env.llm_manager.update_model, "default", speed_fallback=True)
        await asyncio.wait_for(notified.wait(), timeout=3)
        assert snapshots == ["fast"]
        notified.clear()
        with pytest.raises(ValueError):
            env.llm_manager.update_model("default", reply_speed="ultrafast")
        await asyncio.sleep(0.15)
        assert not notified.is_set()
    env.llm_manager.update_model("default", reply_speed="standard")
    await asyncio.sleep(0.15)
    assert not notified.is_set()


async def test_ai_manages_model_identity_and_display_order_without_reordering_calls(env: SimpleNamespace) -> None:
    mgr = env.llm_manager
    mgr.update_model("default", reply_speed="fast", speed_fallback=True)
    assert (await call("organize_models", action="copy", model_id="default", new_id="copy"))["ok"]
    assert mgr.get_client("copy").config.reply_speed == "standard"
    settings = await call("get_model_routing")
    assert (await call("update_model_routing", revision=settings["revision"],
                       changes={"purposes": {"reply": {"models": ["copy"]}}}))["ok"]
    assert (await call("organize_models", action="rename", model_id="copy", new_id="spare"))["ok"]
    assert (await call("get_model_routing"))["policy"]["purposes"]["reply"]["models"] == ["spare"]
    before = await call("list_models")
    provider = next(row for row in before["providers"] if row["id"] == "api")
    assert provider["model_order"] == ["default", "spare"]
    op = dict(action="order", provider_id="api", expected=provider["model_order"], model_ids=["spare", "default"])
    assert (await call("organize_models", **op))["ok"]
    assert mgr.provider_model_ids("api") == ["spare", "default"]
    assert (await call("list_models"))["priorities"] == before["priorities"]
    assert "error" in await call("organize_models", **{**op, "expected": ["old"], "model_ids": provider["model_order"]})
    assert "error" in await call("organize_models", action="rename", model_id="spare", new_id="default")
    assert not mgr.get_client("copy")


async def test_per_type_fallback_writes_only_declared_settings(env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent.llm import fallback

    writes: dict[str, bool] = {}
    monkeypatch.setattr("agent.config.save_config_value", lambda k, v: writes.update({k: v}))
    monkeypatch.setattr(fallback, "get_config_bool", lambda k, default: writes.get(k, default))
    settings = await call("get_model_routing")
    assert settings["fallback_by_type"]["chat"] is True and "realtime" not in settings["fallback_by_type"]
    assert "error" in await call("set_model_fallback", model_type="other", enabled=True)
    assert "error" in await call("set_model_fallback", model_type="realtime", enabled=True)
    assert (await call("set_model_fallback", model_type="chat", enabled=False))["enabled"] is False
    assert writes == {"model_fallback_chat": False}
    current = await call("get_model_routing")
    assert current["policy"] == settings["policy"] and current["fallback_by_type"]["chat"] is False


async def test_agent_choice_reaches_real_protocol_and_usage_receipt(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx

    from agent.mind.model_route import ModelRequest, reply_model

    sent: list[dict[str, Any]] = []

    def serve(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={
            "id": "chat-agent", "model": "gpt-4o", "created": 1, "object": "chat.completion",
            "service_tier": "fast" if "service_tier" in sent[-1] else "default",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
        })

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(serve))
    manager = env.llm_manager
    manager.add_provider("mock", base_url="https://adapter.invalid/v1", api_key="fixture")
    manager.add_model("mock", "gateway", "gpt-4o", speed_modes=["fast"], supports_reasoning=True,
                      thinking={"param": "reasoning_effort", "map": {"low": "low", "high": "high"}})
    controls = env.mind.reply_reasoning
    client = manager.get_client("gateway")
    token = bind_scope("chat-a")
    try:
        with reply_model(env, "chat-a", None) as initial, controls.turn("chat-a", initial, None):
            for number, mode in enumerate(("fast", "standard"), start=2):
                choice = await call("set_reply_preference", model_id="gateway", effort="high", speed=mode)
                assert choice["reply"]["model_id"] == "gateway"
                request = ModelRequest.resolve(env, {}, None)
                assert request.client is client
                reply = await manager.chat_with_fallback(
                    [{"role": "user", "content": "hi"}], client=request.client, purpose="reply", max_retries=0,
                    options=controls.options("chat-a", request.client, number, request.options), allow_fallback=False,
                )
                assert reply.content == "ok"
                assert sent[-1]["reasoning_effort"] == "high"
                assert "speed_scope" not in sent[-1] and "_reply_speed" not in sent[-1]
                history = (await call("get_model_routing", history_limit=1))["history"][0]
                assert history["model_id"] == "gateway"
                if mode == "fast":
                    assert sent[-1]["service_tier"] == "fast" and history["actual_speed"] == "fast"
                else:
                    assert "service_tier" not in sent[-1] and "actual_speed" not in history
        assert manager.default_name == "default" and client.config.reply_speed == "standard"
        assert len(sent) == 2
    finally:
        reset_scope(token)
        await client.close()
