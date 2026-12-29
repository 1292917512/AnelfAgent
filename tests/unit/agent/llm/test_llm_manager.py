from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import litellm
import pytest

from agent.llm.config import API_TYPE_ANTHROPIC, ModelType
from agent.llm.llm_client import LLMClient, LLMClientConfig, LLMNotConfiguredError
from agent.llm.llm_manager import LLMManager
from agent.llm.request_observation import RequestObservation
from agent.llm.types import ChatResult


def test_media_protocol_inheritance_and_legacy_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "models.json"
    path.write_text(json.dumps({"providers": [{
        "id": "p", "media_protocol": "alpha", "models": [
            {"id": "inherited", "media_protocol": "alpha"}, {"id": "override", "media_protocol": "beta"},
            {"id": "auto", "media_protocol": ""},
        ],
    }]}), encoding="utf-8")
    manager = LLMManager(str(path))
    assert manager.add_model("p", "pinned", model_types=["tts"], media_protocol_override="alpha")
    assert manager.update_provider("p", media_protocol="gamma")
    reloaded = LLMManager(str(path))
    configs = {row["id"]: row for row in reloaded.get_provider_models("p")}
    assert {mid: row["media_protocol"] for mid, row in configs.items()} == {
        "inherited": "gamma", "override": "beta", "auto": "", "pinned": "alpha",
    }
    assert configs["pinned"]["media_protocol_override"] == "alpha"
    assert reloaded.update_model("pinned", media_protocol_override=None)
    assert reloaded.get_provider_models("p")[-1]["media_protocol"] == "gamma"


def _client(name: str, *, timeout: float = 60.0) -> LLMClient:
    return LLMClient(LLMClientConfig(
        name=name,
        model=f"{name}-model",
        provider_id=name,
        timeout=timeout,
    ))


def test_failed_edits_preserve_live_and_saved_configuration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "models.json"
    manager = LLMManager(str(path))
    manager.add_provider("p", media_protocol="original")
    manager.add_model("p", "chat")
    manager.add_model("p", "other")
    original = path.read_bytes()

    def fail(document: dict[str, object]) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(manager, "_write_config", fail)
    with pytest.raises(OSError):
        manager.update_provider("p", media_protocol="changed")
    with pytest.raises(OSError):
        manager.update_model("chat", model_types=["tts"], media_protocol_override="other")
    with pytest.raises(OSError):
        manager.set_default("other")
    with pytest.raises(OSError):
        manager.move_model_priority("chat", "other", -1)
    with pytest.raises(OSError):
        manager.set_type_priority("chat", ["other", "chat"])
    with pytest.raises(OSError):
        manager.set_provider_model_order("p", ["chat", "other"], ["other", "chat"])
    with pytest.raises(OSError):
        manager.copy_model("p", "chat", "new-chat")
    assert [row["id"] for row in manager.get_provider_models("p")] == ["chat", "other"]
    assert manager.get_client("new-chat") is None
    assert manager.get_default().config.name == "chat"
    assert manager.get_default().config.effective_media_protocol == "original"
    assert manager.get_default().config.has_type(ModelType.CHAT)
    assert path.read_bytes() == original


def test_reordering_chat_persists_its_default(tmp_path: Path) -> None:
    path = str(tmp_path / "models.json")
    manager = LLMManager(path)
    manager.add_provider("p")
    manager.add_model("p", "a")
    manager.add_model("p", "b")
    manager.set_type_priority("chat", ["b", "a"])
    assert LLMManager(path).get_default().config.name == "b"
    assert manager.move_model_priority("chat", "a", -1)
    assert LLMManager(path).get_default().config.name == "a"


def test_provider_order_survives_reload_without_changing_routing(tmp_path: Path) -> None:
    path = str(tmp_path / "models.json")
    manager = LLMManager(path)
    manager.add_provider("p")
    manager.add_provider("q")
    for mid in ("a", "b", "c"):
        manager.add_model("p", mid, "shared")
    manager.add_model("q", "other", "shared")
    priorities = manager.get_type_priorities()
    observer = LLMManager(path)
    assert manager.set_provider_model_order("p", ["a", "b", "c"], ["c", "a", "b"])
    assert not manager.set_provider_model_order("p", ["a", "b", "c"], ["b", "c", "a"])
    for invalid in (["a", "b"], ["a", "a", "b"], ["a", "b", "other"]):
        assert not manager.set_provider_model_order("p", ["c", "a", "b"], invalid)
    assert observer.reload_from_disk()["ok"]
    for reader in (manager, observer, LLMManager(path)):
        assert [row["id"] for row in reader.get_provider_models("p")] == ["c", "a", "b"]
        assert [row["id"] for row in reader.get_provider_models("q")] == ["other"]
        assert [c.config.name for c in reader.clients_for_remote_model("shared")] == ["a", "b", "c", "other"]
        assert reader.get_type_priorities() == priorities
        assert reader.get_default().config.name == "a"
    assert manager.rename_model("c", "renamed")
    assert manager.remove_model("a")
    assert manager.add_model("p", "a")
    assert [row["id"] for row in LLMManager(path).get_provider_models("p")] == ["renamed", "b", "a"]


def test_model_copy_preserves_settings_and_secret_references(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "models.json"
    monkeypatch.setenv("HEADER_TEST", "expanded-test-value")
    path.write_text(json.dumps({"providers": [
        {"id": "p", "media_protocol": "alpha", "models": [
            {"id": "first"}, {"id": "org/source", "model": "Remote-Model", "enabled": False, "context_window": 0,
             "media_protocol_override": "", "chat_protocol": "responses", "temperature": 0.0,
             "extra_headers": {"X-Custom": "${HEADER_TEST}"}, "extra_body": {"nested": [1, 2]}}, {"id": "last"},
        ]}, {"id": "q", "models": [{"id": "taken"}]},
    ]}), encoding="utf-8")
    manager = LLMManager(str(path))
    assert not manager.copy_model("p", "org/source", "taken")
    with pytest.raises(KeyError):
        manager.copy_model("q", "org/source", "wrong-provider")
    assert manager.copy_model("p", "org/source", "新配置")
    assert manager.copy_model("p", "新配置", "variant", "Other-Remote")
    for reader in (manager, LLMManager(str(path))):
        rows = reader.get_provider_models("p")
        assert [row["id"] for row in rows] == ["first", "org/source", "新配置", "variant", "last"]
        original = reader.get_client("org/source")
        duplicate = reader.get_client("新配置")
        variant = reader.get_client("variant")
        assert original and duplicate and variant
        assert duplicate.config.to_model_dict() == {**original.config.to_model_dict(), "id": "新配置", "name": "新配置"}
        assert duplicate.config.extra_body["nested"] is not original.config.extra_body["nested"]
        assert duplicate.config.extra_headers == {"X-Custom": "expanded-test-value"}
        assert variant.config.model == "Other-Remote"
    assert "expanded-test-value" not in path.read_text(encoding="utf-8")
    assert manager.update_model("新配置", extra_body={"nested": [9]})
    assert manager.get_provider_models("p")[1]["extra_body"] == {"nested": [1, 2]}
    assert "expanded-test-value" not in path.read_text(encoding="utf-8")


def test_media_only_model_stays_out_of_chat_selection(tmp_path: Path) -> None:
    manager = LLMManager(str(tmp_path / "models.json"))
    manager.add_provider("p")
    manager.add_model("p", "future-model", model_types=["realtime"])
    manager.set_type_priority("chat", ["future-model"])
    assert not manager.set_default("future-model")
    assert manager.get_default().config.name != "future-model"
    manager.update_model("future-model", model_types=["chat"], supports_vision=True)
    assert manager.get_type_priorities()["vision"][0]["id"] == "future-model"
    manager.update_model("future-model", model_types=["tts"])
    assert manager.get_type_priorities().get("vision", []) == []


@pytest.mark.asyncio
async def test_empty_manager_fails_without_retrying_network(tmp_path) -> None:
    manager = LLMManager(str(tmp_path / "llm.json"))
    with pytest.raises(LLMNotConfiguredError):
        await manager.chat_with_fallback(
            [{"role": "user", "content": "hello"}],
            max_retries=3,
            timeout=1,
        )


@pytest.mark.asyncio
async def test_primary_retries_then_succeeds(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = LLMManager(str(tmp_path / "llm.json"))
    primary = _client("primary")
    primary.chat = AsyncMock(side_effect=[
        RuntimeError("temporary"),
        ChatResult(content="ok"),
    ])
    warning = Mock()
    monkeypatch.setattr("agent.llm.llm_manager.warning", warning)
    monkeypatch.setattr(
        "agent.llm.llm_manager.asyncio.sleep",
        AsyncMock(),
    )

    result = await manager.chat_with_fallback(
        [{"role": "user", "content": "hello"}],
        client=primary,
        max_retries=1,
        timeout=10,
        purpose="summarize",
    )

    assert result.content == "ok"
    assert primary.chat.await_count == 2
    assert "用途=summarize" in warning.call_args.args[0]


@pytest.mark.asyncio
async def test_account_token_plan_limit_does_not_retry(
    tmp_path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """账户额度耗尽应直接结束当前候选，不等待无效退避。"""
    manager = LLMManager(str(tmp_path / "llm.json"))
    primary = _client("primary")
    primary.chat = AsyncMock(side_effect=litellm.RateLimitError(
        "Token Plan usage limit reached", model="primary-model", llm_provider="openai",
    ))
    sleep = AsyncMock()
    monkeypatch.setattr("agent.llm.llm_manager.asyncio.sleep", sleep)

    with pytest.raises(litellm.RateLimitError):
        await manager.chat_with_fallback(
            [{"role": "user", "content": "hello"}],
            client=primary,
            max_retries=2,
            timeout=10,
        )

    assert primary.chat.await_count == 1
    sleep.assert_not_awaited()


@pytest.mark.asyncio
async def test_stream_quota_failure_logs_purpose_and_switches_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent.llm.types import ChatStreamDelta

    manager = LLMManager(str(tmp_path / "llm.json"))
    primary, backup = _client("primary"), _client("backup")
    manager._clients = {"primary": primary, "backup": backup}
    manager._type_priorities = {"chat": ["primary", "backup"]}
    calls: list[str] = []
    logs: list[str] = []

    async def stream(
        client: LLMClient, messages: list[dict[str, str]], **kwargs: object,
    ) -> AsyncIterator[ChatStreamDelta]:
        assert "purpose" not in kwargs
        calls.append(client.config.name)
        if client is primary:
            raise litellm.InternalServerError(
                "已达到 Token Plan 用量上限 (2056)", model=client.config.model, llm_provider="openai",
            )
        yield ChatStreamDelta(content="ok")

    monkeypatch.setattr(LLMClient, "chat_stream", stream)
    for level in ("info", "warning"):
        monkeypatch.setattr(f"agent.llm.llm_manager.{level}", lambda message, **kw: logs.append(message))
    sleep = AsyncMock()
    monkeypatch.setattr("agent.llm.llm_manager.asyncio.sleep", sleep)
    purpose = "memory_light_model/自动捕获·事实提取"
    result = await manager.chat_with_fallback(
        [{"role": "user", "content": "private-fact"}], client=primary, purpose=purpose, stream=True, max_retries=1,
    )
    assert result.content == "ok" and calls == ["primary", "backup"]
    sleep.assert_not_awaited()
    assert len(logs) == 3 and "最终失败" in logs[0] and "回退成功" in logs[-1]
    assert all(purpose in line and "private-fact" not in line for line in logs)


@pytest.mark.asyncio
async def test_timeout_cancels_underlying_chat(tmp_path) -> None:
    manager = LLMManager(str(tmp_path / "llm.json"))
    # 单次尝试上限取 min(调用方 timeout, 客户端 timeout)，用小值让 wait_for 立即触发取消
    primary = _client("primary", timeout=0.05)
    cancelled = asyncio.Event()

    async def slow_chat(*_args, **_kwargs):
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    primary.chat = slow_chat

    with pytest.raises(asyncio.TimeoutError):
        await manager.chat_with_fallback(
            [{"role": "user", "content": "hello"}],
            client=primary,
            max_retries=0,
            timeout=0.01,
        )

    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_caller_timeout_caps_attempt(tmp_path) -> None:
    """调用方 timeout 小于客户端配置时真实生效（此前仅作预算下限，是死配置）。"""
    manager = LLMManager(str(tmp_path / "llm.json"))
    primary = _client("primary", timeout=60.0)
    cancelled = asyncio.Event()

    async def slow_chat(*_args, **_kwargs):
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    primary.chat = slow_chat

    with pytest.raises(asyncio.TimeoutError):
        await manager.chat_with_fallback(
            [{"role": "user", "content": "hello"}],
            client=primary,
            max_retries=0,
            timeout=0.05,
        )

    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_stream_idle_window_honors_caller_timeout(tmp_path) -> None:
    """流式空闲窗口取 min(调用方 timeout, 客户端配置)：调用方更短值生效。"""
    from agent.llm.types import ChatStreamDelta

    manager = LLMManager(str(tmp_path / "llm.json"))

    async def stalled_gen(*_args, **_kwargs):
        yield ChatStreamDelta(content="开头")
        await asyncio.sleep(60)  # 静默悬挂，远超调用方 0.05s 空闲窗口
        yield ChatStreamDelta(content="不会再到达")

    primary = _client("primary", timeout=60.0)
    primary.chat_stream = lambda *_args, **_kwargs: stalled_gen()

    with pytest.raises(asyncio.TimeoutError):
        await manager.chat_with_fallback(
            [{"role": "user", "content": "hi"}],
            client=primary, max_retries=0, timeout=0.05, stream=True,
        )


@pytest.mark.asyncio
async def test_fallback_preserves_tools_and_options(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(LLMClient, "get_model_info", staticmethod(lambda model: {}))
    observer = RequestObservation()
    manager = LLMManager(str(tmp_path / "llm.json"))
    primary = _client("primary")
    fallback = _client("fallback")
    primary.chat = AsyncMock(side_effect=RuntimeError("down"))
    fallback.chat = AsyncMock(return_value=ChatResult(content="fallback"))
    primary.config.context_window, fallback.config.context_window = 64000, 32000
    manager._clients = {"primary": primary, "fallback": fallback}
    manager._type_priorities = {"chat": ["primary", "fallback"]}

    result = await manager.chat_with_fallback(
        [{"role": "user", "content": "hello"}],
        client=primary, request_observer=observer,
        options={"temperature": 0.2},
        tools=[{"type": "function", "function": {"name": "lookup"}}],
        tool_choice="auto",
        max_retries=0,
        timeout=10,
    )

    assert result.content == "fallback"
    assert observer.fallback_window == 32000
    fallback.chat.assert_awaited_once()
    kwargs = fallback.chat.await_args.kwargs
    assert kwargs["options"] == {"temperature": 0.2}
    assert kwargs["tool_choice"] == "auto"


async def test_fallback_rechecks_actual_input_before_smaller_endpoint(tmp_path, monkeypatch):
    monkeypatch.setattr(LLMClient, "get_model_info", staticmethod(lambda _: {}))
    manager = LLMManager(str(tmp_path / "llm.json"))
    primary, smaller, backup = (_client(name) for name in ("primary", "smaller", "backup"))
    manager._clients = {c.config.name: c for c in (primary, smaller, backup)}
    manager._type_priorities = {"chat": ["primary", "smaller", "backup"]}
    for client, window in zip((primary, smaller, backup), (1000, 300, 800), strict=True):
        client.config.context_window = window
        client.chat = AsyncMock(return_value=ChatResult(content=client.config.name))
    primary.chat.side_effect = RuntimeError("down")
    tools = [{"type": "function", "function": {"name": "lookup"}}]
    measured = []

    def tally(messages, definitions):
        measured.append((messages, definitions))
        return 500

    messages = [{"role": "user", "content": "保持原问题"}]
    result = await manager.chat_with_fallback(messages, client=primary, tools=tools, estimate_input=tally, max_retries=0)
    assert result.content == "backup" and measured == [(messages, tools)] * 2
    smaller.chat.assert_not_awaited()


@pytest.mark.parametrize("prior_kind", ["transient", "other_client", "overflow", "all_failed"])
async def test_previous_failure_uses_existing_candidate_recovery(tmp_path, monkeypatch, prior_kind):
    manager = LLMManager(str(tmp_path / "llm.json"))
    primary, smaller, backup = (_client(name) for name in ("primary", "smaller", "backup"))
    primary.config.context_window = 1000
    smaller.config.context_window = 500
    backup.config.context_window = 2000
    monkeypatch.setattr(LLMClient, "get_model_info", staticmethod(lambda _: {}))
    manager._clients = {c.config.name: c for c in (primary, smaller, backup)}
    manager._type_priorities = {"chat": ["primary", "smaller", "backup"]}
    for client in (primary, smaller, backup):
        client.chat = AsyncMock(return_value=ChatResult(content=client.config.name))
    error = (TimeoutError("temporary") if prior_kind == "transient" else
             litellm.ContextWindowExceededError("context window exceeded", model="primary", llm_provider="openai"))
    previous_client = _client("other") if prior_kind == "other_client" else primary
    if prior_kind == "all_failed":
        backup.chat.side_effect = RuntimeError("backup unavailable")
    messages = [{"role": "user", "content": "original input"}]
    tools = [{"type": "function", "function": {"name": "lookup"}}]
    kwargs = dict(client=primary, previous_failure=(previous_client, error), tools=tools,
                  options={"temperature": 0.2}, tool_choice="auto", max_retries=0)
    if prior_kind == "all_failed":
        with pytest.raises(type(error)) as caught:
            await manager.chat_with_fallback(messages, **kwargs)
        assert caught.value is error
    else:
        result = await manager.chat_with_fallback(messages, **kwargs)
        assert result.content == ("backup" if prior_kind == "overflow" else "primary")
    selected = backup if prior_kind in {"overflow", "all_failed"} else primary
    selected.chat.assert_awaited_once_with(
        messages, options={"temperature": 0.2}, tools=tools, tool_choice="auto",
        request_observer=RequestObservation(capture_fields=False),
    )
    smaller.chat.assert_not_awaited()
    if selected is backup:
        primary.chat.assert_not_awaited()
    else:
        backup.chat.assert_not_awaited()


@pytest.mark.asyncio
async def test_invalid_response_retries_or_falls_back(tmp_path) -> None:
    manager = LLMManager(str(tmp_path / "llm.json"))
    primary = _client("primary")
    fallback = _client("fallback")
    primary.chat = AsyncMock(return_value=ChatResult(
        content="",
        finish_reason="error",
    ))
    fallback.chat = AsyncMock(return_value=ChatResult(content="ok"))
    manager._clients = {"primary": primary, "fallback": fallback}
    manager._type_priorities = {"chat": ["primary", "fallback"]}

    result = await manager.chat_with_fallback(
        [{"role": "user", "content": "hello"}],
        client=primary,
        max_retries=0,
        timeout=10,
    )

    assert result.content == "ok"


def test_default_resolution_has_no_side_effect(tmp_path) -> None:
    manager = LLMManager(str(tmp_path / "llm.json"))
    first = _client("first")
    manager._clients = {"first": first}
    manager._type_priorities = {"chat": ["first"]}
    manager._default_chat = ""

    assert manager.get_default() is first
    assert manager.default_name == ""


def test_custom_route_does_not_inherit_output_or_another_routes_window() -> None:
    from agent.llm.model_info import CustomModelCatalog
    from agent.llm.resilience.recovery import _candidate_context_window

    catalog = CustomModelCatalog()
    for window in (0, 65536):
        key = f"openai/anelf-budget-{window}"
        cfg = LLMClientConfig(model=key, max_tokens=4096, context_window=window)
        assert catalog.sync([cfg]) == 1
        client = LLMClient(cfg)
        assert client.input_window == _candidate_context_window(client) == window
        other = LLMClient(LLMClientConfig(model=key, max_tokens=8192))
        assert other.input_window == 0
        assert other.model_window.output == (other.config.max_tokens or 0)
        assert other.model_window.source == "unknown"
        assert LLMManager._query_model_cost(other)["context_window"] is None
        other.config.context_window = 32768
        assert other.input_window == 32768


def test_custom_model_uses_explicit_context_window(tmp_path) -> None:
    manager = LLMManager(str(tmp_path / "llm.json"))
    client = LLMClient(LLMClientConfig(
        name="custom",
        model="custom-model",
        max_tokens=4096,
        context_window=128000,
    ))
    manager._clients = {"custom": client}

    manager._register_unknown_models()

    import litellm
    assert litellm.model_cost[client.config.litellm_model]["max_input_tokens"] == 128000


def test_ollama_probe_metadata_yields_to_configured_model(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent.llm.model_info import CustomModelCatalog, ensure_request_metadata, get_max_tokens, get_model_info

    cfg = LLMClientConfig(api_type="ollama", model="ollama/anelf-local-catalog:1b", context_window=32768,
                          supports_vision=True, supports_reasoning=True)
    key = cfg.litellm_model
    assert key == "ollama_chat/anelf-local-catalog:1b"
    assert cfg.litellm_embed_model == LLMClientConfig(api_type="ollama", model=key).litellm_embed_model == cfg.model
    monkeypatch.setattr(litellm.module_level_client, "post", lambda **kw: pytest.fail("unexpected metadata request"))
    assert not get_model_info(key) and get_max_tokens(key) is None
    ensure_request_metadata(key)
    assert not get_model_info(key) and get_max_tokens(key) is None
    catalog = CustomModelCatalog()
    assert catalog.sync([cfg]) == 1
    ensure_request_metadata(key)
    info = get_model_info(key)
    assert info["max_input_tokens"] == 32768 and info["supports_vision"] and info["supports_reasoning"]
    assert catalog.sync([cfg]) == 0


async def test_custom_reasoning_tracks_live_changes_and_shared_model_names(tmp_path: Path) -> None:
    import litellm

    key = "openai/anelf-test-routing-capability"
    manager = LLMManager(str(tmp_path / "models.json"))
    try:
        manager.add_provider("p")
        manager.add_model("p", "first", key, supports_reasoning=False, context_window=32768)
        assert litellm.model_cost[key]["supports_reasoning"] is False
        assert manager.update_model("first", supports_reasoning=True)
        assert litellm.model_cost[key]["supports_reasoning"] is True
        assert litellm.model_cost[key]["max_input_tokens"] == 32768
        manager.add_model("p", "second", key, supports_reasoning=False)
        assert litellm.model_cost[key]["supports_reasoning"] is True
        assert manager.update_model("first", supports_reasoning=False)
        assert litellm.model_cost[key]["supports_reasoning"] is False
        assert manager.update_model("second", supports_reasoning=True)
        assert litellm.model_cost[key]["supports_reasoning"] is True
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_close_closes_all_clients(tmp_path) -> None:
    manager = LLMManager(str(tmp_path / "llm.json"))
    first = _client("first")
    second = _client("second")
    first.close = AsyncMock()
    second.close = AsyncMock()
    manager._clients = {"first": first, "second": second}

    await manager.close()

    first.close.assert_awaited_once()
    second.close.assert_awaited_once()


def test_config_round_trip_preserves_extended_parameters(tmp_path) -> None:
    config_path = tmp_path / "llm.json"
    config_path.write_text(json.dumps({
        "providers": [{
            "id": "provider",
            "base_url": "https://example.test/v1",
            "api_key": "secret",
            "api_type": "openai",
            "models": [{
                "id": "chat",
                "model": "model",
                "context_window": 128000,
                "request_params": {"api_version": "2025-01-01"},
                "extra_body": {"custom": True},
            }],
        }],
        "type_priorities": {"chat": ["chat"]},
        "default_chat": "chat",
    }), encoding="utf-8")

    manager = LLMManager(str(config_path))
    assert manager.save_config() is True
    saved = json.loads(config_path.read_text(encoding="utf-8"))
    model = saved["providers"][0]["models"][0]
    assert model["context_window"] == 128000
    assert model["request_params"] == {"api_version": "2025-01-01"}
    assert model["extra_body"] == {"custom": True}


def test_error_redaction_removes_api_key(tmp_path) -> None:
    config_path = tmp_path / "llm.json"
    config_path.write_text(json.dumps({
        "providers": [{
            "id": "p1",
            "api_key": "top-secret-key",
            "models": [{"id": "default", "model": "model"}],
        }],
        "default_chat": "default",
    }), encoding="utf-8")
    manager = LLMManager(str(config_path))
    client = manager.get_client("default") or LLMClient(LLMClientConfig(
        model="model",
        api_key="top-secret-key",
    ))
    redacted = manager.safe_error(
        RuntimeError("request failed with top-secret-key"),
        client,
    )
    assert "top-secret-key" not in redacted
    assert "****" in redacted


@pytest.mark.asyncio
async def test_internal_purpose_usage_recorded(
    tmp_path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """内部调用分组来自实际发送的协议，缺失统计仍可看到独立的耗时。"""
    from agent.context.cache_stats import CacheUsageTracker
    from agent.llm.protocol import ChatProtocol
    from agent.llm.types import UsageInfo

    manager = LLMManager(str(tmp_path / "llm.json"))
    primary = _client("primary")
    measurements = CacheUsageTracker()
    monkeypatch.setattr("agent.context.cache_stats.cache_usage_tracker", measurements)
    samples = iter([UsageInfo(prompt_tokens=100, cache_read_input_tokens=12), None])

    async def reply(messages, *, request_observer, **kwargs):
        assert not request_observer.capture_fields
        await request_observer.record({"model": "primary-model"}, ChatProtocol.RESPONSES, "openai")
        return ChatResult(content="ok", usage=next(samples), ttft_ms=120)

    primary.chat = reply
    for _ in range(2):
        result = await manager.chat_with_fallback(
            [{"role": "user", "content": "hi"}],
            client=primary, max_retries=0, timeout=10, purpose="guardian",
        )
        assert result.content == "ok"
    group, = measurements.summary(grouped=True)["groups"]
    assert group["kind"] == "guardian" and group["model"] == "primary-model"
    assert group["protocol"] == "responses" and group["median_ttft_ms"] == 120
    assert group["observable_count"] == group["missing_usage_count"] == 1
    assert group["total_input_tokens"] == 100 and group["uncached_input_tokens"] == 88


@pytest.mark.asyncio
async def test_stream_slow_but_flowing_completes(tmp_path) -> None:
    """流式通道空闲超时语义：持续出片段的慢流不受墙钟限制（思考中不掐）。"""
    from agent.llm.types import ChatStreamDelta, UsageInfo

    manager = LLMManager(str(tmp_path / "llm.json"))
    # 空闲窗口 0.15s；每 0.03s 一个片段共 0.24s——总时长超窗口但全程有活动
    async def gen(*_args, **_kwargs):
        for i in range(8):
            await asyncio.sleep(0.03)
            yield ChatStreamDelta(content=f"段{i};")
        yield ChatStreamDelta(
            finish_reason="stop",
            usage=UsageInfo(prompt_tokens=3, completion_tokens=7, total_tokens=10),
        )

    primary = _client("primary", timeout=0.15)
    primary.chat_stream = lambda *_args, **_kwargs: gen()
    primary.chat = AsyncMock(side_effect=AssertionError("流式通道不应调用非流式 chat"))

    result = await manager.chat_with_fallback(
        [{"role": "user", "content": "hi"}],
        client=primary, max_retries=0, timeout=10, stream=True,
    )

    assert result.content == "".join(f"段{i};" for i in range(8))
    assert result.finish_reason == "stop"
    assert result.usage is not None and result.usage.total_tokens == 10
    assert result.ttft_ms is not None
    primary.chat.assert_not_awaited()


@pytest.mark.asyncio
async def test_stream_stall_times_out_and_falls_back(tmp_path) -> None:
    """流中途静默超过空闲窗口：超时取消底层生成器 → 回退链切换候选。"""
    from agent.llm.types import ChatStreamDelta

    manager = LLMManager(str(tmp_path / "llm.json"))
    cancelled = asyncio.Event()

    async def stalled_gen(*_args, **_kwargs):
        try:
            yield ChatStreamDelta(content="开头")
            await asyncio.sleep(60)  # 静默悬挂
            yield ChatStreamDelta(content="不会再到达")
        except asyncio.CancelledError:
            cancelled.set()
            raise

    async def ok_gen(*_args, **_kwargs):
        yield ChatStreamDelta(content="回退结果")

    primary = _client("primary", timeout=0.05)
    primary.chat_stream = lambda *_args, **_kwargs: stalled_gen()
    fallback = _client("fallback")
    fallback.chat_stream = lambda *_args, **_kwargs: ok_gen()
    manager._clients = {"primary": primary, "fallback": fallback}
    manager._type_priorities = {"chat": ["primary", "fallback"]}

    result = await manager.chat_with_fallback(
        [{"role": "user", "content": "hi"}],
        client=primary, max_retries=0, timeout=10, stream=True,
    )

    assert result.content == "回退结果"
    assert cancelled.is_set()


def test_stream_aggregator_merges_fields() -> None:
    """StreamAggregator：正文/思考增量拼接、tool_calls 合并、usage/finish 覆盖。"""
    from agent.llm.stream_aggregate import StreamAggregator
    from agent.llm.types import ChatStreamDelta, ToolCall, UsageInfo

    agg = StreamAggregator()
    agg.feed(ChatStreamDelta(reasoning_content="思"))
    agg.feed(ChatStreamDelta(reasoning_content="考"))
    agg.feed(ChatStreamDelta(content="正"))
    agg.feed(ChatStreamDelta(
        content="文", tool_calls=[ToolCall(id="1", name="f", arguments="{}")],
    ))
    agg.feed(ChatStreamDelta(finish_reason="tool_calls"))
    agg.feed(ChatStreamDelta(
        usage=UsageInfo(prompt_tokens=2, completion_tokens=3, total_tokens=5),
    ))

    result = agg.build(model="m")
    assert result.content == "正文"
    assert result.reasoning_content == "思考"
    assert [c.name for c in result.tool_calls] == ["f"]
    assert result.finish_reason == "tool_calls"
    assert result.usage is not None and result.usage.total_tokens == 5
    assert result.model == "m"
    assert result.ttft_ms is not None


@pytest.mark.asyncio
async def test_internal_usage_record_failure_is_fail_open(
    tmp_path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """记账链路异常不影响调用结果。"""
    manager = LLMManager(str(tmp_path / "llm.json"))
    primary = _client("primary")
    from agent.llm.types import UsageInfo
    primary.chat = AsyncMock(return_value=ChatResult(
        content="ok",
        usage=UsageInfo(prompt_tokens=1, completion_tokens=1, total_tokens=2),
    ))
    def _boom(*a, **kw):
        raise RuntimeError("tracker broken")
    monkeypatch.setattr("agent.context.cache_stats.cache_usage_tracker.record", _boom)

    result = await manager.chat_with_fallback(
        [{"role": "user", "content": "hi"}],
        client=primary, max_retries=0, timeout=10,
    )
    assert result.content == "ok"


@pytest.mark.asyncio
async def test_record_usage_default_records(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """默认 record_usage=True：成功结果由管理器记账（内部辅助调用同口径）。"""
    manager = LLMManager(str(tmp_path / "llm.json"))
    primary = _client("primary")
    primary.chat = AsyncMock(return_value=ChatResult(content="ok"))
    recorded: list = []
    monkeypatch.setattr(
        LLMManager, "_record_internal_usage",
        staticmethod(lambda *args: recorded.append(args)),
    )

    await manager.chat_with_fallback(
        [{"role": "user", "content": "hello"}], client=primary, timeout=10,
    )
    assert len(recorded) == 1


@pytest.mark.asyncio
async def test_record_usage_disabled_skips(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """record_usage=False：调用方自行记账（主对话路径），管理器侧不双写。

    回归：主对话每次 LLM 调用曾在缓存命中统计与 scope 成本账本中各记两次
    （管理器默认 kind=internal 一次 + invoke 按真实 purpose 一次）。
    """
    manager = LLMManager(str(tmp_path / "llm.json"))
    primary = _client("primary")
    primary.chat = AsyncMock(return_value=ChatResult(content="ok"))
    recorded: list = []
    monkeypatch.setattr(
        LLMManager, "_record_internal_usage",
        staticmethod(lambda *args: recorded.append(args)),
    )

    await manager.chat_with_fallback(
        [{"role": "user", "content": "hello"}], client=primary, timeout=10,
        record_usage=False,
    )
    assert recorded == []


class TestMessagesForCandidate:
    """回退候选消息适配：非 Anthropic 候选剥离 Anthropic 专属字段（非破坏+零拷贝）。"""

    @staticmethod
    def _anthropic(name: str = "claude") -> LLMClient:
        return LLMClient(LLMClientConfig(
            name=name, model=f"{name}-model", provider_id=name,
            api_type=API_TYPE_ANTHROPIC,
        ))

    def test_anthropic_candidate_passes_through(self) -> None:
        messages = [{"role": "assistant", "content": "a",
                     "thinking_blocks": [{"type": "thinking", "signature": "s"}]}]
        assert LLMManager._messages_for_candidate(self._anthropic(), messages) is messages

    def test_openai_candidate_zero_copy_when_clean(self) -> None:
        messages = [{"role": "user", "content": "hi"}]
        assert LLMManager._messages_for_candidate(_client("openai"), messages) is messages

    def test_openai_candidate_strips_thinking_blocks(self) -> None:
        plain = {"role": "user", "content": "hi"}
        with_thinking = {"role": "assistant", "content": "a",
                         "thinking_blocks": [{"type": "thinking", "signature": "s"}]}
        result = LLMManager._messages_for_candidate(
            _client("openai"), [plain, with_thinking])
        assert "thinking_blocks" not in result[1]
        assert "thinking_blocks" in with_thinking  # 原消息非破坏
        assert result[0] is plain  # 无字段消息零拷贝共享

    def test_openai_candidate_strips_breakpoints_and_thinking(self) -> None:
        messages = [
            {"role": "system", "content": "s", "cache_control": {"type": "ephemeral"}},
            {"role": "assistant", "content": "a",
             "thinking_blocks": [{"type": "thinking", "signature": "s"}]},
        ]
        result = LLMManager._messages_for_candidate(_client("openai"), messages)
        assert "cache_control" not in result[0]
        assert "thinking_blocks" not in result[1]

    def test_reasoning_details_preserved_for_openai_candidate(self) -> None:
        # reasoning_details 是 OpenRouter 风格字段，非 Anthropic 专属，保留
        details = [{"type": "reasoning.text", "text": "t"}]
        messages = [{"role": "assistant", "content": "a",
                     "thinking_blocks": [{"type": "thinking", "signature": "s"}],
                     "reasoning_details": details}]
        result = LLMManager._messages_for_candidate(_client("openai"), messages)
        assert "thinking_blocks" not in result[0]
        assert result[0]["reasoning_details"] == details
