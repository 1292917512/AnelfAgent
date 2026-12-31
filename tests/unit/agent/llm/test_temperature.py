"""采样温度在模型、用途、会话、实际出站协议间的继承与隔离。"""

import json
from types import SimpleNamespace

import httpx
import pytest
from pydantic import ValidationError

from agent.llm.config import LLMClientConfig
from agent.llm.llm_client import LLMClient
from agent.llm.llm_manager import LLMManager
from agent.llm.reply_reasoning import ReplyPreference, ReplyPreferencePatch
from agent.llm.routing_policy import PurposeRule
from agent.mind.pending_inputs import PendingInput, PendingSignal
from agent.mind.reply_reasoning import ReplyReasoning

ALI = "https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
MESSAGES = [{"role": "user", "content": "test"}]


def test_declaration_and_defaults_round_trip_without_reusing_a_previous_target(tmp_path):
    manager = LLMManager(str(tmp_path / "models.json"))
    manager.add_provider("p", base_url="https://gateway.example.test/v1")
    manager.add_model("p", "m", "qwen3.8-flash")
    client = manager.get_client("m")
    assert client.temperature_capability.state == "unknown"
    assert "temperature" not in client._gen_params(PurposeRule(temperature=0.5).options(None))
    manager.update_model("m", temperature_mode="adjustable", temperature=0)
    manager.patch_routing({"purposes": {"reply": {"temperature": 0.8}}}, revision=manager.routing_settings()["revision"])
    loaded = LLMManager(manager.config_path)
    row = loaded.get_type_priorities(include_revisions=True)["chat"][0]
    assert row["temperature"] == 0 and row["reply_temperature"] == 0.8
    assert row["temperature_capability"]["state"] == "adjustable"
    assert "temperature_scope" not in loaded.get_client("m").config.to_model_dict()
    loaded.update_model("m", model="other")
    assert loaded.get_client("m").temperature_capability.state == "unknown"
    assert loaded.get_client("m").temperature_scope != row["temperature_scope"]
    assert loaded.get_client("m")._gen_params()["temperature"] == 0
    loaded.update_model("m", temperature=None)
    assert "temperature" not in loaded.get_client("m").config.to_model_dict()


def test_explicit_zero_is_scoped_and_reset_preserves_other_preferences():
    client = LLMClient(LLMClientConfig(name="main", model="a", temperature_mode="adjustable", temperature=0.5))
    other = LLMClient(LLMClientConfig(name="other", model="b", temperature_mode="adjustable", temperature=0.1))
    pending = PendingSignal()
    pref = ReplyPreference(model_id="main", use_model=True, effort="inherit", speed="standard")
    pending.record(PendingInput(1, "queued", "webui", row_id=1, addressed=True, reply_reasoning=pref))
    replies = ReplyReasoning(SimpleNamespace(get_pending_signal=lambda scope: pending))
    rule = PurposeRule(temperature=0.8, effort="low")
    with replies.turn("one", client, pref):
        replies.patch("one", "main", ReplyPreferencePatch(temperature=0, temperature_scope=client.temperature_scope))
        assert pending.reply_reasoning.temperature == 0
        assert replies.options("another", client, 1, None) is None
        saved = rule.options(replies.options("one", client, 1, None))
        assert client._build_kwargs(MESSAGES, saved)["temperature"] == 0
        assert other._build_kwargs(MESSAGES, saved)["temperature"] == 0.8
        client.update_config(speed_modes=["fast"])
        assert client._build_kwargs(MESSAGES, saved)["temperature"] == 0
        replies.update("one", "main", "model")
        assert pending.reply_reasoning.temperature == 0
        replies.patch("one", "main", ReplyPreferencePatch(temperature=None))
        assert pending.reply_reasoning == pref.model_copy(update={"effort": "model"})
        assert client._build_kwargs(MESSAGES, rule.options(replies.options("one", client, 2, None)))["temperature"] == 0.8
        assert client._build_kwargs(MESSAGES)["temperature"] == 0.5
        client.update_config(api_key="rotated")
        assert client._build_kwargs(MESSAGES, saved)["temperature"] == 0.8
    assert ReplyPreferencePatch(temperature=None).apply("main", None) is None
    assert rule.options({"temperature": 0})["temperature"] == 0


def test_qwen_minimum_tracks_actual_thinking_and_fixed_models_skip_all_overrides():
    client = LLMClient(LLMClientConfig(
        name="main", model="qwen3.8-flash", base_url=ALI, supports_reasoning=True, temperature=0,
        thinking={"param": "reasoning_effort", "map": {"high": "high"}, "off": "none"},
    ))
    assert client.temperature_capability.state == "adjustable"
    assert client._build_kwargs(MESSAGES)["temperature"] == 0.6
    assert client._build_kwargs(MESSAGES, {"reasoning_effort": "off"})["temperature"] == 0
    assert client._build_kwargs(MESSAGES, {"temperature": 1.2})["temperature"] == 1.2
    assert client._build_kwargs(MESSAGES, PurposeRule(temperature=2).options(None))["temperature"] == 0.6
    client.update_config(base_url="https://api.minimaxi.com/v1", model="MiniMax-M4",
                         request_params={"temperature": 0.6}, extra_body={"temperature": 0.7})
    assert client.temperature_capability.fixed == 1
    options = PurposeRule(temperature=0.2).options({"temperature": 0})
    assert "temperature" not in json.dumps(client._build_kwargs(MESSAGES, options))
    assert "temperature" not in client._build_responses_kwargs(MESSAGES, options, None, None)


@pytest.mark.parametrize("invalid", [False, -0.1, 2.01, float("nan"), float("inf"), "0.7"])
def test_bad_temperature_never_reaches_a_session_or_a_rule(invalid):
    for model in (PurposeRule, ReplyPreferencePatch):
        with pytest.raises(ValidationError):
            model(temperature=invalid)


async def test_advanced_temperature_still_wins_and_does_not_reappear_after_rejection():
    class Unsupported(Exception):
        status_code = 400

    client = LLMClient(LLMClientConfig(
        name="custom", model="gpt-4o", temperature=0.4, request_params={"temperature": 0.5},
        extra_body={"temperature": 0, "custom": True},
    ))
    try:
        assert client.temperature_capability.state == "manual"
        options = PurposeRule(temperature=0.9).options({"temperature": 0.8})
        params = client._build_kwargs(MESSAGES, options)
        assert params["temperature"] == 0
        assert client.responses_client().extra_body["temperature"] == 0
        assert client._learn_param_rejection(Unsupported("temperature is not supported"), params)
        assert "temperature" not in json.dumps(params)
        assert "temperature" not in client.responses_client()._base_kwargs()
        assert client.responses_client().extra_body == {"custom": True}
        assert client.config.extra_body["temperature"] == 0
    finally:
        await client.close()


@pytest.mark.parametrize("protocol", ["chat_completions", "responses"])
async def test_litellm_wire_omits_default_preserves_zero_and_learns_rejection(monkeypatch, protocol):
    calls = []

    def respond(request):
        body = json.loads(request.content)
        calls.append(body)
        if len(calls) == 2:
            return httpx.Response(400, json={"error": {
                "type": "invalid_request_error", "message": "Unavailable",
                "param": "temperature", "code": "unsupported_parameter",
            }})
        result = {"id": "resp_1", "model": body["model"], "created": 1}
        if protocol == "responses":
            result.update(object="response", created_at=1, status="completed", output=[
                {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "ok"}]},
            ])
        else:
            message = {"role": "assistant", "content": "ok"}
            result.update(object="chat.completion", choices=[{"index": 0, "message": message, "finish_reason": "stop"}])
        return httpx.Response(200, json=result)

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda **kwargs: httpx.MockTransport(respond))
    client = LLMClient(LLMClientConfig(
        name="wire", model="gpt-4o", base_url="https://wire.example.test/v1", api_key="fixture",
        temperature_mode="adjustable", chat_protocol=protocol,
    ))
    pref = ReplyPreference(model_id="wire", effort="inherit", temperature=0, temperature_scope=client.temperature_scope)
    options = PurposeRule(temperature=0.9).options({"_reply_temperature": pref})
    try:
        await client.chat(MESSAGES)
        await client.chat(MESSAGES, options=options)
        assert client.temperature_capability.state == "rejected"
        await client.chat(MESSAGES, options=options)
        assert len(calls) == 4 and calls[1]["temperature"] == 0
        assert all("temperature" not in calls[index] for index in (0, 2, 3))
        assert "_reply_" not in json.dumps(calls) and "_purpose_" not in json.dumps(calls)
    finally:
        await client.close()
