"""真实发送管道、临时会话存储与并发思维轮次的投递边界。"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from helpers.think_loop_fakes import FakeMind, run_think_loop, text_result, tool_result

from agent.channel import output_tools
from agent.channel.channel_types import ChannelStatus
from agent.channel.delivery import delivery_tags
from agent.judgment.engine import JudgmentConfig
from agent.judgment.types import ChoiceAnswer, JudgmentReport, JudgmentSource, NoulAnswer
from agent.mind.execution.reply_delivery import ReplyAssessment
from agent.mind.execution.state import ThinkMode
from agent.storage.data_center import ConversationData
from agent.storage.storage_router import StorageRouter
from core.config import ConfigManager
from core.conversation_scope import bind_scope, reset_scope


@pytest.fixture
def pipeline(sqlite, monkeypatch):
    data = ConversationData(StorageRouter(sqlite=sqlite))
    channels = {name: SimpleNamespace(
        status=ChannelStatus.RUNNING,
        send_text=AsyncMock(return_value={"ok": True}),
        conversation_scope_for_target=lambda target, kind: None,
    ) for name in ("qq", "webui")}
    monkeypatch.setattr(output_tools, "_get_channel", channels.get)
    monkeypatch.setattr(output_tools, "_speak_if_on_call", AsyncMock(return_value=""))
    monkeypatch.setattr(output_tools, "conversation_data_port", SimpleNamespace(bound=True, get=lambda: data))
    monkeypatch.setattr("agent.channel.outbound_guard._recent", {})
    monkeypatch.setattr("agent.channel.outbound_guard._reply_scopes_provider", lambda: frozenset())
    ConfigManager.set("outbound_guard_empty_enabled", False)
    ConfigManager.set("send_interim_text", True)
    return data, channels


async def test_concurrent_channels_keep_review_target_and_history(pipeline, sqlite, monkeypatch):
    data, channels = pipeline
    both_reviewing = asyncio.Event()
    entered = 0

    async def assess(content, scope, messages):
        nonlocal entered
        entered += 1
        if entered == 2:
            both_reviewing.set()
        await both_reviewing.wait()
        assert content == scope + "的进度"
        return ReplyAssessment(True, "通过")

    monkeypatch.setattr("agent.mind.execution.reply_delivery.assess_reply", assess)

    async def run(scope_id):
        scope = "user_" + scope_id
        anything = SimpleNamespace(scope_type="user", scope_id=scope_id, uid=1, group_id=0,
                                   get_text_content=lambda: "检查进度")
        mind = FakeMind(rounds=[tool_result(scope + "的进度", ["recall"]), tool_result("", ["end_reply"])],
                        default_text=None)
        mind.conversation_data = data
        completion = {}
        token = bind_scope(scope)
        try:
            await run_think_loop(mind, anything=anything, completion=completion)
        finally:
            reset_scope(token)
        rows = await sqlite.fetch_live_conversation(scope_type="user", scope_id=scope_id, limit=10)
        assert [r["content"] for r in rows if r["role"] == "assistant"] == [scope + "的进度"]
        assert any("delivery_scope:" + scope in m.get("content", "") for m in completion["messages"])

    await asyncio.wait_for(asyncio.gather(run("qq:1"), run("webui:1#chat_1")), 3)
    assert all(ch.send_text.await_count == 1 for ch in channels.values())


@pytest.mark.parametrize("approved", [False, True])
async def test_only_confirmed_body_enters_persistent_conversation(pipeline, sqlite, anything, monkeypatch, approved):
    data, channels = pipeline
    monkeypatch.setattr("agent.mind.execution.reply_delivery.assess_reply",
                        AsyncMock(return_value=ReplyAssessment(approved, "已核验")))
    anything.scope_type, anything.scope_id = "user", "qq:1"
    mind = FakeMind(rounds=[text_result("候选正文，只在通过时送达")], default_text=None)
    mind.conversation_data = data

    token = bind_scope("user_qq:1")
    completion = {}
    try:
        await run_think_loop(mind, anything=anything, completion=completion)
    finally:
        reset_scope(token)
    rows = await sqlite.fetch_live_conversation(scope_type="user", scope_id="qq:1", limit=10)
    assert any("候选正文" in m.get("content", "") for m in completion["messages"])
    assert any("候选正文" in r["content"] for r in rows) is approved
    assert channels["qq"].send_text.await_count == int(approved)
    if not approved:
        assert rows == []


@pytest.mark.parametrize("scope_id", ["qq:1", "webui:1#chat_1"])
@pytest.mark.parametrize("outcome", ["approved", "timeout", "borderline", "internal", "internal_after_work", "uncertain", "disabled"])
async def test_real_review_only_explicit_approval_delivers_to_bound_channel(pipeline, sqlite, anything, monkeypatch, scope_id, outcome):
    from agent.messages import build_entity_scope
    from agent.mind.execution import reply_delivery

    data, channels = pipeline
    cfg = JudgmentConfig(True, "", "http://localhost:9000", "local", 30, False, "", "low")
    monkeypatch.setattr(reply_delivery, "load_config", lambda: cfg)
    intent = "internal" if outcome.startswith("internal") else "uncertain" if outcome == "uncertain" else "reply"
    probabilities = {name: 0.0 for name in ("reply", "internal", "duplicate", "wrong_target", "uncertain")}
    probabilities.update({intent: 0.82, "reply" if intent == "uncertain" else "uncertain": 0.18})
    answer = JudgmentReport(source=JudgmentSource.TYPESAFE, model="local", answers={
        "appropriate": NoulAnswer(noul=0.79 if outcome == "borderline" else 0.9),
        "intent": ChoiceAnswer(choice=intent, confidence=0.82, probabilities=probabilities),
    })
    judge = AsyncMock(side_effect=TimeoutError() if outcome == "timeout" else None, return_value=answer)
    monkeypatch.setattr(reply_delivery, "get_judgment_engine", lambda: SimpleNamespace(judge=judge))
    ConfigManager.set("send_final_text", outcome != "disabled")
    anything.scope_type, anything.scope_id = "user", scope_id
    adapter, _, target = scope_id.partition(":")
    identity, _, session = target.partition("#")
    scope = build_entity_scope("user", adapter, identity, session)
    candidate = (
        "本轮任务已全部闭环：私信已通过 API 回复送达（msg_key=123），其他账号已回应；"
        "组件 bug 已挂账 pending_replies 并向主人报备，流水已记 activity-log。"
        "当前会话不再重复调用 send_message，避免同一内容双发。"
        if intent == "internal" else "这条回复应投递到当前频道。"
    )
    rounds = ([tool_result("", ["send_message"]), tool_result("", ["recall"])]
              if outcome == "internal_after_work" else []) + [text_result(candidate)]
    mind = FakeMind(rounds=rounds, default_text=None, tool_results={
        "send_message": json.dumps({"success": True, "delivery": delivery_tags("channel", "sent", scope)}),
    })
    mind.conversation_data = data
    completion = {}
    token = bind_scope(scope)
    try:
        await run_think_loop(mind, anything=anything, completion=completion)
    finally:
        reset_scope(token)
    sent = outcome == "approved"
    assert channels[adapter].send_text.await_count == int(sent)
    assert all(channel.send_text.await_count == 0 for key, channel in channels.items() if key != adapter)
    rows = await sqlite.fetch_live_conversation(scope_type="user", scope_id=scope_id, limit=10)
    assert [row["content"] for row in rows if row["role"] == "assistant"] == ([candidate] if sent else [])
    if outcome == "disabled":
        assert "delivery_status:" not in str(completion["messages"])
    else:
        assert f"delivery_status:{'sent' if sent else 'skipped'}" in str(completion["messages"])
        assert f"delivery_scope:{scope}" in str(completion["messages"])
    assert judge.await_count == int(outcome != "disabled")


async def test_reflection_can_explicitly_send_but_never_delivers_its_draft(pipeline, sqlite, monkeypatch):
    data, channels = pipeline
    review = AsyncMock(side_effect=AssertionError("内部反思不触发自动正文审核"))
    monkeypatch.setattr("agent.mind.execution.reply_delivery.assess_reply", review)

    class SendingMind(FakeMind):
        async def execute_tool(self, call):
            if call.name == "send_message":
                return await output_tools.send_message(**json.loads(call.arguments))
            return '{"ok": true}'

    mind = SendingMind(rounds=[
        text_result("内部自查草稿"),
        tool_result("内部结束备注", ["send_message", "end_reply"], json.dumps({
            "channel_id": "qq", "target_id": "user_qq:1", "content": "已确认需要通知的结果",
        })),
    ], default_text=None)
    mind.conversation_data = data
    completion = {}
    token = bind_scope("reflect:checks")
    try:
        await run_think_loop(mind, mode=ThinkMode.REFLECT, completion=completion)
    finally:
        reset_scope(token)
    rows = await sqlite.fetch_live_conversation(scope_type="user", scope_id="qq:1", limit=10)
    assert [r["content"] for r in rows] == ["已确认需要通知的结果"]
    assert channels["qq"].send_text.await_count == 1
    assert "内部自查草稿" in str(completion["messages"])
    assert "没有默认投递会话" in str(mind.sent_messages[0])
    review.assert_not_awaited()


@pytest.mark.parametrize("phase", ["generating", "between_writes", "review", "other_room"])
async def test_revision_before_dispatch_reconsiders_only_unexecuted_decisions(pipeline, monkeypatch, phase):
    from agent.messages import MessageUser
    from agent.messages.revision import MessageRevision

    data, channels = pipeline
    original = MessageUser(uid="1", adapter_key="qq", adapter_message_id="123", text_content="周三安排")
    assert await data.add_conversation_record_by_everything(original)
    base = [{"role": "user", "content": str(original), "_source": {
        "origin": "conversation", "ts_ns": original.created_ts_ns, "id": original._conversation_row_id,
    }}]
    writes = ["save_note", "deliver_invitation"] if phase == "between_writes" else ["deliver_invitation"]
    first = text_result("周三见") if phase == "review" else tool_result("", writes)
    mind = FakeMind(rounds=[first, tool_result("", ["end_reply"])], default_text=None)
    mind.conversation_data = data

    async def change():
        update = MessageUser(
            uid="2" if phase == "other_room" else "1", adapter_key="qq", adapter_message_id="123",
            message_kind="event", revision=MessageRevision(action="edit", event_id="e1"), text_content="改到周五",
        )
        assert await data.add_conversation_record_by_everything(update)
        mind.pfc.last_revision_row_id = update._conversation_row_id

    invoke, execute = mind.model_invoker.invoke, mind.execute_tool

    async def generate(*args, **kwargs):
        response = await invoke(*args, **kwargs)
        if phase in ("generating", "other_room") and mind.llm_calls == 1:
            await change()
        return response

    async def perform(call):
        result = await execute(call)
        if call.name == "save_note":
            await change()
        return result

    async def review(*args):
        await change()
        return ReplyAssessment(True, "通过")

    monkeypatch.setattr(mind.model_invoker, "invoke", generate)
    monkeypatch.setattr(mind, "execute_tool", perform)
    monkeypatch.setattr("agent.mind.execution.tool_execution.check_tool_permission", AsyncMock(return_value=None))
    monkeypatch.setattr("agent.mind.execution.reply_delivery.assess_reply", review)
    token = bind_scope(original.entity_scope)
    try:
        await run_think_loop(mind, anything=original, base_messages=base)
    finally:
        reset_scope(token)
    assert mind.llm_calls == 2
    assert ("deliver_invitation" in mind.executed_tools) == (phase == "other_room")
    assert mind.executed_tools.count("save_note") == int(phase == "between_writes")
    assert ("改到周五" in str(mind.sent_messages[-1])) == (phase != "other_room")
    if phase == "between_writes":
        assert "INPUT_REVISED" in str(mind.sent_messages[-1])
    channels["qq"].send_text.assert_not_awaited()
