"""思考协约、端点验证以及按回复覆盖之间的边界。"""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from agent.llm import ChatStreamDelta, LLMClient, LLMClientConfig, LLMManager
from agent.llm.protocol import ChatProtocol
from agent.llm.reply_reasoning import ReplyPreference, effort_choices, endpoint_key, verify_effort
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
    assert effort_choices(cfg, RESPONSES).testable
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
    assert cfg.reasoning_effort == "low" and not cfg.reasoning_checks
    assert "reasoning_effort" not in client._build_kwargs(MESSAGES)["extra_body"]
    cfg.reasoning_checks = {endpoint_key(cfg, CHAT): ["low"]}
    assert client._build_kwargs(MESSAGES)["extra_body"]["reasoning_effort"] == "low"
    assert "reasoning" not in client._build_responses_kwargs(MESSAGES, None, None, None).get("extra", {})
    cfg.reasoning_checks.clear()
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
        await verify_effort(client, "off")
    payload["extra_body"] = {"reasoning_effort": "none"}
    delta.reasoning_content = "still thinking"
    with pytest.raises(ValueError, match="推理"):
        await verify_effort(client, "off")
    delta.reasoning_content = ""
    delta.finish_reason = "error"
    with pytest.raises(ValueError, match="不完整"):
        await verify_effort(client, "off")
    delta.finish_reason = "stop"
    assert await verify_effort(client, "off") == endpoint_key(client.config, CHAT)
    assert not client.config.reasoning_checks


async def test_verification_survives_reload_but_not_connection_changes(tmp_path, monkeypatch):
    path = str(tmp_path / "models.json")
    manager = LLMManager(path)
    manager.add_provider("p")
    assert manager.add_model("p", "a", "test", supports_reasoning=True, reasoning_effort="off")
    assert manager.get_enabled_client("a")._resolve_effort({}) is None
    with pytest.raises(ValueError):
        manager.update_model("a", reasoning_effort="high")
    client = manager.get_enabled_client("a")
    key = endpoint_key(client.config, CHAT)
    monkeypatch.setattr("agent.llm.llm_manager.verify_effort", AsyncMock(return_value=key))
    await manager.verify_reply_effort("a", "high")
    await manager.verify_reply_effort("a", "off")
    assert client.config.reply_reasoning_auto_rounds == 5
    assert manager.update_model("a", reasoning_effort="high", reply_reasoning_auto=True, reply_reasoning_auto_rounds=3)
    for invalid in (0, -1, 1.5, True):
        with pytest.raises(ValueError, match="正整数"):
            manager.update_model("a", reply_reasoning_auto_rounds=invalid)
    saved = LLMManager(path).get_enabled_client("a")
    assert saved.reply_efforts.levels == ("off", "high")
    assert saved.config.reply_reasoning_auto and saved.config.reply_reasoning_auto_rounds == 3
    assert saved.config.reasoning_effort == "high"
    assert "reasoning_checks" not in manager.get_provider_models("p")[0]
    assert manager.update_model("a", model="changed")
    assert not client.reply_efforts.levels
    assert client._resolve_effort({}) is None
    with pytest.raises(ValueError, match="变化"):
        await manager.verify_reply_effort("a", "off")
    assert not client.reply_efforts.levels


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
