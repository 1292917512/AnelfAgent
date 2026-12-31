"""动态执行事实的隔离、通知消费和缓存前缀纪律。"""

import asyncio
import inspect
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from helpers.think_loop_fakes import FakeMind, FakePFC, run_think_loop, tool_result

from agent.context.message_schema import normalize_for_send
from agent.context.observation import emit_context_summary, observe_preparation
from agent.mind.background.context import background_context
from agent.mind.background.tasks import BackgroundTaskRegistry
from agent.mind.execution.state import ThinkMode
from core.conversation_scope import bind_scope, reset_scope


async def test_preparation_observer_preserves_signature_messages_and_event_order(monkeypatch):
    events = []
    messages = [{"role": "system", "content": "稳定前缀", "_layer": "stable"},
                {"role": "user", "content": "原始消息", "_layer": "conversation"},
                {"role": "system", "content": "召回证据", "_layer": "memory"}]
    before = deepcopy(messages)
    wire = normalize_for_send(messages)
    marker = object()

    async def emit(event, payload):
        events.append(payload["status"])

    async def prepare(mind, conversation_list, anything, *, lean):
        assert mind is marker and conversation_list is messages and anything is None and lean
        events.append("prepare")
        return messages

    monkeypatch.setattr("agent.context.observation.event_bus.emit", emit)
    observed = observe_preparation(prepare)
    assert inspect.iscoroutinefunction(observed)
    assert inspect.signature(observed) == inspect.signature(prepare)
    assert await observed(marker, messages, None, lean=True) is messages
    assert events == ["running", "prepare", "done"]
    assert messages == before and normalize_for_send(messages) == wire


@pytest.mark.parametrize("error", [ValueError("invalid input"), asyncio.CancelledError("stop")])
async def test_preparation_failure_is_observed_without_replacing_exception(monkeypatch, error):
    emit = AsyncMock()
    monkeypatch.setattr("agent.context.observation.event_bus.emit", emit)

    @observe_preparation
    async def prepare():
        raise error

    with pytest.raises(type(error)) as caught:
        await prepare()
    assert caught.value is error
    assert [call.args[1]["status"] for call in emit.await_args_list] == [
        "running", "interrupted" if isinstance(error, asyncio.CancelledError) else "error"]


@pytest.mark.parametrize("running", [True, False])
async def test_reply_entry_applies_only_running_channel_recall_default(monkeypatch, running):
    from agent.channel.channel_types import ChannelStatus
    from agent.channel.reply_policy import ReplyPolicy
    from agent.llm import LLMClient, LLMClientConfig
    from agent.llm.reply_reasoning import ReplyPreference
    from agent.memory.recall_policy import RecallPolicy, current_recall_policy, default_recall_policy, has_recall_turn
    from agent.messages.everything import Everything
    from agent.mind.execution.reply import reply_loop
    from agent.mind.reply_reasoning import ReplyReasoning

    preference = ReplyPreference(model_id="demo", effort="off")
    client = LLMClient(LLMClientConfig(name="demo", model="test", supports_reasoning=True,
                                       thinking={"param": "thinking.type", "on": "enabled", "off": "disabled"}))
    anything = Everything(adapter_key="game", uid=1, text_content="检查附近状态", reply_reasoning=preference)
    scope = anything.entity_scope
    policy = RecallPolicy(level="off", background=False)
    channel = SimpleNamespace(status=ChannelStatus.RUNNING if running else ChannelStatus.STOPPED,
                              reply_policy=ReplyPolicy(recall_policy=policy))
    manager = SimpleNamespace(get=lambda key: channel if key == "game" else None)
    monkeypatch.setattr("agent.channel.manager.get_channel_manager", lambda: manager)
    expected = policy if running else default_recall_policy()
    async def collect(mind, **kwargs):
        assert current_recall_policy(scope) == expected
        return [{"role": "system", "content": "固定前缀"}]
    async def execute(*args, **kwargs):
        assert current_recall_policy(scope) == expected
        assert kwargs["base_messages"] == [{"role": "system", "content": "固定前缀"}]
        assert kwargs["push_watermark"] == 0
        assert mind.reply_reasoning.options(scope, client, 1, kwargs.get("options")) == {"_reply_effort": preference}
    loop = AsyncMock(side_effect=execute)
    monkeypatch.setattr("agent.mind.execution.reply.think_loop", loop)
    monkeypatch.setattr("agent.mind.recall.coordinator.prepare_recollection", collect)
    mind = SimpleNamespace(config=SimpleNamespace(max_tool_iterations=5),
                           models=SimpleNamespace(llm=client), pfc=FakePFC(),
                           tool_assembly=SimpleNamespace(get_active_tool_schemas=AsyncMock(return_value=[]),
                                                        clear_dynamic_tools=Mock()))
    mind.reply_reasoning = ReplyReasoning(mind.pfc)
    await reply_loop(mind, anything, adapter_key="game")
    assert mind.reply_reasoning.options(scope, client, 1, None) is None
    loop.assert_awaited_once()
    assert not has_recall_turn(scope)


def test_background_summary_is_bounded_and_scope_local():
    registry = BackgroundTaskRegistry()
    for i in range(10):
        registry.register("user_qq:1", "delegation", f"任务 {i} " + "长" * 1000)
    registry.register("user_telegram:1", "shell", "另一个频道的机密任务")
    text = background_context(registry, "user_qq:1")
    assert text.count("[task_id:") == 8
    assert "另有 2 项" in text
    assert "机密任务" not in text
    assert len(text) < 2500
    assert background_context(registry, "") == ""


async def test_observation_does_not_consume_completion():
    registry = BackgroundTaskRegistry()
    task = registry.register("user_qq:1", "delegation", "核对状态")
    background_context(registry, "user_qq:1")
    with registry.reserve_results("user_qq:1", (task,)):
        registry.complete(task, False, "读取失败，需要修正路径")
        assert "读取失败" in background_context(registry, "user_qq:1")
        result = await registry.wait_any("user_qq:1", timeout=0)
    assert len(result.completions) == 1
    assert result.completions[0].success is False


async def test_task_updates_only_change_dynamic_tail(anything):
    mind = FakeMind(rounds=[tool_result("", ["recall"]), tool_result("", ["end_reply"])])
    mind.background_tasks = BackgroundTaskRegistry()
    mind.background_tasks.register("user_test:1", "delegation", "子任务仍在运行")
    base = [{"role": "system", "content": "稳定前缀", "_layer": "stable"},
            {"role": "user", "content": "历史内容", "_layer": "conversation"}]
    original = deepcopy(base)
    token = bind_scope("user_test:1")
    try:
        await run_think_loop(mind, anything=anything, base_messages=base)
    finally:
        reset_scope(token)
    assert base == original
    for messages in mind.sent_messages:
        assert messages[:len(base)] == original
        assert "子任务仍在运行" in messages[-1]["content"]
        assert all("子任务仍在运行" not in str(msg) for msg in messages[:-1])


async def test_context_observation_reports_actual_blocks_without_mutating_messages(monkeypatch):
    emit = AsyncMock()
    monkeypatch.setattr("agent.context.observation.event_bus.emit", emit)
    messages = [{"role": "system", "_layer": "stable", "content": "稳定前缀"},
                {"role": "system", "_layer": "relation", "content": "[uid:42][topic:review] 关联证据"},
                {"role": "system", "_layer": "memory", "content": "[相关技能] review-check",
                 "_source": {"origin": "skill_match"}}]
    original = deepcopy(messages)
    await emit_context_summary(messages, 42)
    payload = emit.call_args.args[1]
    assert messages == original
    assert [block["layer"] for block in payload["blocks"]] == ["relation", "memory"]
    assert payload["duration_ms"] == 42
    assert payload["block_count"] == 2
    assert payload["blocks"][1]["label"] == "技能匹配"
    assert normalize_for_send(messages) == normalize_for_send([
        {key: value for key, value in msg.items() if key != "_source"} for msg in original
    ])


async def test_repeated_failures_do_not_report_success():
    mind = FakeMind(rounds=[tool_result("", ["recall"]) for _ in range(3)])
    mind.tool_results["recall"] = '{"error":"检索不可用","retryable":false}'
    completion = {}
    await run_think_loop(mind, mode=ThinkMode.REFLECT, completion=completion)
    assert completion["reason"] == "failed"


@pytest.mark.parametrize("snapshot", [True, False])
async def test_snapshot_isolates_live_context_and_keeps_execution_status(monkeypatch, snapshot):
    from agent.mind.execution import round_context

    mind = FakeMind(rounds=[tool_result("", ["end_reply"])])
    live = AsyncMock(return_value=[{"role": "system", "content": "实时感知"}])
    tasks = Mock(return_value="后台进度")
    monkeypatch.setattr(round_context, "collect_provider_messages", live)
    monkeypatch.setattr(round_context, "background_context", tasks)
    monkeypatch.setattr(round_context, "effective_mode", lambda scope: "read-only")
    await run_think_loop(mind, mode=ThinkMode.REFLECT, snapshot_tools=("end_reply",) if snapshot else None)
    assert live.await_count == tasks.call_count == int(not snapshot)
    assert ("实时感知" in str(mind.sent_messages)) is not snapshot
    assert ("后台进度" in str(mind.sent_messages)) is not snapshot
    assert "长期记忆只读" in str(mind.sent_messages)
    assert "end_reply" in str(mind.sent_messages)


async def test_skill_review_evidence_only_counts_current_round(anything):
    from agent.skills.background_review import needs_review
    from core.event_bus import EVENT_AFTER_REPLY, event_bus
    events = []
    async def collect(payload):
        events.append(payload)
    event_bus.on(EVENT_AFTER_REPLY, collect, owner="test-review-evidence")
    history = [{"role": "assistant", "tool_calls": [
        {"id": f"old-{i}", "function": {"name": "read_file", "arguments": "{}"}} for i in range(5)
    ]}, *[{"role": "tool", "tool_call_id": f"old-{i}", "content": "ok"} for i in range(5)]]
    mind = FakeMind(rounds=[tool_result("", ["end_reply"])])
    try:
        await run_think_loop(mind, anything=anything, base_messages=history)
    finally:
        event_bus.off_by_owner("test-review-evidence")
    assert events
    assert all(item["name"] != "read_file" for item in events[-1]["executed_tools"])
    assert not needs_review(events[-1])


@pytest.mark.parametrize("finish", [True, False])
async def test_reply_hands_order_to_skill_review_only_on_completion(anything, finish):
    from agent.hooks_llm.runtime import HookRuntime
    from agent.skills.background_review import SkillReviewer
    from core.event_bus import EVENT_AFTER_REPLY, event_bus

    mind = FakeMind(rounds=[
        tool_result("", ["inspect_input"]), tool_result("", ["convert_input"]),
        tool_result("", ["verify_output"]), tool_result("", ["end_reply"], '{"silent":true}'),
    ])
    mind.reflect = AsyncMock(return_value="done")
    reviewer = SkillReviewer(mind, SimpleNamespace(), SimpleNamespace(match_surface=lambda **kwargs: []))
    runtime = HookRuntime(mind)
    events = []

    async def collect(payload):
        events.append(payload)

    event_bus.on(EVENT_AFTER_REPLY, collect, owner="test:review-order")
    reviewer.start()
    runtime.start()
    completion = {}
    try:
        await run_think_loop(mind, anything=anything, completion=completion, safety_limit=4 if finish else 3)
        await runtime.executor.drain()
    finally:
        runtime.stop()
        reviewer.stop()
        event_bus.off_by_owner("test:review-order")
    event, = events
    assert completion["tools"] == mind.tool_assembly.schemas
    if finish:
        expected = tuple(tool["function"]["name"] for tool in completion["tools"])
        assert event["tool_order"] == expected and event["tools"] is None
        mind.reflect.assert_awaited_once()
        args = mind.reflect.await_args
        assert args.args[0][:-1] == event["messages"]
        assert args.kwargs["preferred_tool_order"] == expected
        assert set(args.kwargs["snapshot_tools"]) == {
            "end_reply", "get_skill", "search_skills", "create_skill", "update_skill", "merge_skills",
        }
        assert not args.kwargs["allow_output_tools"]
        assert "inherited_tools" not in args.kwargs
    else:
        assert event["reason"] == "budget_exhausted" and not event["messages"]
        assert "tool_order" not in event
        mind.reflect.assert_not_awaited()


async def test_old_hook_results_leave_dynamic_tail_but_remain_queryable(monkeypatch):
    registry = BackgroundTaskRegistry()
    task_id = registry.register("user_qq:1", "llm_hook", "review")
    registry.complete(task_id, False, "old failure")
    finished = registry.completed("user_qq:1")[0].finished_at
    monkeypatch.setattr("agent.mind.background.context.time.time", lambda: finished + 301)
    assert background_context(registry, "user_qq:1") == ""
    assert (await registry.read_task_output("user_qq:1", task_id))["summary"] == "old failure"

@pytest.mark.parametrize("outcome", ["complete", "timeout", "cancel"])
async def test_reply_clock_covers_jev_and_finishes_on_all_paths(monkeypatch, outcome):
    from agent.judgment import JudgmentReport, JudgmentSource
    from agent.llm import LLMClient, LLMClientConfig
    from agent.llm.reasoning import standard_thinking
    from agent.memory import recall_routing as routing
    from agent.messages.everything import Everything
    from agent.mind.execution.reply import reply_loop
    from agent.mind.reply_reasoning import ReplyReasoning
    from core.activity import EVENT_ACTIVITY_FINISHED, EVENT_ACTIVITY_STARTED
    from core.event_bus import event_bus
    from core.hooks import EVENT_HOOK_EXECUTION

    client = LLMClient(LLMClientConfig(name="demo", model="test", supports_reasoning=True,
        thinking=standard_thinking(("low", "high")), reply_reasoning_auto=True))
    anything = Everything(adapter_key="webui", uid="demo", text_content="你好", adapter_message_id="request-7")
    mind = SimpleNamespace(config=SimpleNamespace(max_tool_iterations=5),
                           models=SimpleNamespace(llm=client), pfc=FakePFC(),
                           tool_assembly=SimpleNamespace(get_active_tool_schemas=AsyncMock(return_value=[]),
                                                        clear_dynamic_tools=Mock()))
    mind.reply_reasoning = ReplyReasoning(mind.pfc)
    starts, finishes, hooks = [], [], []
    judgment_clock = Mock(return_value=0.0)
    monkeypatch.setattr(routing, "time", SimpleNamespace(time=routing.time.time, perf_counter=judgment_clock))

    async def invoke(_state, questions, **_kwargs):
        assert "reply_effort" in questions and starts and not finishes
        judgment_clock.return_value = 0.012
        if outcome == "timeout":
            raise TimeoutError
        if outcome == "cancel":
            raise asyncio.CancelledError
        return JudgmentReport(source=JudgmentSource.TYPESAFE, answers={})

    async def prepare(mind, *, anything, reply_effort):
        messages = [{"role": "user", "content": "你好", "_source": {"origin": "conversation", "id": 72, "ts_ns": 10}}]
        await routing.route_recall(messages, anything.entity_scope, reply_effort=reply_effort)
        return messages

    async def execute(*args, **kwargs):
        assert kwargs["start_time"] == starts[0]["started_at"] <= hooks[-1]["started_at"]
        assert kwargs["activity"].through_message_id == 72

    loop = AsyncMock(side_effect=execute)
    judge = AsyncMock(side_effect=invoke)
    monkeypatch.setattr(routing, "load_config", lambda: SimpleNamespace(enabled=True, native_configured=True, timeout=5, model="native"))
    monkeypatch.setattr(routing, "get_judgment_engine", lambda: SimpleNamespace(judge=judge))
    monkeypatch.setattr("agent.mind.execution.reply.think_loop", loop)
    monkeypatch.setattr("agent.mind.recall.coordinator.prepare_recollection", prepare)
    owner = "test:jev-reply-clock"
    for event, rows in [(EVENT_ACTIVITY_STARTED, starts), (EVENT_ACTIVITY_FINISHED, finishes), (EVENT_HOOK_EXECUTION, hooks)]:
        event_bus.on(event, AsyncMock(side_effect=rows.append), owner=owner)
    try:
        if outcome == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await reply_loop(mind, anything)
            loop.assert_not_awaited()
        else:
            await reply_loop(mind, anything)
            loop.assert_awaited_once()
    finally:
        event_bus.off_by_owner(owner)
        await client.close()
    judge.assert_awaited_once()
    assert starts[0]["message_id"] == "request-7"
    assert len(finishes) == 1 and finishes[0]["turn_id"] == starts[0]["turn_id"]
    assert finishes[0]["status"] == ("cancelled" if outcome == "cancel" else "completed")
    assert hooks[-1]["judgments"][0]["duration_ms"] == 12
    assert hooks[-1]["status"] != "running"
