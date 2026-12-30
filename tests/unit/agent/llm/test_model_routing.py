"""路由、配置写入、候选失效与旧版调用兼容性。所有凭据和配置仅存在于临时目录。"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agent.llm import llm_manager, model_execution
from agent.llm.config import ModelType
from agent.llm.llm_manager import LLMManager
from agent.llm.model_api import ModelAPI
from agent.llm.providers import ProviderError, get_driver, vault
from agent.llm.providers.openai_oauth import PLAN
from agent.llm.reply_reasoning import ReplyPreference
from agent.llm.routing_policy import ProviderRule, PurposeRule, RoutingPolicy
from agent.llm.types import ChatResult, ChatStreamDelta, UsageInfo
from agent.memory.cognee.config import CogneeChatModelConfig
from agent.memory.cognee.llm_bridge import CogneeConfigError, chat_mode_options, resolve_chat_llm_config
from agent.mind.llm_invoker import ModelInvoker
from agent.mind.model_route import ModelRequest, execution_client, reply_model, task_model
from agent.runtime import singleton
from core.activity import activity_owner
from core.conversation_scope import bind_scope, reset_scope

MESSAGES = [{"role": "user", "content": "hello"}]


@pytest.fixture
async def manager(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(vault, "vault_root", lambda: tmp_path / "sessions")
    monkeypatch.setattr(singleton, "get_runtime", lambda: None)
    monkeypatch.setattr(llm_manager, "fallback_enabled", lambda _: True)
    monkeypatch.setattr(model_execution, "fallback_enabled", lambda _: True)
    mgr = LLMManager(str(tmp_path / "models.json"))
    mgr.add_provider("normal")
    mgr.add_model("normal", "base", "custom", supports_vision=True)
    mgr.add_provider("plan", api_type="chatgpt_plan")
    mgr.add_model("plan", "plan/chat", "demo", supports_vision=True)
    mgr.update_model("plan/chat", enabled=True)
    mgr.update_provider("plan", account_enabled=True)
    mgr.set_default("plan/chat")
    driver = get_driver(mgr.get_provider("plan"))
    async with driver.vault.lock():
        driver.vault.save(dict(scope=PLAN, expires=time.time() + 900, access_token="test", refresh_token="mock"))
    yield mgr
    await mgr.close()


async def test_reenable_keeps_elected_default_across_entry_points(manager, monkeypatch):
    runtime = SimpleNamespace(llm=manager.get_default(), llm_manager=manager)
    manager.update_provider("plan", account_enabled=False)
    assert execution_client(runtime).config.name == "base"
    manager.update_provider("plan", account_enabled=True)
    for mgr in (manager, LLMManager(manager.config_path)):
        assert mgr.get_default().config.name == "base"
        assert mgr.get_chat_client() is mgr.get_default()
        assert ModelAPI(mgr).list_models("chat") == ["base", "plan/chat"]
        for name in ("base", "plan/chat"):
            monkeypatch.setattr(mgr.get_client(name), "chat", AsyncMock(return_value=ChatResult(content="ok", model=name)))
        assert (await ModelAPI(mgr).chat(MESSAGES)).model == "base"
        assert (await ModelAPI(mgr).chat(MESSAGES, model_id="plan/chat")).model == "plan/chat"


async def test_custom_provider_switch_keeps_credentials_model_flags_and_relative_order(manager, monkeypatch):
    monkeypatch.setenv("TEST_ROUTING_KEY", "private-value")
    manager.update_provider("normal", api_key="${TEST_ROUTING_KEY}", base_url="https://example.invalid/v1")
    manager.add_model("normal", "kept-off", "custom-2", enabled=False)
    manager.set_default("base")
    manager.update_provider("normal", provider_enabled=False)
    saved = LLMManager(manager.config_path)
    assert saved.get_provider("normal").api_key == "private-value"
    assert "private-value" not in Path(manager.config_path).read_text(encoding="utf-8")
    assert saved.get_enabled_client("base") is None
    assert saved.get_default().config.name == "plan/chat"
    assert saved.get_provider_models("normal")[0]["enabled"]
    assert not saved.get_provider_models("normal")[1]["enabled"]
    saved.update_provider("normal", provider_enabled=True)
    assert manager.reload_from_disk()["ok"]
    assert manager.get_enabled_client("base")
    assert not manager.get_enabled_client("kept-off")
    assert manager.get_default().config.name == "plan/chat"
    assert "private-value" not in Path(manager.config_path).read_text(encoding="utf-8")
    with pytest.raises(ValueError):
        manager.update_provider("plan", provider_enabled=True)


@pytest.mark.parametrize("change", ["model", "provider", "remove", "capability"])
async def test_waiting_chain_skips_invalidated_standby(manager, monkeypatch, change):
    first, second = ("base", "plan/chat") if change == "provider" else ("plan/chat", "base")
    manager.add_model("normal", "last", "last")
    manager.set_type_priority("chat", [first, second, "last"])
    started, resume = asyncio.Event(), asyncio.Event()

    async def attempt(*args, **kwargs):
        started.set()
        await resume.wait()
        raise ProviderError("offline", fallback=True)

    standby = AsyncMock(return_value=ChatResult(content="ok", model="stale"))
    monkeypatch.setattr(manager.get_client(first), "chat", attempt)
    monkeypatch.setattr(manager.get_client(second), "chat", standby)
    monkeypatch.setattr(manager.get_client("last"), "chat", AsyncMock(return_value=ChatResult(content="ok", model="last")))
    task = asyncio.create_task(manager.chat_with_fallback(MESSAGES, tools=[{}], record_usage=False, max_retries=0))
    await asyncio.wait_for(started.wait(), 2)
    if change == "provider":
        manager.update_provider("plan", account_enabled=False)
    elif change == "model":
        manager.update_model(second, enabled=False)
    elif change == "remove":
        manager.remove_model(second)
        manager.add_model("normal", second)
    else:
        manager.update_model(second, supports_tools=False)
    resume.set()
    assert (await task).model == "last"
    standby.assert_not_awaited()


async def test_retry_rechecks_model_after_backoff(manager, monkeypatch):
    primary = AsyncMock(side_effect=[TimeoutError("timed out"), ChatResult(content="ok", model="stale")])
    monkeypatch.setattr(manager.get_default(), "chat", primary)
    monkeypatch.setattr(manager.get_client("base"), "chat", AsyncMock(return_value=ChatResult(content="ok", model="base")))

    async def disable(delay):
        manager.update_model("plan/chat", enabled=False)

    monkeypatch.setattr(llm_manager.asyncio, "sleep", disable)
    assert (await manager.chat_with_fallback(MESSAGES, record_usage=False)).model == "base"
    primary.assert_awaited_once()


@pytest.mark.parametrize("source", ["https://example.invalid/a.jpg", "data:image/png;base64,YmFk"])
async def test_image_rejection_keeps_other_routes_unless_bytes_are_corrupt(manager, monkeypatch, source):
    request = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": source}}]}]
    primary = _respond(manager, monkeypatch, "plan/chat")
    primary.side_effect = RuntimeError("图片输入格式/解析错误")
    standby = _respond(manager, monkeypatch, "base")
    if source.startswith("data:"):
        with pytest.raises(RuntimeError, match="图片"):
            await manager.chat_with_fallback(request, record_usage=False)
        standby.assert_not_awaited()
    else:
        assert (await manager.chat_with_fallback(request, record_usage=False)).route["model_id"] == "base"
        standby.assert_awaited_once()
        assert source in str(standby.await_args)
    primary.assert_awaited_once()


async def test_media_chain_rechecks_state(manager):
    for name in ("first", "second", "last"):
        manager.add_model("normal", name, name, model_types=["tts"])
    calls = []

    async def invoke(client):
        calls.append(client.config.name)
        if len(calls) == 1:
            manager.update_model("second", enabled=False)
            raise TimeoutError
        return "ok"

    result = await model_execution.execute_candidates(manager, ModelType.TTS, invoke)
    assert result.model_id == "last"
    assert calls == ["first", "last"]


async def test_cognee_excludes_non_exportable_credentials(manager):
    for enabled in (True, False):
        manager.update_provider("plan", account_enabled=enabled)
        assert set(chat_mode_options(manager)["model"]) == {"base"}
        with pytest.raises(CogneeConfigError):
            resolve_chat_llm_config(CogneeChatModelConfig(source="model", model_id="plan/chat"), manager)


async def test_pause_is_visible_and_not_a_dispatch_or_a_config_edit(manager, monkeypatch):
    primary = manager.get_default()
    driver = get_driver(primary.config)
    await driver.pause(None)
    attempt = AsyncMock(return_value=ChatResult(content="ok", model="stale"))
    monkeypatch.setattr(primary, "chat", attempt)
    monkeypatch.setattr(manager.get_client("base"), "chat", AsyncMock(return_value=ChatResult(content="ok", model="base")))
    row = manager.get_type_priorities()["chat"][0]
    assert row["enabled"] and row["is_default"] and row["availability"] == "paused"
    assert (await ModelAPI(manager).chat(MESSAGES)).model == "base"
    with pytest.raises(ProviderError, match="暂停"):
        await ModelAPI(manager).chat(MESSAGES, model_id="plan/chat")
    attempt.assert_not_awaited()
    await driver.resume()
    assert manager.get_type_priorities()["chat"][0]["availability"] == "ready"
    assert manager.get_default() is primary


@pytest.mark.parametrize("operation", ["model", "provider"])
async def test_delete_does_not_mutate_live_state_on_disk_failure(manager, monkeypatch, operation):
    snapshot = Path(manager.config_path).read_bytes()
    backup = manager.get_client("base")
    monkeypatch.setattr(manager, "_write_config", Mock(side_effect=OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        manager.remove_provider("normal") if operation == "provider" else manager.remove_model("base")
    assert Path(manager.config_path).read_bytes() == snapshot
    assert manager.get_provider("normal")
    assert manager.get_enabled_client("base") is backup
    assert backup in manager.get_fallback_clients()


def _respond(manager, monkeypatch, mid: str):
    answer = AsyncMock(return_value=ChatResult(
        content="sensitive response", model="alias", usage=UsageInfo(prompt_tokens=90, completion_tokens=12),
    ))
    monkeypatch.setattr(manager.get_client(mid), "chat", answer)
    return answer


async def test_policy_merges_usage_sources_and_holds_spending_boundary(manager, monkeypatch):
    manager.add_provider("local", api_type="ollama")
    manager.add_model("local", "local/model", "ollama-chat")
    manager.update_routing(RoutingPolicy(
        allow_metered_fallback=False, providers={"local": ProviderRule(billing="local")},
    ))
    plan = manager.get_client("plan/chat")
    await get_driver(plan.config).pause(None)
    paid = _respond(manager, monkeypatch, "base")
    local = _respond(manager, monkeypatch, "local/model")
    result = await manager.chat_with_fallback(MESSAGES, purpose="reply", record_usage=False)
    assert result.route["requested"] == "plan/chat"
    assert result.route["model_id"] == "local/model" and result.route["billing"] == "local"
    assert result.route["fallback"]
    paid.assert_not_awaited()
    local.assert_awaited_once()
    row, = manager.route_history.recent()
    assert [step["reason"] for step in row["steps"]] == ["quota_paused", "metered_blocked", ""]
    assert row["input_tokens"] == 90 and row["output_tokens"] == 12
    assert "sensitive response" not in str(row) and "hello" not in str(row)
    assert manager.get_default() is plan
    # 用户直接选中的按量模型仍可用。
    assert (await ModelAPI(manager).chat(MESSAGES, model_id="base")).route["model_id"] == "base"


async def test_background_and_incoming_fallback_guards_are_independent(manager, monkeypatch):
    policy = RoutingPolicy(providers={
        "plan": ProviderRule(allow_background=False), "normal": ProviderRule(accept_fallback=False),
    })
    manager.update_routing(policy)
    top = _respond(manager, monkeypatch, "plan/chat")
    other = _respond(manager, monkeypatch, "base")
    with pytest.raises(ProviderError, match="后台"):
        await manager.chat_with_fallback(MESSAGES, purpose="memory_light_model/secret", record_usage=False)
    top.assert_not_awaited()
    other.assert_not_awaited()
    recent = manager.route_history.recent()
    assert recent[0]["purpose"] == "memory" and "secret" not in str(recent)
    assert [step["reason"] for step in recent[0]["steps"]] == ["background_blocked", "fallback_blocked"]
    assert (await ModelAPI(manager).chat(MESSAGES)).route["provider_id"] == "plan"
    assert (await ModelAPI(manager).chat(MESSAGES, model_id="base")).route["provider_id"] == "normal"


async def test_policy_forms_closed_pool_and_survives_model_crud(manager, monkeypatch):
    policy = RoutingPolicy(purposes={
        "sdk": PurposeRule(models=("base",), include_remaining=False, effort="high"),
        "reply": PurposeRule(models=("base",), enabled=False),
    })
    manager.update_routing(policy)
    manager.reload_from_disk()
    top = _respond(manager, monkeypatch, "plan/chat")
    other = _respond(manager, monkeypatch, "base")
    assert (await ModelAPI(manager).chat(MESSAGES)).route["model_id"] == "base"
    assert other.await_args.kwargs["options"]["reasoning_effort"] == "high"
    assert (await ModelAPI(manager).chat(MESSAGES, options={"reasoning_effort": "low"})).route["model_id"] == "base"
    assert other.await_args.kwargs["options"]["reasoning_effort"] == "low"
    other.side_effect = RuntimeError("user text must never be logged here")
    with pytest.raises(RuntimeError, match="user text"):
        await ModelAPI(manager).chat(MESSAGES, max_retries=0)
    assert "user text" not in str(manager.route_history.recent())
    top.assert_not_awaited()
    assert (await manager.chat_with_fallback(MESSAGES, purpose="reply")).route["model_id"] == "plan/chat"
    assert manager.rename_model("base", "new")
    restored = LLMManager(manager.config_path)
    assert restored.router.policy.rule("sdk").models == ("new",)
    assert manager.remove_model("new")
    assert manager.router.policy.rule("sdk").models == ()
    with pytest.raises(ProviderError, match="专用候选"):
        await ModelAPI(manager).chat(MESSAGES)
    assert (await ModelAPI(manager).chat(MESSAGES, model_id="plan/chat")).route["model_id"] == "plan/chat"


async def test_policy_can_tighten_while_primary_is_pending(manager, monkeypatch):
    async def fail(*args, **kwargs):
        manager.update_routing(RoutingPolicy(allow_metered_fallback=False))
        raise ProviderError("over capacity", fallback=True)
    monkeypatch.setattr(manager.get_default(), "chat", fail)
    standby = _respond(manager, monkeypatch, "base")
    with pytest.raises(ProviderError, match="over capacity"):
        await manager.chat_with_fallback(MESSAGES, record_usage=False)
    standby.assert_not_awaited()
    assert manager.route_history.recent()[0]["steps"][-1]["reason"] == "metered_blocked"


@pytest.mark.parametrize("stream", [False, True])
async def test_scoped_model_choice_and_actual_route_are_isolated(manager, monkeypatch, stream):
    manager.update_routing(RoutingPolicy(purposes={
        "reply": PurposeRule(models=("base",)), "task": PurposeRule(models=("base",), effort="low"),
    }))
    runtime = SimpleNamespace(llm=manager.get_default(), llm_manager=manager,
                              config=SimpleNamespace(llm_timeout=5, llm_max_retries=0, log_ai_output=False))
    invoker = ModelInvoker(runtime)
    calls = []

    def stub(client):
        async def chat(messages, **kwargs):
            calls.append((client.config.name, kwargs["options"]))
            return ChatResult(content="ok", model="alias")

        async def chunks(messages, **kwargs):
            await chat(messages, **kwargs)
            yield ChatStreamDelta(content="ok")

        monkeypatch.setattr(client, "chat", chat)
        monkeypatch.setattr(client, "chat_stream", chunks)
    stub(manager.get_client("base"))
    stub(manager.get_client("plan/chat"))

    async def send(scope, use_model):
        pref = ReplyPreference(model_id="plan/chat", effort="inherit", use_model=use_model)
        token = bind_scope(scope)
        try:
            with reply_model(runtime, scope, pref) as selected:
                await asyncio.sleep(0)
                assert selected is execution_client(runtime)
                result = await invoker.invoke(MESSAGES.copy(), None, stream=stream)
                assert result.model in ("alias", "demo", "custom")
                return result.route["model_id"]
        finally:
            reset_scope(token)

    assert await asyncio.gather(send("one", True), send("two", False)) == ["plan/chat", "base"]
    assert all(options is None for _, options in calls)
    assert len(manager.route_history.recent()) == 2
    assert execution_client(runtime) is manager.get_default()
    token = bind_scope("task")
    try:
        with activity_owner(kind="task", label="private"), task_model("task", {}):
            request = ModelRequest.resolve(runtime, {}, None, "reflect")
            assert request.client.config.name == "base" and request.options == {"reasoning_effort": "low"}
            request = ModelRequest.resolve(runtime, {}, {"_model_id": "plan/chat", "reasoning_effort": "high"}, "reflect")
            assert request.client.config.name == "plan/chat" and request.options == {"reasoning_effort": "high"}
    finally:
        reset_scope(token)


async def test_stream_recovery_records_one_route_and_blocks_metered_fallback(manager, monkeypatch):
    runtime = SimpleNamespace(llm=manager.get_default(), llm_manager=manager,
                              config=SimpleNamespace(llm_timeout=5, llm_max_retries=0, log_ai_output=False))
    await get_driver(runtime.llm.config).pause(None)
    standby = _respond(manager, monkeypatch, "base")
    manager.update_routing(RoutingPolicy(allow_metered_fallback=False))
    invoker = ModelInvoker(runtime)
    with pytest.raises(ProviderError, match="暂停"):
        await invoker.invoke(MESSAGES.copy(), None, stream=True)
    standby.assert_not_awaited()
    manager.update_routing(RoutingPolicy())
    result = await invoker.invoke(MESSAGES.copy(), None, stream=True)
    assert result.route["model_id"] == "base" and result.route["fallback"]
    assert len(manager.route_history.recent()) == 2
    assert [step["reason"] for step in manager.route_history.recent()[0]["steps"]] == ["quota_paused", ""]
    standby.assert_awaited_once()


@pytest.mark.parametrize("trigger, expected", [
    ("scheduled", "heartbeat"), ("heartbeat", "heartbeat"), ("idle", "heartbeat"),
    ("manual", "task"), ("event", "task"),
])
async def test_scheduled_tasks_have_separate_rules(manager, trigger, expected):
    runtime = SimpleNamespace(llm=manager.get_default(), llm_manager=manager)
    manager.update_routing(RoutingPolicy(purposes={"heartbeat": PurposeRule(models=("base",))}))
    with activity_owner(kind="task", label="test", trigger=trigger), task_model("", {}):
        request = ModelRequest.resolve(runtime, {}, None, purpose="reflect")
        assert request.route_key == expected
        assert request.client.config.name == ("base" if expected == "heartbeat" else "plan/chat")


async def test_first_model_and_replacement_follow_the_owning_runtime(tmp_path, monkeypatch):
    manager = LLMManager(str(tmp_path / "fresh.json"))
    runtime = SimpleNamespace(llm=manager.get_default(), llm_manager=manager)
    monkeypatch.setattr(singleton, "get_runtime", lambda: runtime)
    assert runtime.llm.config.name == "_empty"
    manager.add_provider("base")
    manager.add_model("base", "first", "first")
    old = manager.get_default()
    assert runtime.llm is old
    other = LLMManager(str(tmp_path / "unrelated.json"))
    other.add_provider("other")
    other.add_model("other", "unrelated", "unrelated")
    assert runtime.llm is old
    changed = manager.create_model("base", "first", "changed")
    assert runtime.llm is changed and not old.config.active
    assert execution_client(runtime) is changed
    await manager.close()
    await other.close()


async def test_reply_override_cannot_pick_a_non_tool_or_media_only_model(manager):
    runtime = SimpleNamespace(llm=manager.get_default(), llm_manager=manager)
    manager.add_model("normal", "media", "media", model_types=["tts"])
    manager.add_model("normal", "plain", "plain", supports_tools=False)
    for mid in ("media", "plain"):
        assert execution_client(runtime, mid, purpose="reply") is runtime.llm


def test_route_projection_only_exposes_connection_and_selection():
    from core.stream_events import public_model_route

    safe = {"model_id": "p/model", "provider_id": "p", "requested": "base", "billing": "local", "fallback": True}
    assert public_model_route({**safe, "email": "private", "api_key": "private", "input": "private"}) == {"route": safe}
    assert public_model_route({"error": "private"}) == {}


async def test_invalid_spending_rule_stops_calls_preserves_file_and_allows_repair(manager):
    import json

    path = Path(manager.config_path)
    valid = path.read_text(encoding="utf-8")
    bad = json.loads(valid)
    bad["routing"] = {"allow_metered_fallback": "definitely_not_a_bool"}
    raw = json.dumps(bad)
    path.write_text(raw, encoding="utf-8")
    original = manager.get_default()
    assert not manager.reload_from_disk()["ok"] and manager.get_default() is original
    restarted = LLMManager(str(path))
    assert restarted.get_default().config.name == "_empty"
    assert not restarted.save_config()
    assert path.read_text(encoding="utf-8") == raw
    path.write_text(valid, encoding="utf-8")
    assert restarted.reload_from_disk()["ok"]
    assert restarted.save_config()
    assert restarted.get_default().config.name == original.config.name
    await restarted.close()
