"""主周期决策执行：所有主决策串行，心跳在决策边界向用户消息让路。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from agent.messages import build_entity_scope
from agent.messages.presets import MessageGroupUser, MessageUser
from agent.mind import cycle as cycle_mod
from agent.mind.autonomous import Decision, DecisionType, MindTask, PendingMessage, SituationContext, TaskType
from agent.mind.prefrontal_cortex import PrefrontalCortex


class _PendingQueue:
    def __init__(self) -> None:
        self.empty = True

    def is_empty(self) -> bool:
        return self.empty


def _fake_mind() -> Any:
    """最小 Mind 替身：只覆盖 execute_decisions 触达的字段。"""
    return SimpleNamespace(
        _reflecting=False,
        _active_scopes=set(),
        _auto_cycle_retry=0,
        set_phase=lambda phase: None,
        _schedule_next_cycle=lambda reason, **kwargs: None,
        driver=SimpleNamespace(request_cycle=Mock()),
        heartbeat_engine=SimpleNamespace(),
        _reply_idle_event=asyncio.Event(),
        tool_assembly=SimpleNamespace(clear_when_idle=Mock()),
        pfc=SimpleNamespace(
            peek_general_tasks=lambda: [],
            get_pending_signal=lambda scope: None,
            acknowledge_general_tasks=Mock(),
            has_pending_tasks=lambda: False,
            pending_user=_PendingQueue(),
            pending_group=_PendingQueue(),
        ),
    )


@pytest.fixture
def inbox_mind(monkeypatch: pytest.MonkeyPatch) -> Any:
    mind = _fake_mind()
    entity = SimpleNamespace(add_conversations_num=lambda: 0, personality={}, uid=0)
    mind.pfc = PrefrontalCortex(SimpleNamespace(get_anything=AsyncMock(return_value=entity)))
    mind._schedule_next_cycle = Mock()
    monkeypatch.setattr(cycle_mod, "active_goal_lines", AsyncMock(return_value=["计划"]))
    monkeypatch.setattr(cycle_mod, "gather_situation", AsyncMock())
    return mind


@pytest.fixture(autouse=True)
def _isolate_events(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cycle_mod.event_bus, "emit", AsyncMock())
    monkeypatch.setattr(cycle_mod, "_hb_write", lambda **kwargs: None)
    monkeypatch.setattr(cycle_mod, "execute_safely", AsyncMock(return_value=True))


@pytest.mark.parametrize("heartbeat", [False, True])
async def test_decisions_execute_inline_and_serially(monkeypatch, heartbeat: bool) -> None:
    mind = _fake_mind()
    events: list[str] = []
    active = 0
    max_active = 0

    async def _safe(_mind, decision: Decision) -> bool:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        events.append(f"start:{decision.type.value}")
        await asyncio.sleep(0)
        events.append(f"end:{decision.type.value}")
        active -= 1
        return True

    monkeypatch.setattr(cycle_mod, "execute_safely", _safe)
    decisions = [
        Decision(type=DecisionType.PLAN, content="规划", priority=5),
        Decision(type=DecisionType.REPLY, target="user_webui:u1", priority=10),
    ]
    await cycle_mod.execute_decisions(
        mind, {}, SituationContext(), decisions, is_heartbeat=heartbeat,
    )

    assert events == ["start:reply", "end:reply", "start:plan", "end:plan"]
    assert max_active == 1


async def test_heartbeat_yields_to_new_message_between_decisions(monkeypatch) -> None:
    mind = _fake_mind()
    executed: list[str] = []

    async def _safe(_mind, decision: Decision) -> bool:
        executed.append(decision.type.value)
        mind.pfc.pending_user.empty = False
        return True

    monkeypatch.setattr(cycle_mod, "execute_safely", _safe)
    decisions = [
        Decision(type=DecisionType.REPLY, target="user_webui:u1", priority=10),
        Decision(type=DecisionType.PLAN, content="自主规划", priority=5),
    ]
    await cycle_mod.execute_decisions(
        mind, {}, SituationContext(), decisions, is_heartbeat=True,
    )

    assert executed == [DecisionType.REPLY.value]
    mind.driver.request_cycle.assert_called_once_with()
    mind.pfc.acknowledge_general_tasks.assert_not_called()


async def test_heartbeat_with_general_tasks_finishes_batch_before_ack(monkeypatch) -> None:
    mind = _fake_mind()
    task = MindTask(task_type=TaskType.SELF_TASK, task_key="existing")
    executed: list[str] = []

    async def _safe(_mind, decision: Decision) -> bool:
        executed.append(decision.type.value)
        mind.pfc.pending_user.empty = False
        return True

    monkeypatch.setattr(cycle_mod, "execute_safely", _safe)
    decisions = [
        Decision(type=DecisionType.REPLY, target="user_webui:u1", priority=10),
        Decision(type=DecisionType.PLAN, content="自主规划", priority=5),
    ]
    await cycle_mod.execute_decisions(
        mind, {}, SituationContext(pending_tasks=[task]), decisions, is_heartbeat=True,
    )

    assert executed == [DecisionType.REPLY.value, DecisionType.PLAN.value]
    mind.driver.request_cycle.assert_not_called()
    mind.pfc.acknowledge_general_tasks.assert_called_once_with({"existing"})


async def test_heartbeat_filters_reflect_while_reflecting(monkeypatch) -> None:
    mind = _fake_mind()
    mind._reflecting = True
    scheduled: list[str] = []

    async def _safe(_mind, decision: Decision) -> bool:
        scheduled.append(decision.type.value)
        return True

    monkeypatch.setattr(cycle_mod, "execute_safely", _safe)
    decisions = [
        Decision(type=DecisionType.REFLECT, reason="重复反思", priority=5),
        Decision(type=DecisionType.REPLY, target="user_webui:u1", priority=10),
    ]
    await cycle_mod.execute_decisions(
        mind, {}, SituationContext(), decisions, is_heartbeat=True,
    )
    assert scheduled == [DecisionType.REPLY.value]


class TestMessageCycleToolActionGuard:
    async def test_suppressed_action_preserves_general_work_until_next_cycle(self) -> None:
        mind = _fake_mind()
        mind.pfc = PrefrontalCortex(SimpleNamespace())
        mind._schedule_next_cycle = Mock()
        task = MindTask(task_type=TaskType.SELF_TASK, preview="备份配置")
        mind.pfc.add_general_task(task)
        situation = SituationContext(
            pending_messages=[PendingMessage(scope="user_qq:u1", preview="你好", adapter_key="qq")],
            pending_tasks=[task],
        )
        reply = Decision(type=DecisionType.REPLY, target="user_qq:u1", priority=10)
        action = Decision(type=DecisionType.TOOL_ACTION, content=task.preview, priority=5)
        await cycle_mod.execute_decisions(mind, {}, situation, [reply, action])
        assert mind.pfc.peek_general_tasks() == [task]
        mind._schedule_next_cycle.assert_called_once()
        cycle_mod.execute_safely.assert_awaited_once_with(mind, reply)

        # 下一轮从保留的待办重新决策，完成后才确认消费。
        await cycle_mod.execute_decisions(
            mind, {}, SituationContext(pending_tasks=mind.pfc.peek_general_tasks()), [action],
        )
        assert not mind.pfc.has_pending_tasks()
        assert cycle_mod.execute_safely.await_count == 2
        cycle_mod.execute_safely.assert_awaited_with(mind, action)
        mind._schedule_next_cycle.assert_called_once()

    async def test_message_cycle_never_runs_parallel_tool_action(self) -> None:
        """同一用户指令不得同时进入 REPLY 与 TOOL_ACTION 两条工具循环。"""
        mind = _fake_mind()
        situation = SituationContext(pending_messages=[
            PendingMessage(scope="group_wcauto:g1", preview="测试全部消息类型",
                           adapter_key="wcauto"),
        ])
        decisions = [
            Decision(type=DecisionType.REPLY, target="group_wcauto:g1", priority=10),
            Decision(type=DecisionType.TOOL_ACTION, target="group_wcauto:g1",
                     content="测试全部消息类型", priority=9),
        ]
        await cycle_mod.execute_decisions(
            mind, {}, situation, decisions, is_heartbeat=False,
        )
        assert cycle_mod.execute_safely.await_count == 1
        decision = cycle_mod.execute_safely.await_args.args[1]
        assert decision.type == DecisionType.REPLY

    async def test_heartbeat_keeps_autonomous_tool_action(self) -> None:
        """心跳周期不受聊天守卫影响，自主 TOOL_ACTION 仍在主 Driver 内执行。"""
        mind = _fake_mind()
        situation = SituationContext(pending_messages=[
            PendingMessage(scope="user_qq:u1", preview="帮我查一下", adapter_key="qq"),
        ])
        decisions = [
            Decision(type=DecisionType.REPLY, target="user_qq:u1", priority=10),
            Decision(type=DecisionType.TOOL_ACTION, content="自主维护", priority=5),
        ]
        await cycle_mod.execute_decisions(
            mind, {}, situation, decisions, is_heartbeat=True,
        )
        assert cycle_mod.execute_safely.await_count == 2
        executed = [call.args[1].type for call in cycle_mod.execute_safely.await_args_list]
        assert executed == [DecisionType.REPLY, DecisionType.TOOL_ACTION]


@pytest.mark.parametrize("heartbeat", [False, True])
async def test_direct_channel_owns_request_and_preserves_background_work(monkeypatch, heartbeat: bool) -> None:
    from agent.channel.reply_policy import ReplyPolicy

    monkeypatch.setattr("agent.channel.reply_policy.get_reply_policy",
                        lambda adapter: ReplyPolicy(direct_reply=adapter == "game"))
    mind = _fake_mind()
    monkeypatch.setattr(cycle_mod, "gather_situation", AsyncMock(side_effect=AssertionError("must not decide the same game request again")))
    monkeypatch.setattr(cycle_mod, "active_goal_lines", AsyncMock(side_effect=AssertionError("unrelated goals must not delay the request")))
    mind.pfc.peek_all_tasks = lambda: [("group_game:local", "player", "local", "制作工具"),
                                     ("user_webui:other", "other", "", "其他请求")]
    mind.pfc.has_pending_scope = lambda target: any(scope == target for scope, *_ in mind.pfc.peek_all_tasks())
    mind.pfc.get_adapter_key = lambda scope: "game" if scope.startswith("group_game:") else "webui"
    mind.pfc.peek_general_tasks = lambda: ["unrelated task"]
    mind.pfc.pending_analysis = ["unrelated profile"]
    mind.pfc.acknowledge_general_tasks = Mock()
    await cycle_mod.run_cycle(mind, {}, is_heartbeat=heartbeat)
    assert [call.args[1].target for call in cycle_mod.execute_safely.await_args_list] == [
        "group_game:local", "user_webui:other"]
    assert all(call.args[1].type == DecisionType.REPLY for call in cycle_mod.execute_safely.await_args_list)
    mind.pfc.acknowledge_general_tasks.assert_not_called()


@pytest.mark.parametrize("targets", [["user_webui:missing"], [None], ["qq:1", "user_qq:1", "bogus"]])
async def test_invalid_or_duplicate_meta_targets_cover_real_pending_once(monkeypatch, targets):
    mind = _fake_mind()
    mind.pfc = PrefrontalCortex(SimpleNamespace())
    scopes = [build_entity_scope("group", adapter, "1") for adapter in ("qq", "telegram")]
    for scope in scopes:
        mind.pfc.pending_group.append(scope)
    situation = SituationContext(pending_messages=[PendingMessage(scope=scope, preview="待处理") for scope in scopes],
                                 active_goals=["existing goal"])
    monkeypatch.setattr(cycle_mod, "active_goal_lines", AsyncMock(return_value=situation.active_goals))
    monkeypatch.setattr(cycle_mod, "gather_situation", AsyncMock())
    monkeypatch.setattr(cycle_mod, "think_and_decide", AsyncMock(return_value=[
        Decision(type=DecisionType.REPLY, target=target) for target in targets]))
    from agent.mind.decisions import execute_decision

    async def consume(_mind, decision):
        assert decision.target in scopes
        _mind.pfc.consume_scope_task(decision.target)
        return True

    # 驱动真实周期，检查调度规范化；模型与实际回复作为边界替身。
    monkeypatch.setattr(cycle_mod, "execute_safely", consume)
    mind._schedule_next_cycle = Mock()
    end = {}
    await cycle_mod.run_cycle(mind, end)
    assert end["decisions_executed"] == ["reply", "reply"]
    assert end["decisions_failed"] == []
    assert not mind.pfc.has_pending_tasks()
    mind._schedule_next_cycle.assert_not_called()
    assert await execute_decision(mind, Decision(type=DecisionType.REPLY, target=scopes[0])) is False


async def test_idle_is_valid_but_does_not_reset_no_progress_backoff():
    mind = _fake_mind()
    mind._auto_cycle_retry = 3
    mind.pfc.has_pending_tasks = lambda: True
    mind._schedule_next_cycle = Mock()
    end = {}
    await cycle_mod.execute_decisions(mind, end, SituationContext(), [Decision(type=DecisionType.IDLE)])
    assert end["decisions_executed"] == ["idle"] and end["decisions_failed"] == []
    assert mind._auto_cycle_retry == 3
    assert mind._schedule_next_cycle.call_args.kwargs == {"backoff": True}


class TestSituationSummary:
    @pytest.mark.parametrize("last", [0.0, 1000.0])
    def test_reflection_is_evidence_driven(self, last: float) -> None:
        summary = SituationContext(
            last_reflect_time=last, current_time=100000.0, is_heartbeat=True,
        ).to_summary()
        assert "不要仅因时间经过而反思" in summary
        assert "建议执行 reflect" not in summary and "999.0 小时" not in summary

    def test_pending_message_renders_to_me_and_kind_markers(self) -> None:
        """态势摘要携带对话性质标记：@我 / 平台推送类别，元决策据此判优先级。"""
        ctx = SituationContext(pending_messages=[
            PendingMessage(scope="group_qq:1", preview="帮我查下天气", group_id="1",
                           adapter_key="qq", to_me=True),
            PendingMessage(scope="group_qq:1", preview="大家周末去哪玩", adapter_key="qq"),
            PendingMessage(scope="user_qq:2", preview="张三赞了你的消息", adapter_key="qq",
                           kind="notification"),
        ])
        summary = ctx.to_summary()
        assert "[@我]" in summary
        assert "[notification]" in summary
        assert "大家周末去哪玩" in summary


async def test_duplicate_reflection_decisions_execute_only_highest_priority() -> None:
    mind = _fake_mind()
    chosen = Decision(type=DecisionType.REFLECT, reason="新证据", priority=9)
    await cycle_mod.execute_decisions(mind, {}, SituationContext(), [
        Decision(type=DecisionType.REFLECT, reason="重复请求", priority=2), chosen,
    ], is_heartbeat=True)
    cycle_mod.execute_safely.assert_awaited_once_with(mind, chosen)


async def test_decision_only_acknowledges_the_observed_tasks() -> None:
    mind = _fake_mind()
    mind.pfc = PrefrontalCortex(SimpleNamespace())
    task = MindTask(task_type=TaskType.PROFILE, preview="画像")
    mind.pfc.add_general_task(task)
    snapshot = SituationContext(pending_tasks=mind.pfc.peek_general_tasks())
    mind.pfc.consume_general_task(0)
    mind.pfc.add_general_task(task)
    await cycle_mod.execute_decisions(mind, {}, snapshot, [Decision(type=DecisionType.IDLE)])
    assert mind.pfc.peek_general_tasks() == [task]
    assert mind.pfc.peek_general_tasks()[0].task_key != snapshot.pending_tasks[0].task_key


async def test_previous_decision_settled_the_next_target(monkeypatch) -> None:
    mind = _fake_mind()
    mind.pfc = PrefrontalCortex(SimpleNamespace())
    targets = ("user_webui:1", "user_qq:2")
    for scope in targets:
        mind.pfc.pending_user.append(scope)

    async def reply(_mind, decision):
        assert decision.target == targets[0]
        for scope in targets:
            assert _mind.pfc.consume_scope_task(scope)
        return True

    monkeypatch.setattr(cycle_mod, "execute_safely", reply)
    end = {}
    decisions = [Decision(type=DecisionType.REPLY, target=scope) for scope in targets]
    await cycle_mod.execute_decisions(mind, end, SituationContext(), decisions)
    assert end["decisions_executed"] == ["reply"] and not end["decisions_failed"]


@pytest.mark.parametrize("stage", ["goals", "meta", "simultaneous", "dispatch"])
async def test_new_input_invalidates_only_undispatched_work(
    inbox_mind: Any, monkeypatch: pytest.MonkeyPatch, stage: str,
) -> None:
    mind = inbox_mind
    pending = MindTask(TaskType.SELF_TASK, preview="检查计划")
    mind.pfc.add_general_task(pending)
    original = mind.pfc.peek_general_tasks()[0].task_key
    user = MessageUser(uid="1", adapter_key="webui", text_content="先核对这条")
    started, cleaned = asyncio.Event(), asyncio.Event()
    action = Decision(type=DecisionType.SELF_TASK)

    async def blocked(*args: object) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            cleaned.set()

    async def decide(*args: object) -> list[Decision]:
        if stage == "simultaneous":
            await mind.pfc.add_task(user)
        return [action]

    async def emit(event: str, payload: dict) -> None:
        if event == cycle_mod.EVENT_THINKING_DECISION:
            await mind.pfc.add_task(user)

    monkeypatch.setattr(cycle_mod, "think_and_decide", blocked if stage == "meta" else decide)
    if stage == "goals":
        monkeypatch.setattr(cycle_mod, "active_goal_lines", blocked)
    if stage == "dispatch":
        monkeypatch.setattr(cycle_mod.event_bus, "emit", emit)

    end: dict[str, Any] = {}
    async with asyncio.timeout(2):
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(cycle_mod.run_cycle(mind, end, is_heartbeat=stage == "meta"))
            if stage in {"goals", "meta"}:
                await started.wait()
                await mind.pfc.add_task(user)
    assert cleaned.is_set() == (stage in {"goals", "meta"})
    assert end["reason"] == "direct_input" and mind.pfc.has_pending_scope(user.entity_scope)
    assert mind.pfc.peek_general_tasks()[0].task_key == original
    mind.driver.request_cycle.assert_called_once_with()
    mind._schedule_next_cycle.assert_not_called()
    cycle_mod.execute_safely.assert_not_awaited()


async def test_targeted_resumes_yield_between_replies_and_keep_other_work(
    inbox_mind: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent.channel.reply_policy import ReplyPolicy

    monkeypatch.setattr("agent.channel.reply_policy.get_reply_policy", lambda adapter: ReplyPolicy(direct_reply=True))
    mind = inbox_mind
    pfc = mind.pfc
    first = build_entity_scope("group", "qq", "room")
    second = build_entity_scope("user", "webui", "other")
    pfc.queue_notification(first, "qq", "定时提醒", ts_ns=10)
    pfc.queue_notification(first, "qq", "后台完成", ts_ns=30)
    pfc.queue_notification(second, "webui", "后台进度", ts_ns=20)
    task = MindTask(TaskType.PROFILE, preview="整理画像")
    pfc.add_general_task(task)
    mention = MessageGroupUser(uid="2", group_id="room2", adapter_key="qq", to_me=True, text_content="新问题")
    order: list[str] = []

    async def execute(_mind: Any, decision: Decision) -> bool:
        assert decision.type == DecisionType.REPLY and decision.target
        assert pfc.consume_scope_task(decision.target)
        if decision.target == first:
            await pfc.add_task(mention)
            await asyncio.sleep(0)
        order.append(decision.target)
        return True

    monkeypatch.setattr(cycle_mod, "execute_safely", execute)
    end: dict[str, Any] = {}
    await cycle_mod.run_cycle(mind, end)
    assert order == [first] and end["decisions_deferred"] == ["reply"]
    assert pfc.has_pending_scope(second)
    await cycle_mod.run_cycle(mind, {})
    await cycle_mod.run_cycle(mind, {})
    assert order == [first, mention.entity_scope, second]
    assert pfc.peek_general_tasks() == [task] and not pfc.pending_scopes()
    cycle_mod.active_goal_lines.assert_not_awaited()
    cycle_mod.gather_situation.assert_not_awaited()


async def test_platform_events_and_background_results_do_not_interrupt_planning(
    inbox_mind: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    mind = inbox_mind
    event = MessageUser(uid="1", adapter_key="qq", text_content="平台公告", message_kind="system")
    await mind.pfc.add_task(event)
    other = build_entity_scope("user", "webui", "other")

    async def decide(_mind: Any, situation: SituationContext) -> list[Decision]:
        assert [m.scope for m in situation.pending_messages] == [event.entity_scope]
        mind.pfc.queue_notification(other, "webui", "结果", ts_ns=100)
        await mind.pfc.add_task(MessageGroupUser(uid="2", group_id="room", adapter_key="qq", text_content="闲聊"))
        await mind.pfc.add_task(MessageUser(uid="2", adapter_key="qq", text_content="平台事件", message_kind="event"))
        return [Decision(type=DecisionType.REPLY, target=event.entity_scope)]

    monkeypatch.setattr(cycle_mod, "think_and_decide", decide)
    end: dict[str, Any] = {}
    await cycle_mod.run_cycle(mind, end)
    assert end["decisions_executed"] == ["reply"] and mind.pfc.has_pending_scope(other)
    cycle_mod.active_goal_lines.assert_awaited_once()
    cycle_mod.gather_situation.assert_awaited_once()
    mind.driver.request_cycle.assert_not_called()
