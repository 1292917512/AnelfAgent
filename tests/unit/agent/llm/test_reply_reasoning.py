"""思考协约、端点验证以及按回复覆盖之间的边界。"""

import asyncio
import json
from dataclasses import asdict, replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from agent.llm import ChatStreamDelta, LLMClient, LLMClientConfig, LLMManager
from agent.llm.protocol import ChatProtocol
from agent.llm.reasoning import CANONICAL_EFFORTS, endpoint_key, standard_thinking
from agent.llm.reasoning_probe import UnverifiedEffort, verify_effort
from agent.llm.reply_reasoning import ReplyPreference, effort_choices
from agent.mind.decisions import pop_next_reply_target
from agent.mind.prefrontal_cortex import PrefrontalCortex
from agent.runtime.agent_app import _build_message_everything

CHAT = ChatProtocol.CHAT_COMPLETIONS
RESPONSES = ChatProtocol.RESPONSES
MESSAGES = [{"role": "user", "content": "test"}]


def config(**options) -> LLMClientConfig:
    return LLMClientConfig(name="a", model="test", supports_reasoning=True, **options)


def test_contract_is_protocol_specific_and_off_is_never_inferred():
    cfg = config(thinking={"param": "thinking.type", "on": "enabled", "off": "disabled"})
    assert effort_choices(cfg, CHAT).levels == ("off", "high")
    assert effort_choices(cfg, CHAT).switch_only
    assert not effort_choices(cfg, RESPONSES).levels
    cfg.thinking = {"param": "reasoning_effort", "map": {"low": "light", "high": "high"}}
    assert effort_choices(cfg, CHAT).levels == ("low", "high")
    assert effort_choices(cfg, RESPONSES).levels == ("high",)
    cfg.supports_reasoning = False
    assert not effort_choices(cfg, CHAT).levels and not effort_choices(cfg, CHAT).testable
    with pytest.raises(ValidationError):
        ReplyPreference(model_id="a", effort="invalid")


def test_stored_default_requires_a_matching_contract_or_verification():
    cfg = config(reasoning_effort="low")
    client = LLMClient(cfg)
    assert cfg.reasoning_effort == "low" and not cfg.thinking
    assert "reasoning_effort" not in client._build_kwargs(MESSAGES)["extra_body"]
    legacy = LLMClientConfig.from_dict({**asdict(cfg), "reasoning_checks": {endpoint_key(cfg, CHAT): ["low"]}})
    assert legacy.thinking == standard_thinking(("low",))
    assert "reasoning_checks" not in legacy.to_model_dict()
    migrated = LLMClient(legacy)
    assert migrated._build_kwargs(MESSAGES)["extra_body"]["reasoning_effort"] == "low"
    assert "reasoning" not in migrated._build_responses_kwargs(MESSAGES, None, None, None).get("extra", {})
    cfg.thinking = {"param": "reasoning_effort", "map": {"low": "light"}}
    assert client._build_kwargs(MESSAGES)["extra_body"]["reasoning_effort"] == "light"
    assert "reasoning" not in client._build_responses_kwargs(MESSAGES, None, None, None).get("extra", {})


def test_boolean_switch_is_preserved_and_low_alias_is_not_off():
    cfg = config(thinking={"param": "enable_thinking", "on": True, "off": False})
    client = LLMClient(cfg)
    assert client.reply_efforts.levels == ("off", "high")
    assert client._build_kwargs(MESSAGES, {"reasoning_effort": "off"})["extra_body"]["enable_thinking"] is False
    assert client._build_kwargs(MESSAGES, {"reasoning_effort": "high"})["extra_body"]["enable_thinking"] is True
    cfg.thinking = {"param": "reasoning_effort", "map": {"low": "low", "high": "high"}, "off": "low"}
    assert client.reply_efforts.levels == ("low", "high")


def test_per_reply_choice_never_leaks_across_fallback_or_into_request():
    client = LLMClient(config(thinking={"param": "thinking.type", "on": "enabled", "off": "disabled"},
                              reply_reasoning_auto=True))
    pref = ReplyPreference(model_id="a", effort="off")
    options = {"_reply_effort": pref}
    request = client._build_kwargs(MESSAGES, options)
    assert request["extra_body"]["thinking"] == {"type": "disabled"}
    assert "_reply_effort" not in request
    assert "reasoning" not in client._build_responses_kwargs(MESSAGES, options, None, None).get("extra", {})
    assert client._build_kwargs(MESSAGES)["extra_body"]["thinking"] == {"type": "enabled"}
    backup = LLMClient(replace(client.config, name="b"))
    assert backup._build_kwargs(MESSAGES, options)["extra_body"]["thinking"] == {"type": "enabled"}
    assert options == {"_reply_effort": pref}


async def test_probe_requires_actual_correct_field_and_visible_answer(monkeypatch):
    client = LLMClient(config())
    payload = {}
    delta = ChatStreamDelta(content="OK")

    async def stream(self, messages, *, options, request_observer):
        assert self is not client and options["reasoning_effort"] == "off"
        await request_observer.record(payload, CHAT, "openai")
        yield delta

    monkeypatch.setattr(LLMClient, "chat_stream", stream)
    with pytest.raises(ValueError, match="正文"):
        await verify_effort(client.config, CHAT, "off")
    payload["extra_body"] = {"reasoning_effort": "none"}
    delta.reasoning_content = "still thinking"
    with pytest.raises(ValueError, match="推理"):
        await verify_effort(client.config, CHAT, "off")
    delta.reasoning_content = ""
    delta.finish_reason = "error"
    with pytest.raises(ValueError, match="不完整"):
        await verify_effort(client.config, CHAT, "off")
    delta.finish_reason = "stop"
    await verify_effort(client.config, CHAT, "off")
    assert not client.config.thinking


async def test_verification_survives_reload_but_not_connection_changes(tmp_path, monkeypatch):
    path = str(tmp_path / "models.json")
    manager = LLMManager(path)
    manager.add_provider("p")
    assert manager.add_model("p", "a", "test", supports_reasoning=True, reasoning_effort="off")
    assert manager.get_enabled_client("a")._resolve_effort({}) is None
    with pytest.raises(ValueError):
        manager.update_model("a", reasoning_effort="high")
    client = manager.get_enabled_client("a")
    seen = []
    active = peak = 0

    async def check(cfg, protocol, level):
        nonlocal active, peak
        seen.append(level)
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1
        if level not in {"high", "off"}:
            raise UnverifiedEffort("unsupported")

    monkeypatch.setattr("agent.llm.reasoning_probe.verify_effort", check)
    result = await manager.generate_thinking("a")
    assert seen == list(CANONICAL_EFFORTS) and peak == 2
    assert result["thinking"] == {"param": "reasoning_effort", "map": {"high": "high"}, "off": "none"}
    assert not result["reply_reasoning_auto"]
    assert "thinking_endpoint" not in result
    saved_data = json.loads((tmp_path / "models.json").read_text(encoding="utf-8"))
    assert saved_data["providers"][0]["models"][0]["thinking"] == result["thinking"]
    assert client.config.reply_reasoning_auto_rounds == 5
    assert manager.update_model("a", reasoning_effort="high", reply_reasoning_auto=True, reply_reasoning_auto_rounds=3)
    for invalid in (0, -1, 1.5, True):
        with pytest.raises(ValueError, match="正整数"):
            manager.update_model("a", reply_reasoning_auto_rounds=invalid)
    saved = LLMManager(path).get_enabled_client("a")
    assert saved.reply_efforts.levels == ("off", "high")
    assert saved.config.reply_reasoning_auto and saved.config.reply_reasoning_auto_rounds == 3
    assert saved.config.reasoning_effort == "high"
    assert "thinking_endpoint" not in manager.get_provider_models("p")[0]
    assert manager.update_model("a", model="changed")
    assert not client.reply_efforts.levels and not client.config.reply_reasoning_auto
    assert client._resolve_effort({}) is None
    with pytest.raises(ValueError, match="两个"):
        manager.update_model("a", reply_reasoning_auto=True)


async def test_probe_protects_manual_contract_and_detects_concurrent_changes(tmp_path, monkeypatch):
    manager = LLMManager(str(tmp_path / "models.json"))
    manager.add_provider("p")
    manager.add_model("p", "a", "test", supports_reasoning=True)
    manager.add_model("p", "embedding", "embed", model_types=["embedding"])
    manager.add_model("p", "disabled", "test", enabled=False)
    probe = AsyncMock(return_value=("low", "high"))
    monkeypatch.setattr("agent.llm.llm_manager.detect_efforts", probe)
    for model in ("embedding", "disabled"):
        with pytest.raises(ValueError, match="对话模型"):
            await manager.generate_thinking(model, provider_id="p")
    with pytest.raises(ValueError, match="供应商"):
        await manager.generate_thinking("a", provider_id="other")
    probe.assert_not_awaited()
    await manager.generate_thinking("a", provider_id="p")
    with pytest.raises(ValueError, match="已有"):
        await manager.generate_thinking("a", provider_id="p", regenerate=True)
    probe.side_effect = TimeoutError()
    with pytest.raises(TimeoutError):
        await manager.generate_thinking("a", regenerate=True)
    assert manager.get_client("a").reply_efforts.levels == ("low", "high")

    async def race(*args):
        with pytest.raises(ValueError, match="正在"):
            await manager.generate_thinking("a", regenerate=True)
        manager.update_model("a", thinking={"param": "enable_thinking", "on": True, "off": False})
        return ("low",)

    probe.side_effect = race
    with pytest.raises(ValueError, match="变化"):
        await manager.generate_thinking("a", regenerate=True)
    with pytest.raises(ValueError, match="已有"):
        await manager.generate_thinking("a", regenerate=True)
    assert manager.get_client("a").reply_efforts.switch_only


async def test_probe_responses_uses_actual_payload_and_keeps_old_config_on_failure(tmp_path, monkeypatch):
    manager = LLMManager(str(tmp_path / "models.json"))
    manager.add_provider("p")
    manager.add_model("p", "a", "test", supports_reasoning=True, chat_protocol="responses")
    client = manager.get_client("a")
    fail = False

    async def stream(self, messages, *, options, request_observer):
        assert self is not client and not self.config.builtin_tools
        payload = self._build_responses_kwargs(messages, options, None, None)["extra"]
        if fail:
            raise TimeoutError()
        await request_observer.record(payload, RESPONSES, "openai")
        yield ChatStreamDelta(content="OK", finish_reason="stop")

    monkeypatch.setattr(LLMClient, "chat_stream", stream)
    await manager.generate_thinking("a")
    assert client.reply_efforts.levels == CANONICAL_EFFORTS
    fail = True
    with pytest.raises(ValueError, match="超时"):
        await manager.generate_thinking("a", regenerate=True)
    assert client.reply_efforts.levels == CANONICAL_EFFORTS
    assert not effort_choices(client.config, CHAT).levels


async def test_rejected_or_unsaved_regeneration_leaves_last_working_contract(tmp_path, monkeypatch):
    path = tmp_path / "models.json"
    manager = LLMManager(str(path))
    manager.add_provider("p")
    manager.add_model("p", "a", "test", supports_reasoning=True)
    probe = AsyncMock()
    monkeypatch.setattr("agent.llm.reasoning_probe.verify_effort", probe)
    await manager.generate_thinking("a", effort="low")
    assert probe.await_count == 1
    client = manager.get_client("a")
    assert client.reply_efforts.levels == ("low",)
    saved = path.read_bytes()
    with pytest.raises(ValueError, match="两个"):
        manager.update_model("a", reply_reasoning_auto=True)
    probe.side_effect = UnverifiedEffort("empty")
    with pytest.raises(ValueError, match="未验证"):
        await manager.generate_thinking("a", regenerate=True)
    assert client.reply_efforts.levels == ("low",) and path.read_bytes() == saved

    def fail_write(document):
        raise OSError("read-only")

    probe.side_effect = None
    monkeypatch.setattr(manager, "_write_config", fail_write)
    with pytest.raises(OSError):
        await manager.generate_thinking("a", regenerate=True)
    assert client.reply_efforts.levels == ("low",) and path.read_bytes() == saved


def test_contract_aliases_cannot_enable_automatic_adjustment():
    cfg = config(thinking={"param": "reasoning_effort", "map": {"low": "high", "high": "high"}})
    assert effort_choices(cfg, CHAT).levels == ("high",)
    client = LLMClient(cfg)
    assert client._build_kwargs(MESSAGES, {"reasoning_effort": "low"})["extra_body"]["reasoning_effort"] == "high"


async def test_queued_message_carries_override_only_for_its_scope(monkeypatch):
    pref = ReplyPreference(model_id="a", effort="off")
    pfc = PrefrontalCortex(SimpleNamespace())
    monkeypatch.setattr(pfc, "_handle_user_message", AsyncMock())
    mind = SimpleNamespace(pfc=pfc, _active_scopes=set())
    for session, setting in (("one", pref), ("two", None)):
        message = _build_message_everything({"adapter_key": "webui", "session_id": session, "user_id": "reader",
                                             "content": "hello", "reply_reasoning": setting})
        assert "reply_reasoning" not in message.model_dump()
        await pfc.add_task(message)
    first = await pop_next_reply_target(mind)
    second = await pop_next_reply_target(mind)
    assert first.session_id == "one" and first.reply_reasoning == pref
    assert second.session_id == "two" and second.reply_reasoning is None

@pytest.mark.parametrize(("spec", "kwargs", "expected"), [
    (standard_thinking(("high", "low")), {"reasoning_effort": "high", "extra_body": {"reasoning_effort": "low"}}, "low"),
    (standard_thinking(("off", "low")), {"reasoning_effort": "none"}, "off"),
    ({"param": "enable_thinking", "on": True, "off": False}, {"extra_body": {"enable_thinking": False}}, "off"),
    ({"param": "thinking.type", "on": "adaptive"}, {"thinking": {"type": "adaptive"}}, "on"),
    ({"param": "reasoning_effort", "map": {"high": "deep"}}, {"reasoning_effort": "deep"}, "high"),
    ({}, {"reasoning_effort": "private-option"}, "custom"),
    ({}, {}, ""),
])
async def test_dispatch_is_request_local_and_never_hashes_prompts_without_capture(monkeypatch, spec, kwargs, expected):
    from agent.llm import request_observation as observation

    def no_fingerprint(_):
        pytest.fail("等级观测不能启动完整快照")
    monkeypatch.setattr(observation, "_fingerprint", no_fingerprint)
    dispatched = AsyncMock()
    observer = observation.RequestObservation(capture_fields=False, on_dispatch=dispatched)
    for _ in range(2):
        await observer.record({"model": "first", **kwargs}, CHAT, "openai", thinking=spec)
    dispatched.assert_awaited_once_with("first", expected)
    await observer.record({"model": "second", "reasoning": {"effort": "medium"}}, RESPONSES, "openai")
    dispatched.assert_awaited_with("second", "medium")
    assert observer.reasoning_effort == "medium" and not observer.attempts
