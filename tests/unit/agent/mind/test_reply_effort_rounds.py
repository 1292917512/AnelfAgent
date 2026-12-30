"""覆盖真实模型参数构建、会话隔离、热切换与思维循环的轮次边界。"""

from dataclasses import replace
from types import SimpleNamespace

import pytest
from helpers.think_loop_fakes import FakeMind, end_reply_result, run_think_loop, tool_result

from agent.llm import LLMClient, LLMClientConfig
from agent.llm.reply_reasoning import ReplyPreference
from agent.messages import MessageUser, build_entity_scope
from agent.mind.pending_inputs import PendingInput
from agent.mind.prefrontal_cortex import PendingSignal, PrefrontalCortex
from agent.mind.reply_reasoning import ReplyReasoning
from core.conversation_scope import bind_scope, reset_scope

SCOPE = build_entity_scope("user", "webui", "web_user", "rounds")
MESSAGES = [{"role": "user", "content": "test"}]


def _client(**patch) -> LLMClient:
    cfg = LLMClientConfig(
        name="demo", model="test", supports_reasoning=True, reply_reasoning_auto=True, reasoning_effort="medium",
        thinking={"param": "reasoning_effort", "map": {v: v for v in ("low", "medium", "high", "max")}, "off": "none"},
    )
    return LLMClient(replace(cfg, **patch))


@pytest.mark.parametrize(("suggestion", "limit", "default", "expected"), [
    ("low", 5, "high", ["low"] * 5 + ["high"] * 2),
    ("high", 2, "medium", ["high"] * 2 + ["medium"] * 5),
    ("low", 1, "", ["low"] + [None] * 6),
    ("high", 5, "max", ["max"] * 7),
    ("", 5, "off", ["none"] * 7),
])
async def test_real_round_counter_and_protocol_defaults(monkeypatch, anything, suggestion, limit, default, expected):
    client = _client(reply_reasoning_auto_rounds=limit, reasoning_effort=default)
    rounds = [tool_result("", [f"read_{n}"]) for n in range(6)] + [end_reply_result()]
    mind = FakeMind(rounds=rounds, default_text=None)
    mind.models.llm = client
    invoke = mind.model_invoker.invoke
    observed = []

    async def capture(*args, **kwargs):
        options = kwargs["options"]
        chat = client._build_kwargs(MESSAGES, options)
        responses = client._build_responses_kwargs(MESSAGES, options, None, None)
        assert "_reply_effort" not in chat and "_reply_effort" not in responses
        level = chat["extra_body"].get("reasoning_effort")
        assert responses.get("extra", {}).get("reasoning", {}).get("effort") == level
        observed.append(level)
        return await invoke(*args, **kwargs)

    monkeypatch.setattr(mind.model_invoker, "invoke", capture)
    token = bind_scope(SCOPE)
    try:
        with mind.reply_reasoning.turn(SCOPE, client, None) as plan:
            assert plan is not None
            plan.suggestion = suggestion
            await run_think_loop(mind, anything=anything, base_messages=MESSAGES.copy(), safety_limit=7)
    finally:
        reset_scope(token)
    assert observed == expected


@pytest.mark.parametrize(("initial", "manual", "expected"), [
    ("low", None, ["low", "low", "medium"]),
    ("high", None, ["high", "high", "high"]),
    ("", "off", ["none", "none", "none"]),
])
async def test_only_real_interjection_retires_automatic_reduction(monkeypatch, initial, manual, expected):
    client = _client()
    msg = MessageUser(uid="web_user", session_id="rounds", adapter_key="webui", text_content="你好")
    mind = FakeMind(rounds=[tool_result("", ["read_a"]), tool_result("", ["read_b"]), end_reply_result()])
    mind.models.llm = client
    changes = [
        {"id": 1, "ts_ns": 10, "role": "system", "content": "后台状态更新"},
        {"id": 2, "ts_ns": 20, "role": "user", "content": str(msg.model_copy(update={"text_content": "改完再回归"}))},
    ]
    observed = []
    invoke = mind.model_invoker.invoke

    async def fetch(_mind, _anything, _ts, since_id=0):
        return changes[since_id:len(observed)]

    async def capture(*args, **kwargs):
        observed.append(client._build_kwargs(MESSAGES, kwargs["options"])["extra_body"]["reasoning_effort"])
        return await invoke(*args, **kwargs)

    monkeypatch.setattr("agent.mind.execution.messages._fetch_new_messages", fetch)
    monkeypatch.setattr(mind.model_invoker, "invoke", capture)
    preference = ReplyPreference(model_id="demo", effort=manual) if manual else None
    token = bind_scope(SCOPE)
    try:
        with mind.reply_reasoning.turn(SCOPE, client, preference) as plan:
            if plan is not None:
                plan.suggestion = initial
            await run_think_loop(mind, anything=msg, base_messages=[{"role": "user", "content": str(msg)}])
    finally:
        reset_scope(token)
    assert observed == expected


def test_live_model_and_session_changes_are_isolated_and_do_not_mutate_options():
    client = _client()
    backup = _client(name="backup")
    pfc = PrefrontalCortex(SimpleNamespace())
    pending = PendingSignal()
    pending.record(PendingInput(1, "queued", "webui", row_id=1, addressed=True))
    pfc._pending_signals[SCOPE] = pending
    manager = ReplyReasoning(pfc)
    base = {"temperature": .5}
    other = build_entity_scope("user", "webui", "web_user", "another")

    def level(number, target=client, scope=SCOPE):
        options = manager.options(scope, target, number, base)
        return target._build_kwargs(MESSAGES, options)["extra_body"].get("reasoning_effort")

    with manager.turn(SCOPE, client, None) as plan:
        assert plan is not None
        plan.suggestion = "low"
        assert level(1) == level(1) == "low"
        assert level(1, backup) == level(1, scope=other) == "medium"
        client.update_config(reply_reasoning_auto_rounds=1)
        assert level(2) == "medium"
        client.update_config(reply_reasoning_auto=False, reasoning_effort="high", reply_reasoning_auto_rounds=5)
        assert level(3) == "high"
        manager.update(SCOPE, "demo", "off")
        assert pending.reply_reasoning == ReplyPreference(model_id="demo", effort="off")
        assert level(4) == level(9) == "none"
        manager.update(SCOPE, "backup", "low")
        assert level(4) == "none"
        manager.update(SCOPE, "demo", None)
        assert level(4) == "high" and pending.reply_reasoning is None
        manager.update(SCOPE, "demo", "model")
        client.update_config(reply_reasoning_auto=True)
        assert level(5) == "high"
    assert manager.options(SCOPE, client, 1, base) is base
    assert base == {"temperature": .5}


def test_partial_input_keeps_its_own_patched_preference_and_ignores_replay() -> None:
    pfc = PrefrontalCortex(SimpleNamespace())
    manager = ReplyReasoning(pfc)
    pending = PendingSignal()
    pfc._pending_signals[SCOPE] = pending
    pinned = ReplyPreference(model_id="demo", use_model=True, effort="off")
    other = ReplyPreference(model_id="backup", use_model=True, effort="low")
    pending.record(PendingInput(1, "first", "webui", row_id=1, addressed=True, reply_reasoning=pinned))
    pending.record(PendingInput(2, "second", "webui", row_id=2, addressed=True, reply_reasoning=other))
    pending.record(PendingInput(3, "recovered", "webui", row_id=3, addressed=True, recovered=True))
    pending.record(PendingInput(4, "notice", "webui", row_id=4, kind="event"))
    manager.update(SCOPE, "demo", "high")
    assert pending.reply_reasoning == other
    first = pending.reply_input(frozenset({1, 3, 4}))
    assert first and first.reply_reasoning == pinned.model_copy(update={"effort": "high"})
    assert pending.reply_input(frozenset({3, 4})) is None
    rest = pending.remaining(frozenset({1, 3}), None)
    assert rest and rest.reply_reasoning == other
    manager.update(SCOPE, "backup", "high")
    rest = pending.remaining(frozenset({1, 3, 4}), None)
    assert rest and rest.reply_reasoning == other.model_copy(update={"effort": "high"})


@pytest.mark.parametrize("choice", [None, "auto", "model", "off"])
def test_disabled_jev_cannot_override_config_or_explicit_selection(choice):
    client = _client(reply_reasoning_auto=False)
    manager = ReplyReasoning(PrefrontalCortex(SimpleNamespace()))
    pref = ReplyPreference(model_id="demo", effort=choice) if choice else None
    with manager.turn(SCOPE, client, pref) as plan:
        assert plan is None
        for n in (1, 6):
            options = manager.options(SCOPE, client, n, None)
            level = client._build_kwargs(MESSAGES, options)["extra_body"]["reasoning_effort"]
            assert level == ("none" if choice == "off" else "medium")


def test_local_automatic_effort_can_run_without_changing_model_defaults_or_pending_selection():
    client = _client(reply_reasoning_auto=False)
    pfc = PrefrontalCortex(SimpleNamespace())
    manager = ReplyReasoning(pfc)
    pref = ReplyPreference(model_id="demo", effort="session_auto", use_model=True)
    pending = PendingSignal()
    pending.record(PendingInput(1, "queued", "webui", row_id=1, addressed=True, reply_reasoning=pref))
    pfc._pending_signals[SCOPE] = pending
    with manager.turn(SCOPE, client, pref) as plan:
        assert plan is not None
        plan.suggestion = "low"
        assert manager.options(SCOPE, client, 1, None)["_reply_effort"].effort == "low"
        manager.update(SCOPE, "demo", "high")
        assert manager.options(SCOPE, client, 1, None)["_reply_effort"].effort == "high"
        manager.update(SCOPE, "demo", None)
        assert manager.options(SCOPE, client, 1, None) is None
        assert pending.reply_reasoning == ReplyPreference(model_id="demo", effort="inherit", use_model=True)
    assert not client.config.reply_reasoning_auto
    with manager.turn(SCOPE, client, pending.reply_reasoning) as inherited:
        assert inherited is None
