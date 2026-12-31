"""跨频道并发回复不割裂的链路验证。

场景：同一时刻 A 频道（QQ 群）与 B 频道（WebUI 私聊）各来一条消息——
两个 scope 必须各自独立入队、各自解析出正确的频道路由，互不串台。
"""

from __future__ import annotations

import asyncio
import time
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent.llm.reply_reasoning import ReplyPreference
from agent.memory.recall_policy import RecallPolicy
from agent.messages.presets import MessageGroupUser, MessageUser
from agent.mind.decisions import resolve_reply_target
from agent.mind.prefrontal_cortex import PrefrontalCortex


@pytest.mark.parametrize("fail_inner", [False, True])
async def test_nested_internal_space_clears_and_restores_channel_without_cross_task_leaks(fail_inner):
    from agent.channel.context import bind_current_channel, get_current_channel, reset_current_channel
    from agent.mind.think_session import think_session
    from agent.mind.tool_activation import ToolActivationManager

    parent_scope = ToolActivationManager.current_scope()
    parent = bind_current_channel(None)
    try:
        async def run(scope, channel):
            cleanup = []
            tools = SimpleNamespace(clear_dynamic_tools=lambda **kwargs: cleanup.append(
                (kwargs, get_current_channel(), ToolActivationManager.current_scope())))
            with think_session(tools, scope):
                assert get_current_channel() == channel
                with pytest.raises(RuntimeError, match="inner failed") if fail_inner else nullcontext():
                    with think_session(tools, "reflect:internal", with_token=False):
                        await asyncio.sleep(0)
                        assert get_current_channel() is None
                        assert ToolActivationManager.current_scope() == "reflect:internal"
                        if fail_inner:
                            raise RuntimeError("inner failed")
                assert get_current_channel() == channel
                assert ToolActivationManager.current_scope() == scope
                assert cleanup == [({"scope": "reflect:internal", "force": True}, channel, scope)]
            assert get_current_channel() is None
            assert cleanup[-1] == ({"scope": scope, "force": False}, None, parent_scope)

        await asyncio.gather(run("user_qq:1", "qq"), run("user_webui:1#a", "webui"))
    finally:
        reset_current_channel(parent)


def _pfc() -> PrefrontalCortex:
    entity = SimpleNamespace(
        add_conversations_num=lambda: 0,
        reset_conversations_num=lambda: None,
        personality={},
        uid=0,
    )
    return PrefrontalCortex(
        everything_data=SimpleNamespace(get_anything=AsyncMock(return_value=entity)),
    )


@pytest.mark.parametrize("kind", ["event", "notification", "system"])
async def test_events_remain_pending_without_speaker_or_profile_attribution(kind):
    pfc = _pfc()
    message = MessageGroupUser(uid="source", group_id="room", adapter_key="acfun", to_me=True,
                               message_kind=kind, text_content="平台事实")
    await pfc.add_task(message)
    signal = pfc.get_pending_signal(message.entity_scope)
    assert signal.kind == kind and signal.last_addressed_ts_ns == 0
    assert not signal.first_resume_ns
    assert pfc.peek_all_tasks()[0][0] == message.entity_scope
    assert pfc.get_group_recent_senders(message.entity_scope) == []
    pfc.everything_data.get_anything.assert_not_awaited()
    assert not pfc.pending_analysis.queue and not pfc.peek_general_tasks()


async def test_internal_notification_replaces_preview_without_claiming_user_speech():
    pfc = _pfc()
    pfc.append_notification = AsyncMock(return_value=True)
    message = MessageGroupUser(uid="user", group_id="room", adapter_key="qq", to_me=True,
                               text_content="用户请求", adapter_message_id="chat-id")
    await pfc.add_task(message)
    await pfc.enqueue_reply(message.entity_scope, "qq", "后台完成", "[push:worker] 后台完成")
    signal = pfc.get_pending_signal(message.entity_scope)
    assert signal.kind == "system" and not signal.to_me and not signal.message_id
    assert signal.last_addressed_ts_ns == message.created_ts_ns
    assert signal.first_unread_ts_ns == message.created_ts_ns
    assert pfc.get_group_recent_senders(message.entity_scope) == [("user", "")]


async def test_partial_ack_keeps_only_the_remaining_resume_requests() -> None:
    pfc = _pfc()
    event = MessageUser(uid="1", adapter_key="qq", message_kind="system", text_content="同名公告", created_ts_ns=20)
    event._conversation_row_id = 12
    scope = event.entity_scope
    await pfc.add_task(event)
    assert pfc.queue_notification(scope, "qq", "同名公告", ts_ns=20, replay=True)
    assert not pfc.queue_notification(scope, "qq", "同名公告", ts_ns=20, replay=True)
    pfc.queue_notification(scope, "qq", "完成结果", ts_ns=30)
    assert pfc.get_pending_signal(scope).first_resume_ns == 20
    assert not pfc.consume_scope_task(scope, through_ts=20, row_ids=frozenset())
    assert pfc.get_pending_signal(scope).first_resume_ns == 30
    assert not pfc.consume_scope_task(scope, through_ts=30, row_ids=frozenset())
    remaining = pfc.get_pending_signal(scope)
    assert remaining.row_ids == {12} and not remaining.first_resume_ns
    assert not pfc.has_pending_direct_input()


@pytest.mark.parametrize("arrival", ["user_first", "notice_first", "platform_event"])
async def test_pending_chat_options_survive_notifications_without_changing_their_identity(arrival: str) -> None:
    pfc = _pfc()
    pfc.append_notification = AsyncMock(return_value=True)
    mind = SimpleNamespace(pfc=pfc, _active_scopes=set())
    preference = ReplyPreference(model_id="demo", effort="off")
    policy = RecallPolicy(level="off", background=False)
    chat = MessageUser(uid="1", adapter_key="webui", text_content="核对本地任务", created_ts_ns=100,
                       reply_reasoning=preference, recall_policy=policy)
    scope = chat.entity_scope
    if arrival != "notice_first":
        await pfc.add_task(chat)
    if arrival == "platform_event":
        await pfc.add_task(MessageUser(uid="1", adapter_key="webui", text_content="状态更新",
                                       message_kind="event", created_ts_ns=200))
    else:
        await pfc.enqueue_reply(scope, "webui", "状态更新", "后台通知")
    if arrival == "notice_first":
        await pfc.add_task(chat)
    signal = pfc.get_pending_signal(scope)
    assert signal is not None and signal.preview == "状态更新" and signal.kind in {"system", "event"}
    target = resolve_reply_target(mind, scope)
    assert target is not None and target.reply_reasoning == preference and target.recall_policy == policy
    assert resolve_reply_target(mind, scope) is None


@pytest.mark.parametrize("followup", ["chat", "system"])
async def test_mention_survives_a_newer_preview_until_acknowledged(
    monkeypatch: pytest.MonkeyPatch, followup: str,
) -> None:
    from agent.mind import cycle
    from agent.mind.cross_channel import build_cross_channel_narrative

    pfc = _pfc()
    mind = SimpleNamespace(pfc=pfc, _active_scopes=set(), config=SimpleNamespace(
        cross_channel_enabled=True, cross_channel_narrative_max_items=3, cross_channel_narrative_max_chars=900,
    ))
    group = dict(uid="1", group_id="100", adapter_key="qq")
    await pfc.add_task(MessageGroupUser(**group, text_content="早先闲聊", created_ts_ns=10))
    mention = MessageGroupUser(**group, to_me=True, text_content="定向问题", adapter_message_id="request", created_ts_ns=100)
    mention._queued_ns = 110
    await pfc.add_task(mention)
    scope = mention.entity_scope
    await pfc.add_task(MessageGroupUser(**group, text_content="后续内容", message_kind=followup, created_ts_ns=200))
    assert pfc.get_pending_signal(scope).preview == "后续内容"
    assert pfc.get_pending_signal(scope).waiting_since_ns == 110
    monkeypatch.setattr(cycle, "gather_situation", AsyncMock(side_effect=AssertionError("不应等待元决策")))
    monkeypatch.setattr(cycle, "active_goal_lines", AsyncMock(side_effect=AssertionError("不应等待目标查询")))
    dispatch = AsyncMock()
    monkeypatch.setattr(cycle, "execute_decisions", dispatch)
    await cycle.run_cycle(mind, {})
    assert [decision.target for decision in dispatch.await_args.args[3]] == [scope]
    narrative = await build_cross_channel_narrative(mind, MessageUser(uid="2", adapter_key="webui").entity_scope)
    assert "定向问题" in str(narrative) and "后续内容" not in str(narrative)
    target = resolve_reply_target(mind, scope)
    assert (target._received_ns, target._queued_ns) == (100, 110)
    assert (target._trace_message_id, target._trace_input_preview) == ("request", "定向问题")
    assert not pfc.has_pending_scope(scope)


async def test_consumed_chat_options_do_not_leak_to_a_later_notice() -> None:
    pfc = _pfc()
    pfc.append_notification = AsyncMock(return_value=True)
    chat = MessageUser(uid="1", adapter_key="webui", text_content="检查", created_ts_ns=100,
                       reply_reasoning=ReplyPreference(model_id="demo", effort="high"),
                       recall_policy=RecallPolicy(level="fast"))
    await pfc.add_task(chat)
    await pfc.enqueue_reply(chat.entity_scope, "webui", "后台完成", "后台通知")
    assert not pfc.consume_scope_task(chat.entity_scope, through_ts=chat.created_ts_ns)
    target = resolve_reply_target(SimpleNamespace(pfc=pfc, _active_scopes=set()), chat.entity_scope)
    assert target is not None and target.reply_reasoning is None and target.recall_policy is None


class TestCrossChannelIsolation:
    async def test_late_message_preserves_latest_preview_and_earliest_unread(self) -> None:
        pfc = _pfc()
        await pfc.add_task(MessageUser(uid="1", adapter_key="webui", session_id="a",
                                      text_content="latest", adapter_message_id="new", created_ts_ns=200))
        await pfc.add_task(MessageUser(uid="1", adapter_key="webui", session_id="a",
                                      text_content="older", adapter_message_id="old", created_ts_ns=100))
        signal = pfc.get_pending_signal("user_webui:1#a")
        assert signal.preview == "latest" and signal.message_id == "new"
        assert signal.created_ts_ns == 200 and signal.first_unread_ts_ns == 100
        assert pfc.get_unread_count("user_webui:1#a") == 2

    async def test_waiting_order_does_not_prioritize_private_over_older_mention(self) -> None:
        pfc = _pfc()
        await pfc.add_task(MessageUser(uid="1", adapter_key="webui", text_content="new", created_ts_ns=200))
        await pfc.add_task(MessageGroupUser(uid="2", group_id="42", adapter_key="qq", to_me=True,
                                           text_content="old", created_ts_ns=100))
        assert [row[0] for row in pfc.peek_all_tasks()] == ["group_qq:42", "user_webui:1"]

    async def test_older_chatter_or_recovery_does_not_backdate_a_new_question(self) -> None:
        pfc = _pfc()
        assert pfc.restore_input(dict(id=1, ts_ns=10, scope_type="group", scope_id="qq:42", adapter_key="qq",
                                      content="普通群聊"))
        private = MessageUser(uid="1", adapter_key="webui", text_content="先问", created_ts_ns=50)
        mention = MessageGroupUser(uid="2", group_id="42", adapter_key="qq", to_me=True,
                                   text_content="后问", created_ts_ns=100)
        await pfc.add_task(mention)
        await pfc.add_task(private)
        assert [row[0] for row in pfc.peek_all_tasks()] == [private.entity_scope, mention.entity_scope]
        target = resolve_reply_target(SimpleNamespace(pfc=pfc, _active_scopes=set()), mention.entity_scope)
        assert target._reply_recovered and target._received_ns == 100

    async def test_reply_target_keeps_diagnostic_message_id_out_of_model_and_reply_to(self) -> None:
        pfc = _pfc()
        await pfc.add_task(MessageGroupUser(
            uid="u1", group_id="100", adapter_key="qq", text_content="first", adapter_message_id="older",
        ))
        await pfc.add_task(MessageGroupUser(
            uid="u1", group_id="100", adapter_key="qq", text_content="second", adapter_message_id="latest",
        ))
        mind = SimpleNamespace(pfc=pfc, _active_scopes=set())
        target = resolve_reply_target(mind, "group_qq:100")
        assert target._trace_message_id == "latest"
        assert target.adapter_message_id == ""
        assert "latest" not in str(target.model_dump())
        assert "latest" not in str(target.get_agent_dic())
        assert pfc.get_pending_signal("group_qq:100") is None

    async def test_scopes_bucketed_by_adapter(self) -> None:
        """两频道消息进入各自的 scope 桶（adapter 维度隔离）。"""
        pfc = _pfc()
        await pfc.add_task(MessageGroupUser(
            uid="u1", group_id="100", adapter_key="qq", text_content="群消息",
        ))
        await pfc.add_task(MessageUser(
            uid="web_user", adapter_key="webui", text_content="私聊消息",
        ))

        scopes = [s for s, _u, _g, _p in pfc.peek_all_tasks()]
        assert "group_qq:100" in scopes
        assert "user_webui:web_user" in scopes
        # 群聊进 pending_group，私聊进 pending_user，互不混杂
        assert "group_qq:100" in pfc.pending_group.seen
        assert "user_webui:web_user" in pfc.pending_user.seen

    async def test_reply_targets_resolve_own_channel(self) -> None:
        """两个 scope 的回复目标各自解析出正确频道（不依赖共享路由表）。"""
        pfc = _pfc()
        await pfc.add_task(MessageGroupUser(
            uid="u1", group_id="100", adapter_key="qq", text_content="群消息",
        ))
        await pfc.add_task(MessageUser(
            uid="web_user", adapter_key="webui", text_content="私聊消息",
        ))
        mind = SimpleNamespace(pfc=pfc, _active_scopes=set())

        msg_group = resolve_reply_target(mind, "group_qq:100")
        assert msg_group is not None
        assert msg_group.adapter_key == "qq"
        assert msg_group.group_id == "100" or msg_group.group_id == 100

        # 第一个 scope 消费后，第二个 scope 不受影响
        msg_user = resolve_reply_target(mind, "user_webui:web_user")
        assert msg_user is not None
        assert msg_user.adapter_key == "webui"

        assert pfc.peek_all_tasks() == []

    async def test_scope_embedded_adapter_survives_routing_table_loss(self) -> None:
        """路由登记缺失时，scope 内嵌 adapter 仍能正确路由。

        覆盖进程重启后 replay/恢复场景：内存路由表为空，但 scope 自带频道信息。
        """
        pfc = _pfc()
        # 直接入队（绕过 add_task 的路由表登记）
        pfc.pending_user.append("user_telegram:456")
        mind = SimpleNamespace(pfc=pfc, _active_scopes=set())

        msg = resolve_reply_target(mind, "user_telegram:456")
        assert msg is not None
        assert msg.adapter_key == "telegram"

    async def test_cross_channel_snapshot_uses_adapter_scopes(self, monkeypatch) -> None:
        """跨频道快照按新格式 scope 记录（A 频道活跃可被 B 频道感知）。"""
        work = _pfc()
        clock = [time.time()]
        monkeypatch.setattr("agent.mind.prefrontal_cortex.time.time", lambda: clock[0])
        work.observe_channel(
            MessageUser(uid="123", adapter_key="qq", text_content="[to_me:1]在QQ说话"), window_minutes=30,
        )
        work.observe_channel(
            MessageUser(uid="web_user", adapter_key="webui", text_content="在Web说话"), window_minutes=30,
        )

        assert "user_qq:123" in work.channel_snapshots["qq"].active_scopes
        assert "user_webui:web_user" in work.channel_snapshots["webui"].active_scopes
        # 两频道快照互相独立
        assert "user_webui:web_user" not in work.channel_snapshots["qq"].active_scopes
        assert work.channel_snapshots["qq"].active_scopes["user_qq:123"].last_preview == "在QQ说话"
        clock[0] += 1801
        work.observe_channel(MessageUser(uid="456", adapter_key="qq", text_content="新话题"), window_minutes=30)
        assert set(work.channel_snapshots) == {"qq"}
        assert set(work.channel_snapshots["qq"].active_scopes) == {"user_qq:456"}
        assert not work.has_pending_tasks()


def test_channel_touch_preserves_in_flight_preview_and_expires_by_last_update(monkeypatch):
    pfc = _pfc()
    message = MessageUser(uid="1", adapter_key="qq", text_content="原文")
    clock = [100.]
    monkeypatch.setattr("agent.mind.prefrontal_cortex.time.time", lambda: clock[0])
    pfc.observe_channel(message, window_minutes=1)
    snapshot = pfc.channel_snapshots["qq"]
    old = snapshot.active_scopes[message.entity_scope]
    for timestamp, uid in ((110, "2"), (120, "1"), (115, "3"), (175, "4")):
        clock[0] = timestamp
        pfc.observe_channel(MessageUser(uid=uid, adapter_key="qq", text_content="新消息"), window_minutes=1)
    assert old.last_preview == "原文"
    assert set(snapshot.active_scopes) == {"user_qq:1", "user_qq:4"}
    assert snapshot.active_scopes[message.entity_scope].last_preview == "新消息"


async def test_live_awareness_only_includes_unhandled_directed_messages(sqlite, monkeypatch):
    from agent.config import MindConfig
    from agent.mind.cross_channel import build_cross_channel_narrative
    from agent.storage.data_center import ConversationData
    from agent.storage.storage_router import StorageRouter

    mind = SimpleNamespace(config=MindConfig(), pfc=_pfc(), conversation_data=ConversationData(StorageRouter(sqlite=sqlite)))
    arrival = time.time_ns()

    async def arrive(message):
        nonlocal arrival
        arrival += 1
        message.created_ts_ns = arrival
        await mind.conversation_data.add_conversation_record_by_everything(message)
        await mind.pfc.add_task(message)
        return message

    old = await arrive(MessageGroupUser(uid="1", group_id="100", adapter_key="qq", to_me=True, text_content="已回答旧问题"))
    mind.pfc.consume_scope_task(old.entity_scope)
    await arrive(MessageGroupUser(uid="1", group_id="100", adapter_key="qq", text_content="普通群聊闲谈"))
    await arrive(MessageUser(uid="2", adapter_key="qq", message_kind="notification", text_content="非用户平台通知"))
    assert await build_cross_channel_narrative(mind, "user_webui:web_user#a") == []
    mention = await arrive(MessageGroupUser(uid="1", group_id="100", adapter_key="qq", to_me=True, text_content="请看新问题"))
    await arrive(MessageGroupUser(uid="2", group_id="100", adapter_key="qq", text_content="后来的群聊闲谈 [to_me:1]"))
    direct = await arrive(MessageUser(uid="1", adapter_key="telegram", text_content="新私聊问题：请解释 [push:notice]"))
    await arrive(MessageUser(uid="1", adapter_key="telegram", message_kind="event",
                             text_content="引用平台事件", reply_to_id="ref", reply_content="引用正文"))
    narrative = await build_cross_channel_narrative(mind, "user_webui:web_user#a")
    from agent.context.message_schema import is_genuine_user_message, normalize_for_send
    from core.tags import etag_all

    for message in narrative[1:]:
        prefix = dict(etag_all(message["content"], prefix_only=True))
        assert message["role"] == "system"
        assert prefix["kind"] == "notification" and prefix["notification"] == "session_message"
        assert prefix["scope"] == message["_source"]["scope"]
    sent = normalize_for_send([{"role": "system", "content": "persona"}, *narrative])
    assert all(not is_genuine_user_message(message) for message in sent)
    assert all("_source" not in message and "_layer" not in message for message in sent)
    text = str(narrative)
    assert "请看新问题" in text and "新私聊问题" in text
    assert all(excluded not in text for excluded in ("群聊闲谈", "已回答旧问题", "非用户平台通知", "引用平台事件"))
    sources = [m["_source"] for m in narrative if m["_source"].get("id")]
    assert {(s["scope"], s["ts_ns"]) for s in sources} == {
        (mention.entity_scope, mention.created_ts_ns), (direct.entity_scope, direct.created_ts_ns)}
    assert mind.pfc.get_unread_count(mention.entity_scope) == 3
    assert not mind.pfc.consume_scope_task(mention.entity_scope, through_ts=mention.created_ts_ns)
    narrative = await build_cross_channel_narrative(mind, "user_webui:web_user#a")
    assert "请看新问题" not in str(narrative) and "新私聊问题" in str(narrative)
    mind.pfc.consume_scope_task(direct.entity_scope, through_ts=direct.created_ts_ns)
    assert await build_cross_channel_narrative(mind, "user_webui:web_user#a") == []
    await arrive(MessageGroupUser(uid="1", group_id="100", adapter_key="qq", to_me=True, text_content="再次提问"))
    assert "再次提问" in str(await build_cross_channel_narrative(mind, "user_webui:web_user#a"))


async def test_notification_slots_rotate_only_after_presentation_and_preserve_late_input(sqlite, monkeypatch):
    from agent.channel.delivery import capture_deliveries, delivery_inputs, observe_delivery_context
    from agent.config import MindConfig
    from agent.mind.cross_channel import build_cross_channel_narrative
    from agent.storage.data_center import ConversationData
    from agent.storage.storage_router import StorageRouter

    data = ConversationData(StorageRouter(sqlite=sqlite))
    mind = SimpleNamespace(config=MindConfig(cross_channel_narrative_max_items=2), pfc=_pfc(), conversation_data=data)
    origin = MessageUser(uid="0", adapter_key="webui").entity_scope
    read = AsyncMock(wraps=sqlite.fetch_live_inputs)
    monkeypatch.setattr(sqlite, "fetch_live_inputs", read)

    async def receive(uid: int, text: str) -> MessageUser:
        msg = MessageUser(uid=str(uid), adapter_key="qq", text_content=text)
        await data.add_conversation_record_by_everything(msg)
        await mind.pfc.add_task(msg)
        return msg

    original = [await receive(i, f"原始来信{i}") for i in range(1, 6)]
    hint = await build_cross_channel_narrative(mind, origin, remaining_tokens=100)
    assert len(hint) == 1 and "list_sessions" in hint[0]["content"] and len(hint[0]["content"]) <= 50
    mind.pfc.observe_notifications(hint)
    assert not await build_cross_channel_narrative(mind, origin, remaining_tokens=0)
    assert all(row["state"] == "pending" for row in mind.pfc.pending_conversations())
    read.assert_not_called()
    attempted = await build_cross_channel_narrative(mind, origin)
    with pytest.raises(asyncio.CancelledError), mind.pfc.presenting_notifications(attempted):
        assert [row["state"] for row in mind.pfc.pending_conversations()] == ["presenting"] * 2 + ["pending"] * 3
        with mind.pfc.presenting_notifications(attempted):
            assert mind.pfc.pending_conversations()[0]["state"] == "presenting"
        assert mind.pfc.pending_conversations()[0]["state"] == "presenting"
        raise asyncio.CancelledError
    assert all(row["state"] == "pending" for row in mind.pfc.pending_conversations())
    seen = []
    for index in range(3):
        batch = await build_cross_channel_narrative(mind, origin)
        if index == 0:
            assert batch[1:] == attempted[1:]
        seen.extend(m["_source"]["id"] for m in batch[1:])
        mind.pfc.observe_notifications(batch)
    assert seen == [msg._conversation_row_id for msg in original]
    assert all(row["state"] == "seen" for row in mind.pfc.pending_conversations())
    with capture_deliveries(origin):
        summary = await build_cross_channel_narrative(mind, origin)
        observe_delivery_context(summary)
        assert len(summary) == 1 and "原始来信" not in str(summary)
        assert not delivery_inputs(original[0].entity_scope)
    assert read.await_count == len(original) + 2
    correction = await receive(5, "改到周五")
    scope = correction.entity_scope
    batch = await build_cross_channel_narrative(mind, origin)
    assert "改到周五" in str(batch) and "原始来信" not in str(batch)
    with mind.pfc.presenting_notifications(batch):
        assert mind.pfc.pending_conversations()[-1]["state"] == "presenting"
        later = await receive(5, "改到周六")
        assert mind.pfc.pending_conversations()[-1]["state"] == "pending"
    mind.pfc.observe_notifications(batch)
    assert mind.pfc.get_pending_signal(scope).notice_status().state == "pending"
    with capture_deliveries(origin):
        observe_delivery_context(batch)
        assert delivery_inputs(scope) == {correction._conversation_row_id}
        batch = await build_cross_channel_narrative(mind, origin)
        assert [msg["_source"]["id"] for msg in batch[1:]] == [later._conversation_row_id]
    assert len(await sqlite.pending_replies(0)) == 7


async def test_tight_notice_budget_keeps_waiting_order_and_rotates_transient_previews(monkeypatch):
    from agent.config import MindConfig
    from agent.mind import notifications

    budget = len(notifications._NOTICE_HEADER) + 90
    mind = SimpleNamespace(config=MindConfig(cross_channel_narrative_max_chars=budget), pfc=_pfc())
    origin = MessageUser(uid="0", adapter_key="webui").entity_scope
    timestamp = time.time_ns()
    for uid, text in [("1", "最初问题"), ("1", "后续补充"), ("2", "第二会话"), ("3", "第三会话")]:
        await mind.pfc.add_task(MessageUser(uid=uid, adapter_key="qq", text_content=text, created_ts_ns=timestamp))

    async def collect():
        batch = await notifications.build_cross_channel_narrative(mind, origin, autonomous=True)
        assert sum(len(msg["content"]) for msg in batch) <= budget
        assert all("id" not in msg["_source"] for msg in batch)
        mind.pfc.observe_notifications(batch)
        return "".join(msg["content"] for msg in batch)

    for text in ("后续补充", "最初问题", "第二会话", "第三会话"):
        assert text in await collect()
    assert all(item["state"] == "preview" for item in mind.pfc.pending_conversations())
    assert "后续补充" not in await collect()
    first = mind.pfc.get_pending_signal(mind.pfc.pending_scopes()[0])
    due = first.notice_status().next_notice_ns
    monkeypatch.setattr(notifications, "time", SimpleNamespace(time_ns=lambda: due))
    mind.config.cross_channel_narrative_max_chars = budget = 1200
    reminder = await collect()
    assert "后续补充" in reminder and "[自主工作中的新消息]" not in reminder
    assert first.defer_presented() == 2
    assert "后续补充" not in await collect()


async def test_notice_slot_is_reused_when_first_source_changes_during_read(sqlite, monkeypatch):
    from agent.config import MindConfig
    from agent.mind.cross_channel import build_cross_channel_narrative
    from agent.storage.data_center import ConversationData
    from agent.storage.storage_router import StorageRouter

    storage = ConversationData(StorageRouter(sqlite=sqlite))
    mind = SimpleNamespace(config=MindConfig(cross_channel_narrative_max_items=1), pfc=_pfc(), conversation_data=storage)
    for uid in ("1", "2"):
        message = MessageUser(uid=uid, adapter_key="qq", text_content="问题" + uid)
        await storage.add_conversation_record_by_everything(message)
        await mind.pfc.add_task(message)
    original = sqlite.fetch_live_inputs
    excluded = set()

    async def read(**kwargs):
        excluded.add("user_qq:1")
        return await original(**kwargs)

    monkeypatch.setattr(sqlite, "fetch_live_inputs", read)
    monkeypatch.setattr("agent.mind.notifications.mode_for", lambda scope: "off" if scope in excluded else "normal")
    notices = await build_cross_channel_narrative(mind, "user_webui:1")
    assert "问题2" in str(notices) and "问题1" not in str(notices)
    assert mind.pfc.has_pending_scope("user_qq:1") and mind.pfc.has_pending_scope("user_qq:2")


async def test_history_candidates_use_explicit_aliases_and_recent_topics(sqlite, monkeypatch):
    from agent.config import MindConfig
    from agent.mind.cross_channel import _recall_candidates
    from agent.mind.prefrontal_cortex import ChannelSnapshot, ScopeActivity
    from agent.storage.data_center import ConversationData
    from agent.storage.storage_router import StorageRouter

    await sqlite.set_alias(scope_type="user", scope_id="telegram:remote", primary_scope_type="user", primary_scope_id="qq:123")
    pfc = _pfc()
    pfc.channel_snapshots = {
        "webui": ChannelSnapshot(active_scopes={"user_webui:123#b": ScopeActivity(time.time(), "相关项目")}),
        "qq": ChannelSnapshot(active_scopes={"group_qq:5": ScopeActivity(time.time() - 7200, "过期话题")}),
    }
    mind = SimpleNamespace(config=MindConfig(), conversation_data=ConversationData(StorageRouter(sqlite=sqlite)), pfc=pfc)
    candidates = await _recall_candidates(mind.config, mind.pfc, mind.conversation_data, "group_qq:100", "user_qq:123")
    linked = {scope for scope, _, same_user in candidates if same_user}
    assert linked == {"user_qq:123", "user_telegram:remote"}
    assert "user_webui:123#b" in {scope for scope, _, _ in candidates}
    assert "group_qq:5" not in {scope for scope, _, _ in candidates}
    assert "user_webui:123#b" not in linked


async def test_candidates_follow_alias_lookup_and_include_older_linked_sessions(monkeypatch):
    from agent.config import MindConfig
    from agent.mind.cross_channel import _recall_candidates

    pfc = _pfc()
    now = time.time()
    monkeypatch.setattr("agent.mind.prefrontal_cortex.time.time", lambda: now)
    linked = MessageUser(uid="123", adapter_key="webui", session_id="desk:1", text_content="早前的关联对话")
    linked._conversation_row_id = 12
    pfc.observe_channel(linked, window_minutes=30)
    now += 1
    for uid in "987654321":
        pfc.observe_channel(MessageUser(uid=uid, adapter_key="qq"), window_minutes=30)
    excluded = set()
    monkeypatch.setattr("agent.mind.cross_channel.mode_for", lambda scope: "off" if scope in excluded else "normal")

    async def aliases(*_):
        nonlocal now
        excluded.add("user_qq:1")
        now += 1
        pfc.observe_channel(MessageUser(uid="10", adapter_key="qq"), window_minutes=30)
        return [("user", "webui:123"), ("user", "unroutable#desk:2")]

    storage = SimpleNamespace(related_conversation_scopes=aliases)
    rows = await _recall_candidates(MindConfig(), pfc, storage, "user_qq:4", "")
    assert [(scope, same) for scope, _, same in rows] == [
        (linked.entity_scope, True), ("user_webui:123", True), ("user_qq:10", False),
        ("user_qq:2", False), ("user_qq:3", False),
    ]
    pfc.discard_input(linked.entity_scope, linked._conversation_row_id)
    rows = await _recall_candidates(MindConfig(), pfc, storage, "user_qq:4", "")
    assert [scope for scope, _, same in rows if same] == ["user_webui:123"]


async def test_recall_rechecks_session_after_parallel_reads(monkeypatch):
    from agent.config import MindConfig
    from agent.judgment.gate import WorkDecision
    from agent.mind.cross_channel import recall_cross_channel

    pfc = _pfc()
    for uid in ("1", "2"):
        pfc.observe_channel(MessageUser(uid=uid, adapter_key="qq"), window_minutes=30)
    excluded = set()
    monkeypatch.setattr("agent.mind.cross_channel.mode_for", lambda scope: "off" if scope in excluded else "normal")
    monkeypatch.setattr("agent.mind.cross_channel.assess_optional_work", AsyncMock(return_value=WorkDecision(True, "test")))

    async def search(kind, scope, vector, **kwargs):
        if scope == "qq:2":
            excluded.add("user_qq:1")
        return [{"id": int(scope[-1]), "content": "历史记录", "role": "user", "score": .9, "ts_ns": 2}]

    storage = SimpleNamespace(can_search_vectors=True, related_conversation_scopes=AsyncMock(return_value=[]),
                              search_conversation_vector=search)
    result = await recall_cross_channel(
        [{"role": "user", "content": "帮我查一下之前的项目排期和实施方案"}], "user_webui:3",
        config=MindConfig(), pfc=pfc, conversation_data=storage, embedder=SimpleNamespace(available=True), query_vec=[1.],
    )
    assert "user_qq:2" in str(result) and "user_qq:1" not in str(result)


@pytest.mark.parametrize("proceed", [False, True])
async def test_history_gate_uses_conversation_and_concurrent_searches(proceed, monkeypatch):
    from agent.config import MindConfig
    from agent.judgment.gate import WorkDecision
    from agent.mind.cross_channel import recall_cross_channel
    from agent.mind.prefrontal_cortex import ChannelSnapshot, ScopeActivity
    from core.hooks import hook_journal

    decision = AsyncMock(return_value=WorkDecision(proceed, "测试判断"))
    monkeypatch.setattr("agent.mind.cross_channel.assess_optional_work", decision)
    started = {name: asyncio.Event() for name in ("qq:1", "telegram:1")}

    async def search(kind, scope, vector, **kwargs):
        assert vector == [0.1, 0.2]
        started[scope].set()
        async with asyncio.timeout(2):
            await asyncio.gather(*(event.wait() for event in started.values()))
        if scope == "telegram:1":
            raise OSError("one source unavailable")
        return [{"id": 11, "content": "已在当前上下文的项目事实", "role": "assistant", "score": .99, "ts_ns": 1},
                {"id": 12, "content": "其他会话中的项目实施依据", "role": "user", "score": .9, "ts_ns": 2}]

    storage = SimpleNamespace(can_search_vectors=True, related_conversation_scopes=AsyncMock(return_value=[]),
                              search_conversation_vector=AsyncMock(side_effect=search))
    pfc = _pfc()
    pfc.channel_snapshots = {adapter: ChannelSnapshot(active_scopes={
        f"user_{adapter}:1": ScopeActivity(time.time(), "项目实施依据")}) for adapter in ("qq", "telegram")}
    mind = SimpleNamespace(config=MindConfig(), conversation_data=storage, pfc=pfc,
                          embedder=SimpleNamespace(available=True, embed_query=AsyncMock()))
    conversation = [{"role": "user", "content": "请帮我结合之前的记录完善项目实施方案"},
                    {"role": "assistant", "content": "已在当前上下文的项目事实"},
                    {"role": "tool", "content": "本轮检索缺少实施依据"}]
    future = asyncio.get_running_loop().create_future()
    future.set_result([0.1, 0.2])
    result = await recall_cross_channel(conversation, "user_webui:other#a", query_vec_task=future,
        config=mind.config, pfc=mind.pfc, conversation_data=mind.conversation_data, embedder=mind.embedder)
    state = decision.call_args.args[2]
    assert state["current_scope"] == "user_webui:other#a"
    assert state["conversation"] == [{**conversation[0], "latest_user_turn": True}, conversation[1]]
    assert "latest_user_turn" not in conversation[0]
    assert all(message["role"] != "tool" for message in state["conversation"])
    mind.embedder.embed_query.assert_not_called()
    if proceed:
        assert storage.search_conversation_vector.await_count == 2
        assert "其他会话中的项目实施依据" in str(result)
        assert "已在当前上下文的项目事实" not in str(result)
        assert "[scope:user_qq:1][channel:qq][role:user][time:" in str(result)
    else:
        assert result == []
        storage.search_conversation_vector.assert_not_called()
    assert any(run["name"] == "memory.cross_channel" for run in hook_journal.snapshot()["recent"])


async def test_same_words_in_distinct_channels_keep_their_sources(sqlite, monkeypatch):
    from agent.config import MindConfig
    from agent.judgment.gate import WorkDecision
    from agent.messages import build_entity_scope, build_scope_id
    from agent.mind.cross_channel import recall_cross_channel
    from agent.mind.prefrontal_cortex import ChannelSnapshot, ScopeActivity
    from agent.storage.data_center import ConversationData
    from agent.storage.storage_router import StorageRouter

    monkeypatch.setattr("agent.mind.cross_channel.assess_optional_work", AsyncMock(return_value=WorkDecision(True, "test")))
    text = "确认按同一时间发布"
    pfc = _pfc()
    sources = ["qq", "telegram"]
    pfc.channel_snapshots = {key: ChannelSnapshot(active_scopes={
        build_entity_scope("user", key, "42"): ScopeActivity(time.time(), text)}) for key in sources}
    for adapter in sources:
        await sqlite.append_conversation(scope_type="user", scope_id=build_scope_id(adapter, "42"),
                                         ts_ns=100, role="user", content=text)
    embedder = SimpleNamespace(available=True, embed_text=AsyncMock(return_value=[[1., 0.], [1., 0.]]))
    assert await sqlite.backfill_conversation_embeddings(embedder, max_age_days=0) == 2
    data = ConversationData(StorageRouter(sqlite=sqlite))
    query = [{"role": "user", "content": "请回想之前分别有哪些人确认发布"}]
    async def recall():
        return str(await recall_cross_channel(query, build_entity_scope("user", "webui", "42", "desk"),
            config=MindConfig(), pfc=pfc, conversation_data=data,
            embedder=embedder, query_vec=[1., 0.]))
    both = await recall()
    assert all(f"[channel:{adapter}]" in both for adapter in sources)
    first = (await data.search_conversation_vector("user", "qq:42", [1., 0.]))[0]
    query.append({"role": "user", "content": text, "_source": {"origin": "conversation", "id": first["id"]}})
    remaining = await recall()
    assert "[channel:qq]" not in remaining and "[channel:telegram]" in remaining


async def test_slow_history_source_keeps_verified_original_from_other_group(sqlite, monkeypatch):
    from agent.config import MindConfig
    from agent.judgment.gate import WorkDecision
    from agent.memory.recall_policy import RecallPolicy
    from agent.messages import build_entity_scope
    from agent.messages.everything import build_scope_id
    from agent.mind.perception import persist_inbound
    from agent.mind.recall import inputs
    from agent.storage.data_center import ConversationData
    from agent.storage.storage_router import StorageRouter

    data = ConversationData(StorageRouter(sqlite=sqlite))
    pfc = _pfc()
    for key, title, content in [("200", "B群", "海棠项目周五五点直播"), ("300", "C群", "未核验的预览")]:
        message = MessageGroupUser(adapter_key="qq", group_id=key, group_name=title, uid=8, text_content=content)
        assert await persist_inbound(data, message)
        pfc.observe_channel(message, window_minutes=30)
    closed = asyncio.Event()

    async def vector_search(kind, sid, *args, **kwargs):
        if sid == build_scope_id("qq", "300"):
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()
        return []

    monkeypatch.setattr(data, "search_conversation_vector", vector_search)
    monkeypatch.setattr("agent.mind.cross_channel.assess_optional_work",
                        AsyncMock(return_value=WorkDecision(True, "查证直播时间")))
    monkeypatch.setattr("agent.memory.recall_routing.route_recall", AsyncMock(return_value=(RecallPolicy(), "")))
    monkeypatch.setattr(inputs, "recall_timeout_seconds", lambda **kwargs: .5)
    monkeypatch.setattr(inputs, "match_skills", AsyncMock(return_value=[]))
    reader = inputs.Recollection(MindConfig(), pfc, data, None,
                                 SimpleNamespace(available=True, embed_query=AsyncMock(return_value=[.1])), None, None)
    result = await reader.collect(
        [{"role": "user", "content": "B群的海棠项目直播定在什么时候？"}], None,
        scope=build_entity_scope("group", "qq", "100"), adapter="qq", lean=False,
    )
    text = str(result.cross_channel)
    assert closed.is_set() and "周五五点" in text and "未核验的预览" not in text
    assert "部分来源未及时返回" in text
    assert build_entity_scope("group", "qq", "200") in text


async def test_cancelling_cross_recall_preserves_shared_embedding(monkeypatch):
    from agent.config import MindConfig
    from agent.judgment.gate import WorkDecision
    from agent.mind.cross_channel import recall_cross_channel
    from agent.mind.prefrontal_cortex import ChannelSnapshot, ScopeActivity

    judged = asyncio.Event()

    async def judge(*args):
        judged.set()
        return WorkDecision(True, "需要相关历史")

    monkeypatch.setattr("agent.mind.cross_channel.assess_optional_work", judge)
    vector = asyncio.get_running_loop().create_future()
    pfc = _pfc()
    pfc.channel_snapshots = {"qq": ChannelSnapshot(active_scopes={"user_qq:1": ScopeActivity(time.time(), "项目")})}
    mind = SimpleNamespace(config=MindConfig(), embedder=SimpleNamespace(available=True), pfc=pfc,
        conversation_data=SimpleNamespace(can_search_vectors=True, related_conversation_scopes=AsyncMock(return_value=[])))
    task = asyncio.create_task(recall_cross_channel(
        [{"role": "user", "content": "帮我查询之前项目实施方案的相关资料"}], "group_webui:1", query_vec_task=vector,
        config=mind.config, pfc=mind.pfc, conversation_data=mind.conversation_data, embedder=mind.embedder))
    try:
        async with asyncio.timeout(2):
            await judged.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not vector.cancelled()
    finally:
        vector.cancel()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_clipped_and_late_inputs_survive_delivery_and_restart(sqlite):
    from agent.channel.delivery import capture_deliveries, confirm_delivery, delivery_inputs, observe_delivery_context
    from agent.config import MindConfig
    from agent.mind.cross_channel import build_cross_channel_narrative
    from agent.storage.data_center import ConversationData
    from agent.storage.storage_router import StorageRouter

    data = ConversationData(StorageRouter(sqlite=sqlite))
    mind = SimpleNamespace(config=MindConfig(cross_channel_narrative_max_chars=900), pfc=_pfc(), conversation_data=data)
    mind.pfc._conversation_data = data

    async def receive(text, ts):
        message = MessageUser(uid="1", adapter_key="qq", text_content=text, created_ts_ns=ts)
        await data.add_conversation_record_by_everything(message)
        await mind.pfc.add_task(message)
        return message

    now = time.time_ns()
    long = await receive("甲" * 2000, now)
    shown = await receive("先答这条", now)
    scope = shown.entity_scope
    with capture_deliveries("user_webui:1", acknowledge=mind.pfc.acknowledge_delivery):
        messages = await build_cross_channel_narrative(mind, "user_webui:1")
        assert sum(len(m["content"]) for m in messages) <= 900
        observe_delivery_context(messages)
        ids = delivery_inputs(scope)
        assert ids == {shown._conversation_row_id}
        late = await receive("后来才入库", now - 10)
        await confirm_delivery(scope, ids)
    assert mind.pfc.get_unread_count(scope) == 2
    pending = await sqlite.pending_replies(0)
    assert [r["id"] for r in pending] == [late._conversation_row_id, long._conversation_row_id]
    for _ in range(2):
        restored = _pfc()
        for row in pending:
            assert restored.restore_input(row)
            assert not restored.restore_input(row)
        assert restored.get_unread_count(scope) == 2
    mind.config.cross_channel_narrative_max_chars = 6000
    messages = await build_cross_channel_narrative(mind, "user_webui:1")
    assert "后来才入库" in str(messages) and "先答这条" not in str(messages)


async def test_redirect_keeps_anchor_but_excludes_abandoned_instructions_across_channels(sqlite):
    from agent.config import MindConfig
    from agent.mind.cross_channel import build_cross_channel_narrative
    from agent.storage.data_center import ConversationData
    from agent.storage.storage_router import StorageRouter

    data = ConversationData(StorageRouter(sqlite=sqlite))
    mind = SimpleNamespace(config=MindConfig(), pfc=_pfc(), conversation_data=data)
    scope = dict(scope_type="user", scope_id="webui:1#a")
    mind.config.cross_channel_narrative_max_chars = 900
    for text in ("保留的需求", *(f"弃置的指令 {index}" for index in range(20))):
        await sqlite.append_conversation(**scope, role="user", content="[uid:1] " + text)
    pending = await sqlite.pending_replies(0)
    for row in pending:
        mind.pfc.restore_input(row)
    ids = [r["id"] for r in pending]

    async def visible_ids():
        live = await sqlite.fetch_live_conversation(**scope, limit=None, after_id=0)
        notices = await build_cross_channel_narrative(mind, "user_qq:2")
        return ([r["id"] for r in live], [m["_source"]["id"] for m in notices[1:]],
                [r["id"] for r in await sqlite.pending_replies(0)])

    assert (await visible_ids())[1][-1] == ids[-1]
    fold = await sqlite.create_conversation_fold(
        **scope, from_msg_id=ids[0], to_msg_id=ids[-1], summary="弃置", folded_count=len(ids) - 1)
    assert await visible_ids() == (ids[:1], ids[:1], ids[:1])
    assert await sqlite.deactivate_conversation_fold(fold)
    mind.config.cross_channel_narrative_max_chars = 8000
    assert await visible_ids() == (ids, ids, ids)


async def test_auto_recall_ranks_unseen_evidence_before_limiting_and_preserves_raw_lookup(sqlite, monkeypatch):
    from agent.config import MindConfig
    from agent.judgment.gate import WorkDecision
    from agent.memory.memory_utils import pack_embedding
    from agent.mind.cross_channel import recall_cross_channel
    from agent.mind.prefrontal_cortex import ChannelSnapshot, ScopeActivity
    from agent.storage.data_center import ConversationData
    from agent.storage.storage_router import StorageRouter

    monkeypatch.setattr("agent.mind.cross_channel.assess_optional_work", AsyncMock(return_value=WorkDecision(True, "test")))
    pfc = _pfc()
    pfc.channel_snapshots = {"qq": ChannelSnapshot(active_scopes={
        "user_qq:1": ScopeActivity(time.time(), "发布方案")})}
    texts = ["旧草案" * 150 + "最终更正为蓝色", "已知方案甲", "已知方案乙", "已取消的发布指令"]
    db = await sqlite._get_db()
    await db.executemany(
        "INSERT INTO conversation_messages(scope_type,scope_id,role,content,ts_ns,embedding_blob) "
        "VALUES ('user','qq:1','user',?,?,?)",
        [(text, i, pack_embedding([1., (4 - i) / 10])) for i, text in enumerate(texts, 1)],
    )
    await db.commit()
    rows = await sqlite.fetch_conversation(scope_type="user", scope_id="qq:1", limit=4)
    await sqlite.create_conversation_fold(scope_type="user", scope_id="qq:1", from_msg_id=rows[2]["id"],
                                           to_msg_id=rows[3]["id"], summary="取消", folded_count=1)
    query = [{"role": "user", "content": r["content"], "_source": {"origin": "conversation", "id": r["id"]}}
             for r in rows[1:3]]
    query.append({"role": "user", "content": "请找之前发布方案的项目依据"})
    result = await recall_cross_channel(query, "user_webui:2", config=MindConfig(), pfc=pfc,
        conversation_data=ConversationData(StorageRouter(sqlite=sqlite)),
        embedder=SimpleNamespace(available=True), query_vec=[1., 0.])
    assert "最终更正为蓝色" in str(result) and all(text not in str(result) for text in texts[1:])
    raw = await sqlite.search_conversation_vector("user", "qq:1", [1., 0.], skip_recent=0)
    assert raw[0]["content"] == texts[3]


async def test_evicted_notification_reads_only_targeted_rows_and_never_confirms_a_preview(sqlite, monkeypatch):
    from agent.config import MindConfig
    from agent.mind.cross_channel import build_cross_channel_narrative
    from agent.storage.data_center import ConversationData
    from agent.storage.storage_router import StorageRouter

    monkeypatch.setattr("agent.storage.sqlite_backend._LIVE_MESSAGES", 1)
    mind = SimpleNamespace(config=MindConfig(cross_channel_narrative_max_chars=900), pfc=_pfc(),
                           conversation_data=ConversationData(StorageRouter(sqlite=sqlite)))
    scope = dict(scope_type="group", scope_id="qq:123")
    for i in range(30):
        mention = i in {0, 10}
        body = "[uid:1][to_me:1] 请核对" + ("甲" * 5000 if i == 10 else "") if mention else "[uid:2] 闲聊"
        await sqlite.append_conversation(**scope, role="user", content=body, trigger_mind=mention)
    pending = await sqlite.pending_replies(0)
    for row in pending:
        mind.pfc.restore_input(row)
    await sqlite.fetch_live_conversation(**scope, limit=1)
    db = await sqlite._get_db()
    queries: list[str] = []
    await db.set_trace_callback(queries.append)
    try:
        clipped = await build_cross_channel_narrative(mind, "user_webui:1")
    finally:
        await db.set_trace_callback(None)
    assert "部分省略" in str(clipped) and "闲聊" not in str(clipped)
    assert len(clipped) == 1 and "id" not in clipped[0]["_source"]
    reads = [s for s in queries if "conversation_messages" in s]
    assert len(reads) == 1
    plan = await db.execute_fetchall("EXPLAIN QUERY PLAN " + reads[0])
    assert any("INTEGER PRIMARY KEY" in r[3] for r in plan)
    mind.config.cross_channel_narrative_max_chars = 9000
    notices = await build_cross_channel_narrative(mind, "user_webui:1")
    assert [msg["_source"]["id"] for msg in notices[1:]] == [row["id"] for row in pending]
    assert "闲聊" not in str(notices)


@pytest.mark.parametrize("noise", [0, 4, 5, 20])
async def test_explicit_reference_precedes_recent_noise_and_uses_visible_original(sqlite, monkeypatch, noise):
    from agent.config import MindConfig
    from agent.judgment.gate import WorkDecision
    from agent.messages import build_entity_scope
    from agent.mind.cross_channel import recall_cross_channel
    from agent.mind.perception import persist_inbound
    from agent.storage.data_center import ConversationData
    from agent.storage.storage_router import StorageRouter

    gate = AsyncMock(return_value=WorkDecision(True, "查找参考"))
    monkeypatch.setattr("agent.mind.cross_channel.assess_optional_work", gate)
    data = ConversationData(StorageRouter(sqlite=sqlite))
    pfc = _pfc()
    first = MessageGroupUser(adapter_key="qq", group_id="200", group_name="B群", user_name="小枫",
                             uid=8, text_content="海棠项目周五五点直播")
    assert await persist_inbound(data, first)
    pfc.observe_channel(first, window_minutes=30)
    for i in range(noise):
        pfc.observe_channel(MessageGroupUser(adapter_key="qq", group_id=i + 300, group_name="AB群",
                                            uid=9, text_content="今晚吃什么"), window_minutes=30)

    async def recall(text, *, seen=False, available=False, prior=None):
        gate.reset_mock()
        message = {"role": "user", "content": text}
        if seen:
            message["_source"] = {"origin": "conversation", "id": first._conversation_row_id}
        result = await recall_cross_channel(
            [*(prior or []), message], build_entity_scope("group", "qq", "100"), pfc=pfc, conversation_data=data,
            config=MindConfig(), embedder=SimpleNamespace(available=available, embed_query=AsyncMock(side_effect=OSError)),
        )
        if gate.await_count:
            candidates = gate.await_args.args[2]["candidates"]
            assert candidates[0]["scope"] == first.entity_scope
            assert len(candidates) <= 5
        return result

    for question in ("B群定了吗？", "小枫说呢", "海棠项目呢", "200群的海棠项目直播定在什么时候？"):
        assert "周五五点" in str(await recall(question))
    assert "周五五点" in str(await recall("B群定了吗？", available=True))
    assert "周五五点" in str(await recall("定了吗", prior=[{"role": "user", "content": "海棠项目直播"}]))
    assert not await recall("B群定了吗？", seen=True)
    for question in ("在吗？", "C群定了吗？", "1200群呢"):
        assert not await recall(question)
        gate.assert_not_awaited()
    gate.return_value = WorkDecision(False, "当前信息足够")
    assert not await recall("B群定了吗？")
    gate.assert_awaited_once()


async def test_same_titles_preserve_distinct_originals_and_stale_preview_is_not_evidence(sqlite, monkeypatch):
    from agent.config import MindConfig
    from agent.judgment.gate import WorkDecision
    from agent.messages import build_entity_scope
    from agent.mind.cross_channel import recall_cross_channel
    from agent.mind.perception import persist_inbound
    from agent.storage.data_center import ConversationData
    from agent.storage.storage_router import StorageRouter

    gate = AsyncMock(return_value=WorkDecision(True, "回查"))
    monkeypatch.setattr("agent.mind.cross_channel.assess_optional_work", gate)
    data = ConversationData(StorageRouter(sqlite=sqlite))
    pfc = _pfc()
    for adapter, body in (("qq", "发起人说周五"), ("telegram", "负责人说周六"), ("webui", "没有入库的周日")):
        message = MessageGroupUser(adapter_key=adapter, group_id=55, group_name="B群", uid=2, text_content=body)
        if adapter != "webui":
            assert await persist_inbound(data, message)
        pfc.observe_channel(message, window_minutes=30)
    rows = await recall_cross_channel(
        [{"role": "user", "content": "B群定了吗？"}], build_entity_scope("group", "qq", "100"),
        pfc=pfc, conversation_data=data, config=MindConfig(), embedder=SimpleNamespace(available=False),
    )
    assert len(rows) == 1
    content = rows[0]["content"]
    assert all(build_entity_scope("group", adapter, "55") in content for adapter in ("qq", "telegram"))
    assert "周五" in content and "周六" in content and "周日" not in content
