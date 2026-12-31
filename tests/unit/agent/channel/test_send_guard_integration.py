"""发送管道集成测试（execute_send_action 挂载点）。

覆盖：执行期安全边界（reply_active 拦截不触达频道）；放行路径正常发送并登记；
本会话回复豁免；record_content 历史固化；空会话拦截。
决策面（近期出站/等价内容）由 context provider 注入覆盖，不在管道拦截。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import agent.channel.outbound_guard as outbound_guard
import agent.channel.output_tools as output_tools
from agent.channel.delivery import capture_deliveries, delivery_count, observe_delivery_context
from agent.channel.output_tools import execute_send_action
from core.conversation_scope import bind_scope, reset_scope
from core.tags import etag_all

_SCOPE = "user_qq:1292917512"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch):
    outbound_guard._recent.clear()
    monkeypatch.setattr(outbound_guard, "_reply_scopes_provider", None)
    monkeypatch.setattr(outbound_guard, "get_config_bool", lambda key, default: True)
    monkeypatch.setattr(outbound_guard, "get_config_int", lambda key, default: 180)
    # 空会话判定默认失败放行（runtime 未就绪），单测按需覆写
    async def _fail_open(_scope: str):
        return None

    monkeypatch.setattr(outbound_guard, "target_has_interaction", _fail_open)

    # 频道校验与目标解析替身化：测试只关心安全边界分支
    monkeypatch.setattr(
        output_tools, "_validate_channel",
        lambda _cid: (SimpleNamespace(send_text=None), None),
    )
    monkeypatch.setattr(
        output_tools, "_resolve_send_target",
        lambda _cid, _tid, _channel: ("1292917512", "private", ""),
    )
    monkeypatch.setattr(output_tools, "_get_channel", lambda _ak: None)

    yield
    outbound_guard._recent.clear()


class _Channel:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send_text(self, target_id: str, content: str, **kwargs) -> str:
        self.sent.append(content)
        return json.dumps({"success": True, "message_id": "m1"})


async def _send(content: str = "hello", *, record_content: str = "") -> tuple[str, _Channel]:
    channel = _Channel()

    async def _invoke(_ch, target):
        return await channel.send_text(target.address, content, **target.options())

    result = await execute_send_action(
        channel_id="qq", target_id="1292917512",
        operation="消息", invoke=_invoke,
        outbound_preview=content[:80],
        record_content=record_content,
    )
    return result, channel


class TestGuardIntegration:
    async def test_target_starting_during_history_check_is_not_answered_twice(self, monkeypatch) -> None:
        async def check(*args):
            outbound_guard.bind_reply_scopes(lambda: frozenset({_SCOPE}))
            return ""
        monkeypatch.setattr(output_tools, "guard_empty_conversation", check)
        token = bind_scope("user_webui:web_user#one")
        try:
            result, channel = await _send()
        finally:
            reset_scope(token)
        assert json.loads(result)["guard"] == "reply_active"
        assert not channel.sent

    @pytest.mark.parametrize("new_message, receipt, observed_role", [
        (False, {"success": True}, "user"),
        (True, {"success": True}, "user"),
        (False, {"success": False}, "user"),
        (False, {"status": "queued"}, "user"),
        (False, {"success": True}, "assistant"),
    ])
    async def test_cross_reply_consumes_only_answered_pending_scope(self, new_message, receipt, observed_role) -> None:
        from unittest.mock import MagicMock

        from agent.mind.pending_inputs import PendingInput
        from agent.mind.prefrontal_cortex import PendingSignal, PrefrontalCortex
        from agent.storage.data_center import EverythingData

        work = PrefrontalCortex(MagicMock(spec=EverythingData))
        owner = "user_webui:web_user#one"
        for scope in (owner, _SCOPE):
            work.pending_user.append(scope)
            work._pending_signals[scope] = PendingSignal()
            work._pending_signals[scope].record(PendingInput(100, "已读", "qq", row_id=1))
        async def invoke(*_args):
            if new_message:
                work._pending_signals[_SCOPE].record(PendingInput(50, "晚入库", "qq", row_id=2))
                observe_delivery_context([{"_source": {"origin": "cross_channel_narrative", "scope": _SCOPE,
                                                       "role": "user", "id": 2, "ts_ns": 50}}])
            return receipt

        with capture_deliveries(owner, acknowledge=work.acknowledge_delivery):
            observe_delivery_context([{"_source": {"origin": "cross_channel_narrative", "scope": _SCOPE,
                                                   "role": observed_role, "id": 1, "ts_ns": 100}}])
            await execute_send_action(channel_id="qq", target_id="1292917512", operation="消息", invoke=invoke)
            assert delivery_count() == 0
        answered = not new_message and receipt.get("success") is True and observed_role == "user"
        assert (_SCOPE not in work.pending_user.queue) is answered
        assert owner in work.pending_user.queue
        if new_message and receipt.get("success") is True:
            assert work.get_pending_signal(_SCOPE).row_ids == frozenset({2})
            assert work.get_unread_count(_SCOPE) == 1

    async def test_reflect_blocked_by_active_reply(self) -> None:
        outbound_guard.bind_reply_scopes(lambda: frozenset({_SCOPE}))
        token = bind_scope("reflect:aaaa1111")
        try:
            result, ch = await _send("代答内容")
        finally:
            reset_scope(token)
        payload = json.loads(result)
        assert payload["success"] is False
        assert payload["guard"] == "reply_active"
        assert ch.sent == []
        # 拦截路径不登记出站记录
        assert _SCOPE not in outbound_guard._recent

    async def test_recent_outbound_no_longer_blocks(self) -> None:
        """窗口内其他链刚出站不再拦截（决策面在注入层），正常发送并登记。"""
        outbound_guard.note_outbound(_SCOPE, "reflect:xxxx9999", "刚已代答的内容")
        token = bind_scope("reflect:bbbb2222")
        try:
            result, ch = await _send("补充说明")
        finally:
            reset_scope(token)
        payload = json.loads(result)
        assert payload["success"] is True
        assert dict(etag_all(payload["delivery"])) == {
            "delivery_scope": _SCOPE, "delivery_mode": "channel", "delivery_status": "sent",
        }
        assert ch.sent == ["补充说明"]

    async def test_pipeline_records_real_delivery_for_nested_tool(self) -> None:
        token = bind_scope(_SCOPE)
        try:
            with capture_deliveries(_SCOPE):
                result, _ = await _send()
                assert json.loads(result)["success"] is True
                assert delivery_count() == 1
            with capture_deliveries("user_telegram:1292917512"):
                await _send()
                assert delivery_count() == 0
        finally:
            reset_scope(token)

    @pytest.mark.parametrize("receipt, status", [
        ({"status": "queued"}, "unknown"),
        ({"success": True, "status": "queued"}, "unknown"),
        ({"ok": True, "status": "accepted", "task_id": "q1"}, "unknown"),
        ({"ok": True, "background": True, "task_id": "job"}, "unknown"),
        ({"success": True, "outcome": "unknown"}, "unknown"),
        ({"success": False, "error": "频道断开"}, "failed"),
    ])
    async def test_unconfirmed_delivery_has_no_receipt_or_history(
        self, monkeypatch: pytest.MonkeyPatch, receipt: dict, status: str,
    ) -> None:
        from unittest.mock import AsyncMock

        record = AsyncMock()
        monkeypatch.setattr(output_tools, "_record_sent_reply", record)
        token = bind_scope(_SCOPE)
        try:
            with capture_deliveries(_SCOPE):
                result = await execute_send_action(
                    channel_id="qq", target_id="1292917512", operation="消息",
                    invoke=AsyncMock(return_value=receipt), record_content="答复正文",
                )
                assert delivery_count() == 0
        finally:
            reset_scope(token)
        payload = json.loads(result)
        assert payload["success"] is False
        assert dict(etag_all(payload["delivery"])) == {
            "delivery_scope": _SCOPE, "delivery_mode": "channel", "delivery_status": status,
        }
        assert _SCOPE not in outbound_guard._recent
        record.assert_not_awaited()

    @pytest.mark.parametrize("case", ["timeout", "history", "interim", "empty"])
    async def test_delivery_facts_survive_postprocessing(self, monkeypatch, case):
        from unittest.mock import AsyncMock

        from agent.channel.delivery import delivered_inputs, observe_reply_inputs

        invoke = AsyncMock(return_value={"success": True, "message_id": "platform-receipt"})
        if case == "timeout":
            invoke.side_effect = TimeoutError("频道未响应")
        history = AsyncMock(return_value=True)
        if case == "history":
            history.side_effect = OSError("写入异常")
        monkeypatch.setattr(output_tools, "_record_sent_reply", history)
        with capture_deliveries(_SCOPE):
            observe_reply_inputs(frozenset({17}))
            if case == "empty":
                result = await output_tools.send_text_to_channel("qq", _SCOPE, "  ")
            else:
                result = await execute_send_action(
                    channel_id="qq", target_id=_SCOPE, operation="消息", invoke=invoke,
                    record_content="正文", interim=case == "interim",
                )
            assert delivered_inputs() == ({17} if case == "history" else set())
        payload = json.loads(result)
        tags = dict(etag_all(payload["delivery"]))
        assert tags["delivery_scope"] == _SCOPE
        assert tags["delivery_status"] == {"empty": "failed", "timeout": "unknown"}.get(case, "sent")
        assert invoke.await_count == (0 if case == "empty" else 1)
        if case == "history":
            assert payload["success"] and payload["message_id"] == "platform-receipt"
            assert "重复发送" in payload["warning"]
        elif case == "timeout":
            assert payload["outcome"] == "unknown" and not payload["retryable"]
        elif case == "empty":
            assert payload["cause"] == "param"
            history.assert_not_awaited()

    async def test_reflect_allowed_when_clear(self) -> None:
        token = bind_scope("reflect:cccc3333")
        try:
            result, ch = await _send("正常任务推送")
        finally:
            reset_scope(token)
        payload = json.loads(result)
        assert payload["success"] is True
        assert ch.sent == ["正常任务推送"]
        assert outbound_guard._recent[_SCOPE][-1].thinker == "reflect:cccc3333"

    async def test_owner_reply_exempt(self) -> None:
        """本会话回复（thinker == target_scope）豁免。"""
        outbound_guard.bind_reply_scopes(lambda: frozenset({_SCOPE}))
        outbound_guard.note_outbound(_SCOPE, "reflect:dddd4444", "任务刚发过")
        token = bind_scope(_SCOPE)
        try:
            result, ch = await _send("回复正文")
        finally:
            reset_scope(token)
        payload = json.loads(result)
        assert payload["success"] is True
        assert ch.sent == ["回复正文"]


class TestRecordContent:
    async def test_record_content_persisted_on_success(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """record_content 非空时发送成功统一固化对话历史。"""
        recorded: list[tuple] = []

        async def _record(target_id, content, channel_type, session_id="", adapter_key="", **kwargs):
            recorded.append((target_id, content, channel_type, adapter_key))

        monkeypatch.setattr(output_tools, "_record_sent_reply", _record)
        token = bind_scope("reflect:aaaa1111")
        try:
            result, _ = await _send("固化内容", record_content="固化内容")
        finally:
            reset_scope(token)
        assert json.loads(result)["success"] is True
        assert recorded == [("1292917512", "固化内容", "private", "qq")]

    async def test_no_record_when_content_empty(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """record_content 为空时不固化（媒体无文本说明等场景由调用方决定）。"""
        recorded: list[tuple] = []

        async def _record(*args, **kwargs):
            recorded.append(args)

        monkeypatch.setattr(output_tools, "_record_sent_reply", _record)
        token = bind_scope("reflect:aaaa1111")
        try:
            result, _ = await _send("仅发送")
        finally:
            reset_scope(token)
        assert json.loads(result)["success"] is True
        assert recorded == []

    async def test_no_record_on_rejection(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """被安全边界拦截时不固化历史（消息未发出）。"""
        recorded: list[tuple] = []

        async def _record(*args, **kwargs):
            recorded.append(args)

        monkeypatch.setattr(output_tools, "_record_sent_reply", _record)
        outbound_guard.bind_reply_scopes(lambda: frozenset({_SCOPE}))
        token = bind_scope("reflect:aaaa1111")
        try:
            result, _ = await _send("被拦截", record_content="被拦截")
        finally:
            reset_scope(token)
        assert json.loads(result)["success"] is False
        assert recorded == []


class TestEmptyConversationGuard:
    async def test_reply_context_blocked_on_empty_conversation(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """空会话上即使回复上下文也不得发起对话（正常回复必有用户消息）。"""
        async def _empty(_scope: str):
            return False

        monkeypatch.setattr(outbound_guard, "target_has_interaction", _empty)
        token = bind_scope(_SCOPE)
        try:
            result, ch = await _send("主动搭话")
        finally:
            reset_scope(token)
        payload = json.loads(result)
        assert payload["success"] is False
        assert payload["guard"] == "empty_conversation"
        assert ch.sent == []

    async def test_reflect_blocked_on_empty_conversation(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """反思/任务上下文向空会话发送同样拒绝，错误结构化回传供模型自适应。"""
        async def _empty(_scope: str):
            return False

        monkeypatch.setattr(outbound_guard, "target_has_interaction", _empty)
        token = bind_scope("reflect:eeee5555")
        try:
            result, ch = await _send("任务推送")
        finally:
            reset_scope(token)
        payload = json.loads(result)
        assert payload["success"] is False
        assert payload["guard"] == "empty_conversation"
        assert payload["retryable"] is False
        assert ch.sent == []

    async def test_interacted_target_allowed(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """目标会话有过用户消息时放行。"""
        async def _interacted(_scope: str):
            return True

        monkeypatch.setattr(outbound_guard, "target_has_interaction", _interacted)
        token = bind_scope("reflect:ffff6666")
        try:
            result, ch = await _send("正常推送")
        finally:
            reset_scope(token)
        payload = json.loads(result)
        assert payload["success"] is True
        assert ch.sent == ["正常推送"]

    async def test_system_path_exempt(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """系统路径（无思维会话）不受空会话拦截（重启交接/实体推送等）。"""
        calls: list[str] = []

        async def _empty(scope: str):
            calls.append(scope)
            return False

        monkeypatch.setattr(outbound_guard, "target_has_interaction", _empty)
        result, ch = await _send("系统通知")
        payload = json.loads(result)
        assert payload["success"] is True
        assert ch.sent == ["系统通知"]
        assert calls == []

    async def test_query_failure_fails_open(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """历史查询失败按非空放行（行为护栏而非安全边界）。"""
        async def _unknown(_scope: str):
            return None

        monkeypatch.setattr(outbound_guard, "target_has_interaction", _unknown)
        token = bind_scope(_SCOPE)
        try:
            result, ch = await _send("回复正文")
        finally:
            reset_scope(token)
        payload = json.loads(result)
        assert payload["success"] is True
        assert ch.sent == ["回复正文"]

    async def test_disabled_config_allows(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """outbound_guard_empty_enabled 关闭时拦截不生效。"""
        async def _empty(_scope: str):
            return False

        monkeypatch.setattr(outbound_guard, "target_has_interaction", _empty)
        monkeypatch.setattr(
            outbound_guard, "get_config_bool",
            lambda key, default: key != "outbound_guard_empty_enabled",
        )
        token = bind_scope(_SCOPE)
        try:
            result, ch = await _send("回复正文")
        finally:
            reset_scope(token)
        payload = json.loads(result)
        assert payload["success"] is True
        assert ch.sent == ["回复正文"]


class TestSessionInheritance:
    """多会话窗口路由：发送管道未显式带 session 时从当前思维 scope 继承。

    AI 调 send_* 只给 channel/target（webui + web_user）——不继承则回复
    持久化进默认 scope、SSE 帧路由到默认会话窗口（非默认会话回复串台）。
    """

    def test_inherit_when_adapter_and_base_match(self):
        token = bind_scope("user_webui:web_user#chat9")
        try:
            assert output_tools.inherit_current_session("webui", "web_user") == "chat9"
        finally:
            reset_scope(token)

    def test_no_inherit_when_base_differs(self):
        token = bind_scope("user_webui:web_user#chat9")
        try:
            assert output_tools.inherit_current_session("webui", "someone_else") == ""
        finally:
            reset_scope(token)

    def test_no_inherit_without_session_in_scope(self):
        token = bind_scope("user_webui:web_user")
        try:
            assert output_tools.inherit_current_session("webui", "web_user") == ""
        finally:
            reset_scope(token)

    def test_no_inherit_without_scope(self):
        assert output_tools.inherit_current_session("webui", "web_user") == ""

    async def test_send_action_inherits_session_to_persistence(self, monkeypatch):
        recorded: dict = {}

        async def _record(_tid, _content, _ct, session_id: str = "", **kwargs):
            recorded["session_id"] = session_id

        monkeypatch.setattr(output_tools, "_record_sent_reply", _record)
        token = bind_scope("user_qq:1292917512#chat9")
        try:
            result, _ch = await _send("hi", record_content="hi")
        finally:
            reset_scope(token)
        assert json.loads(result)["success"] is not False
        assert recorded["session_id"] == "chat9"

    async def test_send_action_no_session_without_bound_scope(self, monkeypatch):
        recorded: dict = {}

        async def _record(_tid, _content, _ct, session_id: str = "", **kwargs):
            recorded["session_id"] = session_id

        monkeypatch.setattr(output_tools, "_record_sent_reply", _record)
        result, _ch = await _send("hi", record_content="hi")
        assert json.loads(result)["success"] is not False
        assert recorded["session_id"] == ""


@pytest.mark.parametrize("route", ["native", "text", "rich", "photo", "voice", "file", "audio", "video"])
async def test_quoted_cross_reply_only_settles_the_selected_speaker(monkeypatch, sqlite, route: str):
    from unittest.mock import AsyncMock, MagicMock

    from agent.channel.references import project_conversation
    from agent.channel.reply_policy import ReplyPolicy
    from agent.config import MindConfig
    from agent.messages import MessageGroupUser
    from agent.mind.cross_channel import build_cross_channel_narrative
    from agent.mind.prefrontal_cortex import PrefrontalCortex
    from agent.storage.data_center import ConversationData
    from agent.storage.storage_router import StorageRouter

    data = ConversationData(StorageRouter(sqlite=sqlite))
    pfc = PrefrontalCortex(MagicMock(), data)
    mind = SimpleNamespace(pfc=pfc, config=MindConfig(), conversation_data=data)
    owner = "user_webui:1"
    ids = {uid: ("m" if route == "native" else "native.Platform." * 9) + uid for uid in ("11", "22")}
    for uid in ids:
        msg = MessageGroupUser(uid=uid, group_id="3", adapter_key="qq", adapter_message_id=ids[uid],
                               text_content="请确认" + uid, to_me=True)
        await data.add_conversation_record_by_everything(msg)
    for row in await sqlite.pending_replies(0):
        pfc.restore_input(row)
    scope = msg.entity_scope
    assert pfc.get_unread_count(scope) == 2
    send = AsyncMock(return_value={"success": True})
    channel = SimpleNamespace(send_text=send, send_photo=send, send_voice=send, send_file=send,
                              reply_policy=ReplyPolicy(cross_reply_hint=lambda _: "须选择来信"))
    monkeypatch.setattr(output_tools, "conversation_data_port", SimpleNamespace(bound=True, get=lambda: data))
    monkeypatch.setattr(output_tools, "_validate_channel", lambda cid: (channel, None))
    monkeypatch.setattr(output_tools, "_resolve_send_target", lambda *_: ("3", "group", ""))
    monkeypatch.setattr(output_tools, "_record_sent_reply", AsyncMock(return_value=True))
    with capture_deliveries(owner, acknowledge=pfc.acknowledge_delivery):
        notices = await build_cross_channel_narrative(mind, owner)
        observe_delivery_context(notices)
        selected = next(m for m in notices if m["_source"].get("message_id") == ids["11"])
        tags = dict(etag_all(selected["content"]))
        ref = tags["message_id"] if route == "native" else tags["reply_ref"]
        if route != "native":
            assert len(ref) < len(ids["11"]) and ids["11"] not in selected["content"]
            original = (await data.get_conversation_record_by_everything(msg, schedule_fold=False))[0]
            view = project_conversation(original)
            assert dict(etag_all(view["content"]))["reply_ref"] == ref
            assert ids["11"] in view["content"] and "reply_ref" not in original["content"]
            # 下一轮只展示进度，不能隐式结清上一轮的两条原话。
            observe_delivery_context([])
            missing = json.loads(await output_tools.send_message("qq", scope, "确认第一项"))
            assert missing["code"] == "REPLY_REFERENCE_REQUIRED" and ref in missing["reply_options"]
            send.assert_not_awaited()
        if route in ("audio", "video"):
            from agent.channel.tool_bridge import _run_outbound

            result = await _run_outbound("qq", "send_" + route, send, {
                "target_id": scope, route: "本地媒体", "reply_to_message_id": ref,
            })
        elif route == "rich":
            from agent.channel.tool_bridge import _run_outbound

            async def send_rich(chat_id: str, content: str, reply_to_message_id: str) -> dict:
                return await send(chat_id, content, reply_to=reply_to_message_id)

            result = await _run_outbound("qq", "send_rich", send_rich, {
                "target_id": scope, "content": "确认第一项", "reply_to_message_id": ref,
            })
        else:
            fn = output_tools.send_message if route in {"native", "text"} else getattr(output_tools, "send_" + route)
            result = await fn("qq", scope, "确认第一项", reply_to_message_id=ref)
        receipt = json.loads(result)
        assert receipt["success"] and receipt["requested_reply_to"] == ref
        send.assert_awaited_once()
        assert send.await_args.kwargs["reply_to"] == ids["11"]
    assert pfc.get_unread_count(scope) == 1
    assert [uid for uid, _ in pfc.get_group_recent_senders(scope)] == ["22"]
    assert [row["id"] for row in await sqlite.pending_replies(0)] == [msg._conversation_row_id]
