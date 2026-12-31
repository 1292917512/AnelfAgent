"""自动回复、显式投递、结束边界与跨会话隔离。"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from helpers.think_loop_fakes import (
    FakeMind,
    current_fake_mind,
    end_reply_result,
    run_think_loop,
    text_result,
    tool_result,
)

from agent.channel.delivery import delivery_tags
from agent.messages import MessageUser
from agent.mind.decisions import _build_target_message
from agent.mind.execution.recovery import restore_inbox
from agent.mind.execution.reply import reply_entry, reply_loop
from agent.mind.execution.reply_delivery import ReplyAssessment
from agent.mind.prefrontal_cortex import PrefrontalCortex
from agent.storage.data_center import ConversationData
from agent.storage.sqlite_backend import SqliteBackend
from agent.storage.storage_router import StorageRouter
from core.config import ConfigManager
from core.conversation_scope import bind_scope, reset_scope

_SCOPE = "user_qq:1"


@pytest.mark.parametrize("watermark", [0, 7])
async def test_push_during_preparation_uses_original_watermark(monkeypatch, watermark):
    target = MessageUser(uid="42", adapter_key="qq", text_content="检查进度", to_me=True)
    mind = FakeMind(rounds=[text_result("[SILENT]")])
    mind.push_hub = Mock()
    mind.push_hub.current_seq.return_value = watermark

    async def prepare(*args, **kwargs):
        mind.push_hub.current_seq.return_value = watermark + 1
        mind.push_hub.drain_inflight.return_value = ["第一条进度通知"]
        return [{"role": "user", "content": "检查进度"}]

    monkeypatch.setattr("agent.mind.recall.coordinator.prepare_recollection", prepare)
    await reply_loop(mind, target, completion={})
    mind.push_hub.current_seq.assert_called_once_with(target.entity_scope)
    mind.push_hub.drain_inflight.assert_called_once_with(target.entity_scope, since=watermark)
    assert str(mind.sent_messages[0]).count("第一条进度通知") == 1


@pytest.mark.parametrize("adapter", ["qq", "webui"])
@pytest.mark.parametrize("case,expected", [
    ("sent", "delivered"), ("failed", "unknown"), ("unknown", "unknown"),
    ("interim_failed", "delivered"), ("sent_then_failed", "delivered"), ("silent", "completed"),
    ("auto_failed", "unknown"), ("empty", "unknown"), ("progress_only", "unknown"),
])
async def test_recover_only_unsettled_inputs(sqlite, monkeypatch, sender, adapter, case, expected):
    """投递过程和会话结算分开，重建收件箱时只恢复确实没有结算的原文。"""
    data = ConversationData(StorageRouter(sqlite=sqlite))
    msg = MessageUser(uid="42", adapter_key=adapter, adapter_message_id="m1", text_content="请回复结果", to_me=True)
    scope = msg.entity_scope
    if adapter == "webui":
        assert await sqlite.sessions.reserve(scope, "m1", "x")
    assert await data.add_conversation_record_by_everything(msg)
    row, = await sqlite.pending_replies(0)
    target = _build_target_message(scope)
    target._reply_input_ids = frozenset({row["id"]})
    status = case if case in {"failed", "unknown"} else "sent"
    receipt = {"success": status == "sent", "outcome": status, "delivery": delivery_tags("channel", status, scope)}
    if status != "sent":
        receipt["error"] = "offline"
    rounds = [tool_result("", ["send_message", "end_reply"])]
    if case in {"failed", "unknown"}:
        rounds.append(end_reply_result())
    elif case == "silent":
        rounds = [text_result("[SILENT]")]
    elif case in {"empty", "progress_only"}:
        rounds = [text_result(""), text_result("")]
    elif case == "auto_failed":
        rounds = [text_result("结束")]
    if case in {"interim_failed", "auto_failed"}:
        sender.side_effect = None
        sender.return_value = json.dumps({"success": False, "error": "offline", "outcome": "failed"})
    if case in {"interim_failed", "progress_only"}:
        ConfigManager.set("send_interim_text", True)
        rounds.insert(0, tool_result("正在处理", ["recall"]))

    mind = FakeMind(rounds=rounds, default_text=None, tool_results={"send_message": json.dumps(receipt)})
    if case == "sent_then_failed":
        rounds = [tool_result("", ["send_message"]), RuntimeError("后续模型调用失败")]
        mind.model_invoker.invoke = AsyncMock(side_effect=rounds)
    mind.pfc = PrefrontalCortex(SimpleNamespace(), data)
    mind.conversation_data = data

    async def prepare(mind, anything, conversation_list=None, **kwargs):
        return conversation_list or await data.get_conversation_record_by_everything(anything)

    monkeypatch.setattr("agent.mind.recall.coordinator.prepare_recollection", prepare)
    await sqlite.record_reply_checkpoint(scope, adapter_key=adapter, phase="reply")
    token = current_fake_mind.set(mind)
    completion = {}
    try:
        ok = await reply_entry(mind, target, adapter_key=adapter, completion=completion)
    finally:
        current_fake_mind.reset(token)
    if case == "sent_then_failed":
        assert mind.model_invoker.invoke.await_count == 2 and completion["reason"] == "failed"
    else:
        assert mind.llm_calls == len(rounds)
    assert ok == (expected != "unknown" and case != "sent_then_failed")
    assert bool(completion["delivered_inputs"]) == (expected == "delivered")
    if adapter == "webui":
        assert (await sqlite.sessions.receipt(scope, "m1"))["status"] == expected
    restored = SimpleNamespace(pfc=PrefrontalCortex(SimpleNamespace(), data), conversation_data=data)
    ConfigManager.set("recovery_interrupted_enabled", False)
    await restore_inbox(restored)
    assert (scope in restored.pfc.pending_scopes()) == (expected == "unknown")


def test_missing_send_does_not_reuse_a_previous_confirmation():
    from agent.llm import ToolCall
    from agent.mind.execution.reply_delivery import batch_deliveries_confirmed, observe_send_results

    call = ToolCall(id="tc_0", name="send_message", arguments="{}")
    request = {"role": "assistant", "tool_calls": [{"id": call.id, "function": {"name": call.name}}]}
    receipt = {"role": "tool", "tool_call_id": call.id, "content": json.dumps({
        "success": True, "delivery": delivery_tags("channel", "sent", _SCOPE),
    })}
    ctx = SimpleNamespace(tool_chain=[request, receipt, request], current_scope=_SCOPE)
    from agent.mind.execution.state import RoundState
    state = RoundState()
    assert not batch_deliveries_confirmed(ctx, [call])
    observe_send_results(ctx, state, [call])
    assert not state.delivery.blocked
    ctx.tool_chain.extend([receipt, {"role": "user", "content": "image"}])
    assert batch_deliveries_confirmed(ctx, [call])


@pytest.fixture
def sender(monkeypatch):
    """隔离原生审核；投递编排用例默认获得明确允许的回执。"""
    monkeypatch.setattr("agent.mind.execution.reply_delivery.assess_reply",
                        AsyncMock(return_value=ReplyAssessment(True, "Jev 明确允许投递")))
    async def send(channel_id, target_id, content, **kwargs):
        return json.dumps({"success": True, "delivery": delivery_tags("auto", "sent", target_id)})
    mock = AsyncMock(side_effect=send)
    monkeypatch.setattr("agent.mind.execution.reply_delivery.send_text_to_channel", mock)
    return mock


async def _run(rounds, anything, *, receipt=None, scope=_SCOPE, base=None):
    mind = FakeMind(rounds=rounds, default_text=None, tool_results={
        "send_message": json.dumps(receipt or {"success": True, "delivery": delivery_tags("channel", "sent", scope)}),
    })
    completion = {}
    token = bind_scope(scope)
    try:
        await run_think_loop(mind, anything=anything, completion=completion, base_messages=base)
    finally:
        reset_scope(token)
    return mind, completion


@pytest.mark.parametrize("scope,adapter,session", [
    (_SCOPE, "qq", ""), ("group_qq:1", "qq", ""), ("user_telegram:1", "telegram", ""),
    ("user_webui:web_user#chat_1", "webui", "chat_1"), ("user_feishu:ou_peer#oc_chat", "feishu", "oc_chat"),
])
async def test_plain_final_uses_current_conversation_once(anything, sender, scope, adapter, session):
    mind, completion = await _run([text_result("答案是 42。")], anything, scope=scope)
    sender.assert_awaited_once_with(adapter, scope, "答案是 42。", session_id=session, delivery_mode="auto",
                                    interim=False, reply_to_message_id="")
    assert mind.llm_calls == 1
    assert completion["reason"] == "completed"
    assert "delivery_status:sent" in completion["messages"][-1]["content"]


@pytest.mark.parametrize("ending", [text_result("end_reply()"), text_result("[SILENT]")])
async def test_explicit_end_never_sends_or_recovers(anything, sender, ending):
    mind, completion = await _run([ending], anything)
    assert mind.llm_calls == 1
    assert completion["reason"] == "completed"
    sender.assert_not_awaited()


async def test_end_reply_text_fallback_records_confirmed_delivery(anything, sender):
    """收束正文经审核补投，使用同一真实回执且不追加模型调用。"""
    mind, completion = await _run([tool_result("答案是 42。", ["end_reply"])], anything)
    sender.assert_awaited_once()
    assert sender.await_args.args[2] == "答案是 42。"
    msgs = completion["messages"]
    receipts = [m for m in msgs if m.get("_source", {}).get("origin") == "reply_delivery"]
    assert len(receipts) == 1
    assert "delivery_status:sent" in receipts[0]["content"]
    assert completion["reason"] == "completed" and mind.llm_calls == 1


@pytest.mark.parametrize("status", ["sent", "failed", "unknown", "missing"])
async def test_final_send_can_finish_in_one_model_call_only_after_confirmed_delivery(anything, sender, status):
    receipt = {"success": status == "sent"}
    if status != "missing":
        receipt["delivery"] = delivery_tags("channel", status, _SCOPE)
    mind, completion = await _run([
        tool_result("", ["send_message", "end_reply"]), tool_result("", ["end_reply"]),
    ], anything, receipt=receipt)
    assert mind.llm_calls == (1 if status == "sent" else 2)
    assert mind.executed_tools.count("send_message") == 1
    if status != "missing":
        assert completion["reason"] == ("completed" if status == "sent" else "failed")
        assert completion["delivery_status"] == status
    if status != "sent":
        assert any("未接受同批 end_reply" in str(message.get("content", ""))
                   for message in completion["messages"] if message.get("role") == "system")
        hint = mind.sent_messages[1][-1]["content"]
        if status in {"failed", "unknown"}:
            assert ("最近一次发送失败" if status == "failed" else "重发前先核对目标会话") in hint
        assert "无需为此再查历史" not in hint
    sender.assert_not_awaited()


async def test_end_reply_text_rejected_keeps_text_intact(anything, sender, monkeypatch):
    """Jev 判定不投：不写新会话记录、不改写正文（防伪造前缀诱导幻觉）。"""
    review = AsyncMock(return_value=ReplyAssessment(False, "Jev 明确拦截：内部过程或结束备注"))
    monkeypatch.setattr("agent.mind.execution.reply_delivery.assess_reply", review)
    mind, completion = await _run([tool_result("内部收束说明", ["end_reply"])], anything)
    sender.assert_not_awaited()
    assistants = [
        m for m in completion["messages"]
        if m.get("role") == "assistant" and m.get("content")
    ]
    assert assistants, "未投递正文应保留在执行链中"
    assert all("未投递" not in (m["content"] or "") for m in assistants)
    assert "delivery_status:skipped" in completion["messages"][-1]["content"]
    assert completion["reason"] == "completed" and mind.llm_calls == 1
    assert not any("内部收束说明" in call.args[1]
                   for call in mind.conversation_data.append_context.await_args_list)


async def test_tools_after_end_are_not_executed_and_results_stay_paired(anything, sender):
    mind, completion = await _run([tool_result("已结束", ["end_reply", "send_message", "recall"])], anything)
    assert mind.executed_tools == ["end_reply"]
    messages = completion["messages"]
    calls = [call["id"] for m in messages for call in m.get("tool_calls", [])]
    results = [m for m in messages if m.get("role") == "tool"]
    assert [m["tool_call_id"] for m in results] == calls
    assert all("未执行" in m["content"] for m in results[1:])
    sender.assert_not_awaited()


@pytest.mark.parametrize("interim,final", [(False, True), (True, True), (True, False), (False, False)])
async def test_interim_and_final_switches_are_independent(anything, sender, interim, final):
    ConfigManager.set("send_interim_text", interim)
    ConfigManager.set("send_final_text", final)
    mind, _ = await _run([tool_result("我正在查询", ["recall"]), text_result("查到的结果是 42。")], anything)
    assert mind.executed_tools == ["recall"]
    assert [call.args[2] for call in sender.await_args_list] == (
        (["我正在查询"] if interim else []) + (["查到的结果是 42。"] if final else []))


@pytest.mark.parametrize("status", ["sent", "failed", "unknown"])
async def test_channel_specific_delivery_cannot_end_the_round_without_confirmation(
    anything, sender, status: str,
) -> None:
    from core.entity import EntityRegistry

    tool = "example_channel_send_rich"
    assert EntityRegistry.register_tool(tool, lambda: None, meta={"outbound": True})
    token = bind_scope(_SCOPE)
    try:
        first = tool_result("过程内容", [tool, "end_reply"])
        receipt = {"success": status == "sent", "delivery": delivery_tags("channel", status, _SCOPE)}
        mind = FakeMind(rounds=[first, tool_result("", ["end_reply"])], default_text=None,
                        tool_results={tool: json.dumps(receipt)})
        await run_think_loop(mind, anything=anything)
        assert mind.llm_calls == (1 if status == "sent" else 2)
        if status != "sent":
            assert "未接受同批 end_reply" in str(mind.sent_messages[1])
        sender.assert_not_called()
    finally:
        reset_scope(token)
        EntityRegistry.unregister(tool)


@pytest.mark.parametrize("phase", ["model", "tool", "implicit"])
async def test_arrival_before_wait_is_seen_without_cancelling_the_background_job(
    anything, sender, monkeypatch, phase: str,
) -> None:
    from helpers.think_loop_fakes import FakeModelInvoker

    from agent.mind.background.tasks import BackgroundTaskRegistry

    original = FakeModelInvoker.invoke

    async def invoke(self, *args, **kwargs):
        result = await original(self, *args, **kwargs)
        if self._mind.llm_calls == 1 and phase != "tool":
            self._mind.pfc.message_revision += 1
        return result

    class IncomingMind(FakeMind):
        async def execute_tool(self, tc):
            if tc.name == "recall":
                self.pfc.message_revision += 1
            return await super().execute_tool(tc)

    monkeypatch.setattr(FakeModelInvoker, "invoke", invoke)
    tools = ["recall", "wait_background_tasks"] if phase == "tool" else ["wait_background_tasks"]
    first = text_result("任务已启动。") if phase == "implicit" else tool_result("", tools)
    mind = IncomingMind(rounds=[first, tool_result("", ["end_reply"])], default_text=None)
    mind.background_tasks = BackgroundTaskRegistry()
    task = mind.background_tasks.register(_SCOPE, "delegation", "执行中")
    token = bind_scope(_SCOPE)
    try:
        await asyncio.wait_for(run_think_loop(mind, anything=anything), 2)
        assert mind.llm_calls == 2 and "wait_background_tasks" not in mind.executed_tools
        if phase != "implicit":
            assert "WAIT_DEFERRED" in str(mind.sent_messages[1])
        assert [job.task_id for job in mind.background_tasks.running(_SCOPE)] == [task]
    finally:
        mind.background_tasks.complete(task, True, "done")
        await mind.background_tasks.close()
        reset_scope(token)


async def test_review_overlaps_tools_and_receipt_follows_atomic_batch(anything, sender, monkeypatch):
    ConfigManager.set("send_interim_text", True)
    tool_started = asyncio.Event()
    delivered = asyncio.Event()

    async def assess(*args):
        await tool_started.wait()
        return ReplyAssessment(True, "通过")

    async def send(channel_id, target_id, content, **kwargs):
        delivered.set()
        return json.dumps({"success": True, "delivery": delivery_tags("auto", "sent", target_id)})

    review = AsyncMock(side_effect=assess)
    monkeypatch.setattr("agent.mind.execution.reply_delivery.assess_reply", review)
    sender.side_effect = send

    class ObservedMind(FakeMind):
        async def execute_tool(self, tc):
            tool_started.set()
            await delivered.wait()
            return '{"ok": true}'

    mind = ObservedMind(rounds=[tool_result("马上为你检查。", ["recall"]), tool_result("", ["end_reply"])])
    completion = {}
    token = bind_scope(_SCOPE)
    try:
        await asyncio.wait_for(run_think_loop(mind, anything=anything, completion=completion,
                                             base_messages=[{"role": "user", "content": "帮我检查"}]), 3)
    finally:
        reset_scope(token)
    assert tool_started.is_set()
    assert review.await_args.args[2] == [{"role": "user", "content": "帮我检查"}]
    assert sender.await_args.args[2] == "马上为你检查。"
    messages = completion["messages"]
    call_index = next(i for i, m in enumerate(messages) if m.get("tool_calls"))
    assert messages[call_index + 1]["role"] == "tool"
    assert "delivery_status:sent" in messages[call_index + 2]["content"]


@pytest.mark.parametrize("completion_timing", ["waiting", "during_delivery"])
async def test_waiting_progress_is_delivered_before_join_and_final_after_completion(anything, sender, sqlite, monkeypatch, completion_timing):
    from agent.channel import output_tools
    from agent.channel.channel_types import ChannelStatus
    from agent.mind.background.tasks import BackgroundTaskRegistry
    from agent.storage.data_center import ConversationData
    from agent.storage.storage_router import StorageDomain, StorageRouter

    ConfigManager.set("send_interim_text", True)
    mind = FakeMind(rounds=[text_result("任务已启动，正在等结果。"), text_result("任务结果是 42。")], default_text=None)
    data = ConversationData(StorageRouter(sqlite=sqlite))
    await sqlite._ensure_init()
    mind.conversation_data = data
    anything.scope_type, anything.scope_id = "user", "qq:1"
    channel = SimpleNamespace(status=ChannelStatus.RUNNING, send_text=AsyncMock(return_value={"ok": True}),
                              conversation_scope_for_target=lambda tid, ct: None)
    monkeypatch.setattr(output_tools, "_get_channel", lambda cid: channel if cid == "qq" else None)
    monkeypatch.setattr(output_tools, "_speak_if_on_call", AsyncMock(return_value=""))
    monkeypatch.setattr(output_tools, "conversation_data_port", SimpleNamespace(bound=True, get=lambda: data))
    monkeypatch.setattr("agent.channel.outbound_guard._recent", {})
    sender.side_effect = output_tools.send_text_to_channel
    mind.background_tasks = BackgroundTaskRegistry()
    task_id = mind.background_tasks.register(_SCOPE, "delegation", "计算")
    notified = asyncio.Event()

    async def notify_completion(scope, description, summary, success):
        await data.router.append(StorageDomain.CONVERSATION, scope_type="user", scope_id="qq:1",
                                 role="system", content="[后台任务完成] " + summary)
        notified.set()
    mind.background_tasks.set_unclaimed_callback(notify_completion)

    async def complete():
        if completion_timing == "during_delivery":
            return
        while not mind.background_tasks._wait_targets.get(_SCOPE):
            await asyncio.sleep(0.005)
        assert sender.await_args.args[2] == "任务已启动，正在等结果。"
        mind.background_tasks.complete(task_id, True, "42")

    if completion_timing == "during_delivery":
        async def send_and_complete(*args, **kwargs):
            receipt = await output_tools.send_text_to_channel(*args, **kwargs)
            mind.background_tasks.complete(task_id, True, "42")
            await notified.wait()
            return receipt
        sender.side_effect = send_and_complete

    token = bind_scope(_SCOPE)
    finisher = asyncio.create_task(complete())
    try:
        await asyncio.wait_for(run_think_loop(mind, anything=anything), 3)
        await asyncio.wait_for(finisher, 1)
    finally:
        if not finisher.done():
            finisher.cancel()
        await asyncio.gather(finisher, return_exceptions=True)
        reset_scope(token)
    assert [call.args[2] for call in sender.await_args_list] == ["任务已启动，正在等结果。", "任务结果是 42。"]
    assert any("42" in m.get("content", "") for m in mind.sent_messages[1])
    assert channel.send_text.await_count == 2
    rows = await sqlite.fetch_live_conversation(scope_type="user", scope_id="qq:1", limit=10)
    assert [row["content"] for row in rows if row["role"] == "assistant"] == ["任务已启动，正在等结果。", "任务结果是 42。"]


@pytest.mark.parametrize("mode", ["reply", "reflect"])
async def test_end_output_and_internal_boundaries_with_interim_enabled(anything, sender, mode):
    from agent.mind.execution.state import ThinkMode

    ConfigManager.set("send_interim_text", True)
    mind = FakeMind(rounds=[tool_result("仅内部备注", ["send_message", "end_reply"])], default_text=None,
                    tool_results={"send_message": json.dumps({
                        "success": True, "delivery": delivery_tags("channel", "sent", _SCOPE)})})
    token = bind_scope(_SCOPE)
    try:
        await run_think_loop(mind, anything=anything, mode=ThinkMode(mode))
    finally:
        reset_scope(token)
    sender.assert_not_awaited()


@pytest.mark.parametrize("same_scope", [True, False])
async def test_direct_wait_tracks_visible_live_inputs_and_confirmed_feedback(monkeypatch, sender, same_scope):
    from agent.mind.pending_inputs import PendingInput, PendingSignal

    clock = SimpleNamespace(time_ns=lambda: 1000 * 10**9, monotonic=lambda: 1000)
    monkeypatch.setattr("agent.mind.execution.state.time", clock)
    signal = PendingSignal()
    for row in range(1, 5):
        signal.record(PendingInput(row, "检查", "qq", row_id=row, received_ns=row * 100 * 10**9,
                                   addressed=row != 1, recovered=row == 2))
    target = _build_target_message(_SCOPE, signal)
    base = [{"role": "user", "content": "检查", "_source": {"origin": "conversation", "id": i, "ts_ns": i}}
            for i in (1, 2, 4)]
    receipt = {"success": True, "delivery": delivery_tags("channel", "sent", _SCOPE if same_scope else "user_qq:2")}
    mind, completion = await _run([tool_result("", ["send_message"]), end_reply_result()],
                                  target, base=base, receipt=receipt)
    assert "约 600 秒（含排队）" in mind.sent_messages[0][-1]["content"]
    assert ("含排队" in mind.sent_messages[1][-1]["content"]) != same_scope
    assert "含排队" not in str(completion["messages"])
    sender.assert_not_awaited()


async def test_closing_text_after_explicit_reply_is_not_sent_twice(anything, sender):
    mind, completion = await _run([tool_result("", ["send_message"]), text_result("好了我已回复。")], anything)
    assert mind.executed_tools == ["send_message"]
    assert "无需为此再查历史" in mind.sent_messages[1][-1]["content"]
    assert not any(m.get("_source", {}).get("origin") == "reply_delivery" for m in completion["messages"])
    sender.assert_not_awaited()


async def test_new_work_after_progress_allows_final(anything, sender):
    mind, _ = await _run([tool_result("", ["send_message"]), tool_result("查询中", ["recall"]), text_result("最终结果。")], anything)
    assert "无需为此再查历史" not in mind.sent_messages[2][-1]["content"]
    assert sender.await_args.args[2] == "最终结果。"


async def test_disabled_text_is_silent_in_context_history_and_activity(anything, sender, monkeypatch):
    ConfigManager.set("send_interim_text", False)
    ConfigManager.set("send_final_text", False)
    observe = AsyncMock()
    review = AsyncMock(side_effect=AssertionError("disabled text must not call Jev"))
    monkeypatch.setattr("agent.context.observation.emit_context_update", observe)
    monkeypatch.setattr("agent.mind.execution.reply_delivery.assess_reply", review)
    mind, completion = await _run([
        tool_result("检查第一项", ["recall"]), tool_result("检查第二项", ["recall"]), text_result("内部结论"),
    ], anything)
    assert completion["reason"] == "completed" and mind.llm_calls == 3
    assert not any(message.get("role") == "system" for message in completion["messages"])
    assert all("delivery_status:skipped" not in str(call) for call in mind.conversation_data.append_context.await_args_list)
    assert all(not call.args[0] for call in observe.await_args_list)
    review.assert_not_awaited()
    sender.assert_not_awaited()


@pytest.mark.parametrize("target", ["user_telegram:1", "group_qq:1", "user_qq:2", "user_qq:1#other"])
async def test_other_target_receipt_does_not_block_current_reply(anything, sender, target):
    await _run([tool_result("", ["send_message"]), text_result("这是给你的结果。")], anything,
               receipt={"success": True, "delivery": delivery_tags("channel", "sent", target)})
    assert sender.await_args.args[1] == _SCOPE


async def test_unknown_send_is_not_retried_after_unrelated_work(anything, sender):
    ConfigManager.set("send_interim_text", True)
    await _run([tool_result("", ["send_message"]), tool_result("进度正文", ["recall"]), text_result("结果相同。")], anything,
               receipt={"success": False, "outcome": "unknown", "delivery": delivery_tags("channel", "unknown", _SCOPE)})
    sender.assert_not_awaited()


async def test_internal_event_has_no_automatic_delivery(anything, sender):
    await _run([text_result("技能核验已完成。")], anything, base=[
        {"role": "user", "content": "旧问题", "_source": {"origin": "conversation"}},
        {"role": "system", "content": "后台技能核验", "_source": {"origin": "conversation"}},
    ])
    sender.assert_not_awaited()


async def test_rejected_reply_leaves_context_fact_and_never_falls_back(anything, sender, monkeypatch):
    review = AsyncMock(return_value=ReplyAssessment(False, "Jev 不通过", "local"))
    monkeypatch.setattr("agent.mind.execution.reply_delivery.assess_reply", review)
    mind, completion = await _run([text_result("内部状态。")], anything)
    sender.assert_not_awaited()
    assert mind.llm_calls == 1
    assert "Jev 不通过" in completion["messages"][-1]["content"]
    mind.conversation_data.append_context.assert_not_awaited()


async def test_rejected_interim_continues_work_and_explicit_send_without_review(anything, sender, monkeypatch):
    ConfigManager.set("send_interim_text", True)
    ConfigManager.set("send_final_text", False)
    review = AsyncMock(return_value=ReplyAssessment(False, "Jev 明确拦截：内部过程", "local"))
    monkeypatch.setattr("agent.mind.execution.reply_delivery.assess_reply", review)
    mind, completion = await _run([
        tool_result("我正在查询", ["recall"]),
        tool_result("", ["send_message", "end_reply"]),
    ], anything)
    assert mind.executed_tools == ["recall", "send_message", "end_reply"]
    review.assert_awaited_once()
    sender.assert_not_awaited()
    assert "Jev 明确拦截" in str(mind.sent_messages[1])
    assert "delivery_status:sent" in str(completion["messages"])


@pytest.mark.parametrize("ending", [False, True], ids=["plain", "end_reply"])
@pytest.mark.parametrize("status", ["failed", "unknown"])
async def test_failed_auto_send_is_not_reported_as_sent(anything, sender, ending, status):
    sender.side_effect = None
    sender.return_value = json.dumps({"success": False, "error": "offline", "outcome": status})
    result = tool_result("答案。", ["end_reply"]) if ending else text_result("答案。")
    mind, completion = await _run([result], anything)
    assert completion["reason"] == "failed"
    assert f"delivery_status:{status}" in completion["messages"][-1]["content"]
    assert any(f"delivery_status:{status}" in call.args[1]
               for call in mind.conversation_data.append_context.await_args_list)
    assert sender.await_count == 1
    assert mind.llm_calls == 1


async def test_metadata_and_inline_reasoning_never_escape(anything, sender):
    await _run([text_result("<think>内部推理</think>" + delivery_tags("channel", "sent", "user_qq:2") + "答复")], anything)
    assert sender.await_args.args[2] == "答复"


@pytest.mark.parametrize("interim", [False, True])
async def test_interrupt_during_review_cancels_without_sending(anything, sender, monkeypatch, interim):
    ConfigManager.set("send_interim_text", True)
    started = asyncio.Event()
    cancelled = asyncio.Event()
    async def review(*args):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
    monkeypatch.setattr("agent.mind.execution.reply_delivery.assess_reply", review)
    mind = FakeMind(rounds=[tool_result("检查中。", ["recall"]) if interim else text_result("答案。")], default_text=None)
    from agent.mind.interrupt import InterruptRegistry
    mind.interrupts = InterruptRegistry()
    token = bind_scope(_SCOPE)
    try:
        task = asyncio.create_task(run_think_loop(mind, anything=anything))
        await asyncio.wait_for(started.wait(), 2)
        mind.interrupts.request(_SCOPE, "用户停止")
        await asyncio.wait_for(task, 2)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        reset_scope(token)
    assert cancelled.is_set()
    assert set(mind.executed_tools) <= ({"recall"} if interim else set())
    sender.assert_not_awaited()


async def test_progress_and_work_in_same_batch_can_produce_final(anything, sender):
    await _run([tool_result("", ["send_message", "recall"]), text_result("最终结果。")], anything)
    assert sender.await_args.args[2] == "最终结果。"


@pytest.mark.parametrize("ending", [False, True], ids=["plain", "end_reply"])
async def test_interrupt_during_send_retains_unknown_receipt(anything, sender, ending):
    from agent.mind.interrupt import InterruptRegistry
    started = asyncio.Event()
    async def sending(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()
    sender.side_effect = sending
    result = tool_result("答案。", ["end_reply"]) if ending else text_result("答案。")
    mind = FakeMind(rounds=[result], default_text=None)
    mind.interrupts = InterruptRegistry()
    completion = {}
    token = bind_scope(_SCOPE)
    try:
        task = asyncio.create_task(run_think_loop(mind, anything=anything, completion=completion))
        await asyncio.wait_for(started.wait(), 2)
        mind.interrupts.request(_SCOPE, "停止")
        await asyncio.wait_for(task, 2)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        reset_scope(token)
    assert completion["reason"] == "interrupted"
    assert any("delivery_status:unknown" in m.get("content", "") for m in completion["messages"])
    assert any("可能已经送达" in call.args[1]
               for call in mind.conversation_data.append_context.await_args_list)
    assert sender.await_count == 1


@pytest.mark.parametrize("same_scope,inputs", [(True, {1}), (False, {1}), (True, {1, 2})])
async def test_reply_to_origin_needs_a_unique_message(monkeypatch, sender, anything, same_scope, inputs):
    from agent.channel.reply_policy import ReplyPolicy
    from core.tool_context import tool_request

    monkeypatch.setattr("agent.mind.execution.reply_delivery.get_reply_policy",
                        lambda _: ReplyPolicy(reply_to_origin=True))
    anything._reply_input_ids = frozenset(inputs)
    scope = "user_a2a:one"
    with tool_request(scope if same_scope else "user_a2a:two", message_id="origin"):
        await _run([text_result("已经核对。")], anything, scope=scope)
    if same_scope and len(inputs) == 1:
        sender.assert_awaited_once()
        assert sender.await_args.kwargs["reply_to_message_id"] == "origin"
    else:
        sender.assert_not_awaited()


@pytest.mark.parametrize("explicit", [False, True])
async def test_tracked_delivery_stops_without_fallback(anything, sender, explicit):
    receipt = {
        "success": False, "message_id": "sms-1", "outcome": "pending", "tracking": True,
        "delivery": delivery_tags("channel" if explicit else "auto", "accepted", _SCOPE),
    }
    sender.side_effect = None
    sender.return_value = json.dumps(receipt)
    first = tool_result("", ["send_message", "end_reply"]) if explicit else text_result("已收到")
    mind, completion = await _run([first], anything, receipt=receipt)
    assert mind.llm_calls == 1 and sender.await_count == int(not explicit)
    assert completion["delivery_status"] == "accepted" and completion["reason"] == "completed"
    assert not completion["delivered_inputs"]


@pytest.mark.parametrize("relay", [False, True])
async def test_async_confirm_only_observed_rows_once(sqlite, monkeypatch, relay):
    from agent.channel import delivery, output_tools
    from agent.channel.channel_types import ChannelStatus
    from agent.mind.execution.receipts import apply_receipt
    from agent.mind.execution.reply_finalize import finish_think

    data = ConversationData(StorageRouter(sqlite=sqlite))
    mind = SimpleNamespace(pfc=PrefrontalCortex(SimpleNamespace(), data), conversation_data=data)
    original = MessageUser(uid="42", adapter_key="qq" if relay else "twilio_sms",
                           adapter_message_id="a", text_content="时间？")
    late = MessageUser(uid="42", adapter_key="twilio_sms", adapter_message_id="b", text_content="还有地点？")
    scope = original.entity_scope
    assert await data.add_conversation_record_by_everything(original)
    row, = await sqlite.pending_replies(0)
    channel = SimpleNamespace(
        status=ChannelStatus.RUNNING, conversation_scope_for_target=lambda *args: None, track_delivery=AsyncMock(),
        send_text=AsyncMock(return_value={"success": False, "status": "queued", "outcome": "pending", "message_id": "x"}),
    )
    monkeypatch.setattr(output_tools, "_get_channel", lambda _: channel)
    monkeypatch.setattr("agent.mind.execution.reply_finalize.complete_reply", AsyncMock())
    monkeypatch.setattr("agent.channel.outbound_guard._recent", {})
    token = bind_scope(scope)
    try:
        with delivery.capture_deliveries(scope):
            delivery.observe_reply_inputs(frozenset({row["id"]}))
            result = json.loads(await output_tools.send_text_to_channel(
                "twilio_sms", late.entity_scope, "下午五点", relay_from=scope if relay else "",
            ))
            assert delivery.accepted_delivery_scope(result) == late.entity_scope
            completion = {"reason": "completed", "observed_inputs": [row["id"]]}
            await finish_think(mind, original, [], 1, completion=completion)
            assert not completion["settled_inputs"]
    finally:
        reset_scope(token)
    assert await data.add_conversation_record_by_everything(late)
    assert len(await sqlite.pending_replies(0)) == 2
    watch = channel.track_delivery.await_args.args[0]
    for _ in range(2):
        await apply_receipt(mind, watch, "accepted")
    notice, = await sqlite.fetch_conversation_with_id(
        scope_type=late.scope_type, scope_id=late.scope_id, ts_from_ns=watch.created_ns, ts_to_ns=watch.created_ns,
        include_message_id=True,
    )
    assert notice["role"] == "system" and not notice.get("message_id")
    assert len(await sqlite.pending_replies(0)) == 2
    for _ in range(2):
        await apply_receipt(mind, watch, "sent")
    remaining, = await sqlite.pending_replies(0)
    assert remaining["id"] != row["id"]
    async with (await sqlite._get_db()).execute(
        "SELECT adapter_key,content FROM conversation_messages WHERE role='assistant'"
    ) as cur:
        assert await cur.fetchall() == [("twilio_sms", "下午五点")]


async def test_delivery_notice_replay_keeps_one_history_row_and_one_signal(
    sqlite: SqliteBackend, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent.channel.receipts import DeliveryWatch
    from agent.messages import build_entity_scope
    from agent.mind.execution.receipts import apply_receipt

    data = ConversationData(StorageRouter(sqlite=sqlite))
    source = build_entity_scope("group", "qq", "42")
    target = build_entity_scope("user", "twilio_sms", "123")
    watch = DeliveryWatch(scope=target, relay_from=source, message_ids=("provider",), created_ns=10, notice_ns=500)
    mind = SimpleNamespace(pfc=PrefrontalCortex(SimpleNamespace(), data), conversation_data=data, driver=Mock())
    with monkeypatch.context() as m:
        m.setattr(sqlite, "insert_conversation", AsyncMock(side_effect=OSError("busy")))
        with pytest.raises(OSError):
            await apply_receipt(mind, watch, "failed")
    assert not mind.pfc.get_temporary(source) and mind.pfc.pending_group.is_empty()
    await asyncio.gather(*(apply_receipt(mind, watch, "failed") for _ in range(3)))
    mind.driver.request_cycle.assert_called_once()
    assert len(mind.pfc.get_pending_signal(source).inputs) == 1

    mind.pfc = PrefrontalCortex(SimpleNamespace(), data)
    await apply_receipt(mind, watch, "failed")
    assert list(mind.pfc.pending_group.queue) == [source]
    assert mind.pfc.get_pending_signal(source).created_ts_ns == 500
    # 同时到达的另一段通知须独立保留，不能被同一个时间戳吞掉。
    await apply_receipt(mind, watch.model_copy(update={"message_ids": ("other",)}), "unknown")
    rows = await sqlite.fetch_conversation_with_id(
        scope_type="group", scope_id="qq:42", include_message_id=True,
    )
    assert len(rows) == 2 and all(r["role"] == "system" and not r.get("message_id") for r in rows)
    assert all(r["ts_ns"] == 500 for r in rows)
    assert sum("provider" in r["content"] for r in rows) == 1
    assert sum("other" in r["content"] for r in rows) == 1


async def test_relay_belongs_to_original_turn_but_reports_destination(anything, sender):
    destination = "user_telegram:1"
    result = {"success": True, "relay_from": _SCOPE, "delivery": delivery_tags("channel", "sent", destination)}
    await _run([tool_result("", ["send_message"]), text_result("已转述给对方。")], anything, receipt=result)
    sender.assert_not_awaited()
    sender.side_effect = None
    sender.return_value = json.dumps(result)
    _, completion = await _run([text_result("转述正文。")], anything)
    sender.assert_awaited_once()
    assert delivery_tags("auto", "sent", destination) in completion["messages"][-1]["content"]
