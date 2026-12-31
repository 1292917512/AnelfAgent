"""多会话隔离（session scope）单元测试。

覆盖：
- entity_scope 子会话后缀规则与 parse_entity_scope 解析
- PFC 队列按 scope 隔离（同 uid 多会话各自入队）与未读计数
- resolve_reply_target 的 session_id 传播
- llm_client._adapt_messages 合并头部 system 时保留 cache_control 断点
- build_execution_context 的会话通知块
- switch_session 工具将目标会话排入回复队列
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent.context.assembly import ContextAssembly
from agent.messages import build_entity_scope, parse_entity_scope
from agent.messages.presets import MessageAssistant, MessageGroupUser, MessageUser
from agent.mind.prefrontal_cortex import PrefrontalCortex
from agent.mind.tool_assembly import ToolAssembly
from agent.mind.tools.ports import mind_port

# ==================================================================
# scope 后缀规则与解析
# ==================================================================

class TestScopeSuffix:
    def test_default_session_no_suffix(self) -> None:
        msg = MessageUser(uid="web_user", text_content="hi")
        assert msg.scope_id == "web_user"
        assert msg.entity_scope == "user_web_user"

    def test_sub_session_suffix(self) -> None:
        msg = MessageUser(uid="web_user", session_id="abc", text_content="hi")
        assert msg.scope_id == "web_user#abc"
        assert msg.entity_scope == "user_web_user#abc"

    def test_session_equal_uid_no_suffix(self) -> None:
        """telegram 私聊 session_id==uid 时不加后缀（DB 键连续）。"""
        msg = MessageUser(uid="123", session_id="123", text_content="hi")
        assert msg.entity_scope == "user_123"

    def test_group_session_equal_gid_no_suffix(self) -> None:
        """群聊 session_id==group_id 时不加后缀。"""
        msg = MessageGroupUser(uid="u1", group_id="456", session_id="456", text_content="hi")
        assert msg.entity_scope == "group_456"

    def test_group_sub_session_suffix(self) -> None:
        msg = MessageGroupUser(uid="u1", group_id="456", session_id="t1", text_content="hi")
        assert msg.scope_id == "456#t1"
        assert msg.entity_scope == "group_456#t1"

    def test_parse_entity_scope(self) -> None:
        assert parse_entity_scope("user_123") == ("user", "", "123", "")
        assert parse_entity_scope("group_456") == ("group", "", "456", "")
        assert parse_entity_scope("user_web_user#abc") == ("user", "", "web_user", "abc")
        assert parse_entity_scope("user_qq:123") == ("user", "qq", "123", "")
        assert parse_entity_scope("group_qq:456") == ("group", "qq", "456", "")
        assert parse_entity_scope("user_webui:web_user#abc") == ("user", "webui", "web_user", "abc")
        assert parse_entity_scope("") == ("", "", "", "")
        assert parse_entity_scope("invalid") == ("", "", "", "")

    def test_adapter_scope_format(self) -> None:
        """带 adapter_key 的消息产生含频道前缀的 scope（跨频道同号隔离）。"""
        msg = MessageUser(uid="123", adapter_key="qq", text_content="hi")
        assert msg.scope_id == "qq:123"
        assert msg.entity_scope == "user_qq:123"
        web = MessageUser(uid="web_user", adapter_key="webui", session_id="a", text_content="hi")
        assert web.entity_scope == "user_webui:web_user#a"


# ==================================================================
# PFC 队列 scope 隔离与未读计数
# ==================================================================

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


class TestPfcScopeQueues:
    async def test_handoff_rechecks_identity_and_keeps_task_files_with_their_owner(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    ) -> None:
        from agent.artifacts import capture_task_files, confirm_file_delivery, present_file
        from agent.mind.autonomous import Decision
        from agent.mind.driver import MindDriver
        from core.activity import activity_owner

        pfc = _pfc()
        mind = SimpleNamespace(pfc=pfc, _active_scopes=set(), _reflecting=True)
        driver = MindDriver(mind)
        origin = "reflect:check"
        first = MessageUser(uid="peer", adapter_key="webui", text_content="先看看", created_ts_ns=123)
        other = MessageGroupUser(uid="peer", adapter_key="qq", group_id="3", text_content="闲聊")
        await pfc.add_task(other)
        assert pfc.next_direct_input() is None
        await pfc.add_task(first)
        before = pfc.next_direct_input()
        assert before and pfc.consume_scope_task(first.entity_scope)
        await pfc.add_task(MessageUser(uid="peer", adapter_key="webui", text_content="等一下", created_ts_ns=123))
        after = pfc.next_direct_input()
        assert after and after != before
        file = tmp_path / "work.txt"
        file.write_text("data", encoding="utf-8")
        monkeypatch.setattr("agent.artifacts.workspace_root", lambda: str(tmp_path))

        async def reply(_: object, decision: Decision) -> bool:
            assert driver.current_work == "cycle" and not mind._reflecting
            with pytest.raises(ValueError, match="仅可在任务"):
                present_file(file.name)
            confirm_file_delivery(str(file), decision.target, "from-chat")
            return pfc.consume_scope_task(decision.target)

        monkeypatch.setattr("agent.mind.decisions.execute_reply", reply)
        with (
            activity_owner(kind="task", label="核对文件", owner_id="check"),
            capture_task_files("check", "owner") as run,
            driver.attention.enter(origin, allow_root=True),
        ):
            assert driver.attention.snapshot()[0]["task_name"] == "check"
            assert not driver.offer_waiting_input(origin, before)
            assert driver.offer_waiting_input(origin, after)
            assert await driver.service_session_attention(origin) == [(first.entity_scope, True)]
            assert not driver.offer_waiting_input(origin, after)
            assert not run.files and mind._reflecting and pfc.has_pending_scope(other.entity_scope)
            assert present_file(file.name)["size"] == 4

    async def test_snapshot_consumption_preserves_newer_pending_message(self) -> None:
        pfc = _pfc()
        first = MessageUser(uid="1", adapter_key="qq", text_content="先检查", created_ts_ns=100)
        second = MessageUser(uid="1", adapter_key="qq", text_content="暂停执行", created_ts_ns=200)
        await pfc.add_task(first)
        await pfc.add_task(second)
        for watermark in (0, 100):
            assert not pfc.consume_scope_task(first.entity_scope, through_ts=watermark)
            assert pfc.get_unread_count(first.entity_scope) == (2 if watermark == 0 else 1)
        assert pfc.consume_scope_task(first.entity_scope, through_ts=200)
        assert not pfc.peek_all_tasks()

    async def test_same_uid_multi_session_isolated(self) -> None:
        """同一 uid 的两个子会话各自产生独立队列条目与未读计数。"""
        pfc = _pfc()
        await pfc.add_task(MessageUser(uid="web_user", session_id="a", text_content="hello a"))
        await pfc.add_task(MessageUser(uid="web_user", session_id="b", text_content="hello b"))
        await pfc.add_task(MessageUser(uid="web_user", session_id="b", text_content="again b"))

        scopes = [s for s, _u, _g, _p in pfc.peek_all_tasks()]
        assert "user_web_user#a" in scopes
        assert "user_web_user#b" in scopes
        assert len(scopes) == 2
        assert pfc.get_unread_count("user_web_user#a") == 1
        assert pfc.get_unread_count("user_web_user#b") == 2
        assert pfc.get_adapter_key("user_web_user#a") == ""

    async def test_consume_scope_clears_state(self) -> None:
        pfc = _pfc()
        await pfc.add_task(MessageUser(
            uid="web_user", session_id="a", text_content="hi", adapter_key="webui",
        ))
        assert pfc.consume_scope_task("user_webui:web_user#a") is True
        assert pfc.get_unread_count("user_webui:web_user#a") == 0
        assert pfc.get_adapter_key("user_webui:web_user#a") == ""
        assert pfc.peek_all_tasks() == []

    def test_temporary_bucketed_by_scope(self) -> None:
        """短期记忆按 scope 分桶：读本 scope = 全局桶 + 本桶，不串其他会话。"""
        pfc = _pfc()
        pfc.add_temporary({"role": "system", "content": "global"})
        pfc.add_temporary({"role": "system", "content": "for-a"}, scope="user_x#a")
        pfc.add_temporary({"role": "system", "content": "for-b"}, scope="user_x#b")

        a_contents = [m["content"] for m in pfc.get_temporary("user_x#a")]
        assert a_contents == ["global", "for-a"]
        all_contents = [m["content"] for m in pfc.temporary]
        assert sorted(all_contents) == ["for-a", "for-b", "global"]


# ==================================================================
# resolve_reply_target 的 session 传播
# ==================================================================

class TestResolveReplyTarget:
    async def test_session_propagates_to_reply_message(self) -> None:
        from agent.mind.decisions import resolve_reply_target

        pfc = _pfc()
        await pfc.add_task(MessageUser(
            uid="web_user", session_id="tab1", text_content="hi", adapter_key="webui",
        ))
        mind = SimpleNamespace(pfc=pfc, _active_scopes=set())

        msg = resolve_reply_target(mind, "user_webui:web_user#tab1")
        assert isinstance(msg, MessageAssistant)
        assert msg.session_id == "tab1"
        assert msg.adapter_key == "webui"
        assert msg.entity_scope == "user_webui:web_user#tab1"
        # 消费后队列清空
        assert pfc.peek_all_tasks() == []


# ==================================================================
# _adapt_messages 保留 cache_control
# ==================================================================

class TestAdaptMessagesCacheControl:
    def _adapt(self, messages: list[dict]) -> list[dict]:
        from agent.llm.llm_client import LLMClient
        return LLMClient._adapt_messages(object(), messages)  # type: ignore[arg-type]

    def test_breakpoint_preserved_as_blocks(self) -> None:
        msgs = [
            {"role": "system", "content": "stable", "cache_control": {"type": "ephemeral"}},
            {"role": "system", "content": "context", "cache_control": {"type": "ephemeral"}},
            {"role": "system", "content": "volatile"},
            {"role": "user", "content": "hi"},
        ]
        out = self._adapt(msgs)
        assert out[0]["role"] == "system"
        blocks = out[0]["content"]
        assert isinstance(blocks, list)
        assert blocks[0] == {
            "type": "text", "text": "stable", "cache_control": {"type": "ephemeral"},
        }
        assert blocks[1] == {
            "type": "text", "text": "context", "cache_control": {"type": "ephemeral"},
        }
        assert blocks[2] == {"type": "text", "text": "volatile"}

    def test_no_breakpoint_string_merge_unchanged(self) -> None:
        msgs = [
            {"role": "system", "content": "a"},
            {"role": "system", "content": "b"},
            {"role": "user", "content": "hi"},
        ]
        out = self._adapt(msgs)
        assert out[0] == {"role": "system", "content": "a\n\nb"}

    def test_non_head_system_converted_to_user(self) -> None:
        msgs = [
            {"role": "system", "content": "a"},
            {"role": "user", "content": "hi"},
            {"role": "system", "content": "mid"},
        ]
        out = self._adapt(msgs)
        assert out[2]["role"] == "user"


# ==================================================================
# 会话通知块
# ==================================================================

class TestSessionNotification:
    @pytest.mark.parametrize("scope", ["user_webui:reader#one", "user_webui:reader#two", "reflect:worker"])
    def test_tool_status_shows_only_callable_names(self, scope: str) -> None:
        from core.conversation_scope import bind_scope, reset_scope

        tools = ToolAssembly()
        tools.tag_activated_tools.update({"bilibili_check_messages", "read_image"})
        owner = "user_webui:reader#one"
        tools._scope_discovered_tools[owner] = {"read_image", "other_tool"}
        tools.record_tool_use("bilibili_check_messages")
        tools.record_tool_use("read_image")
        token = bind_scope(scope)
        try:
            ctx = ContextAssembly(_pfc(), tools).build_execution_context(
                [], time.time(), 0, available_tool_names=frozenset({"read_image"}),
            )
        finally:
            reset_scope(token)
        assert ("动态发现: read_image" in ctx["content"]) == (scope == owner)
        assert "标签激活: read_image" in ctx["content"] and "热工具: read_image" in ctx["content"]
        assert "bilibili_check_messages" not in ctx["content"] and "other_tool" not in ctx["content"]

    @pytest.mark.parametrize("iteration", [0, 7, 50])
    def test_unlimited_execution_has_no_round_budget_warning(self, iteration: int) -> None:
        ctx = ContextAssembly(_pfc(), ToolAssembly()).build_execution_context(
            [], time.time(), iteration, safety_limit=0,
        )
        assert ctx["_layer"] == "exec_context"
        assert "最多" not in ctx["content"]
        assert "剩余" not in ctx["content"]
        assert "[轮次提醒]" not in ctx["content"]

    async def test_notification_is_in_dynamic_window_not_execution_tail(self, sqlite) -> None:
        from agent.config import MindConfig
        from agent.mind.cross_channel import build_cross_channel_narrative
        from agent.storage.data_center import ConversationData
        from agent.storage.storage_router import StorageRouter

        pfc = _pfc()
        await pfc.add_task(MessageUser(
            uid="web_user", session_id="other", text_content="在吗",
            adapter_key="webui",
        ))
        current = MessageUser(uid="web_user", session_id="cur", text_content="hi")
        ctx = ContextAssembly(pfc, ToolAssembly()).build_execution_context(
            [], time.time(), 0, anything=current, adapter_key="webui",
        )
        content = ctx["content"]
        assert "[会话通知]" not in content
        assert "在吗" not in content
        mind = SimpleNamespace(config=MindConfig(), pfc=pfc, conversation_data=ConversationData(StorageRouter(sqlite=sqlite)))
        dynamic = await build_cross_channel_narrative(mind, "user_webui:web_user#cur")
        assert all(m["_layer"] == "provider" for m in dynamic)
        assert "[会话通知]" in str(dynamic)
        assert "在吗" in str(dynamic)
        assert "switch_session" in str(dynamic)
        assert "user_webui:web_user#other" in pfc.pending_user.seen

    def test_no_pending_hint(self) -> None:
        pfc = _pfc()
        ctx = ContextAssembly(pfc, ToolAssembly()).build_execution_context([], time.time(), 0, anything=None)
        assert "内部思考（无频道、无默认收件人）" in ctx["content"]


# ==================================================================
# switch_session 工具
# ==================================================================

class TestSwitchSession:
    async def test_switch_enqueues_target_scope(self) -> None:
        from agent.mind.tools import session_tools

        pfc = _pfc()
        await pfc.add_task(MessageUser(
            uid="web_user", session_id="tab9", text_content="来看看",
            adapter_key="webui",
        ))
        mind = SimpleNamespace(
            pfc=pfc,
            _active_scopes=set(),
            driver=SimpleNamespace(request_cycle=MagicMock(), request_session_attention=MagicMock(return_value=False)),
        )
        mind_port.set(mind)  # type: ignore[arg-type]
        try:
            raw = await session_tools.switch_session("user_webui:web_user#tab9", reason="测试")
            result = json.loads(raw)
            assert result["ok"] is True
            assert result["scope"] == "user_webui:web_user#tab9"
            assert "user_webui:web_user#tab9" in pfc.pending_user.seen
            mind.driver.request_cycle.assert_called_once()
        finally:
            mind_port.unbind()

    async def test_repeated_handoff_preserves_pending_message_and_notification_watermark(self, monkeypatch) -> None:
        from agent.mind.tools import session_tools
        from core.conversation_scope import bind_scope, reset_scope

        pfc = _pfc()
        append = AsyncMock(return_value=True)
        monkeypatch.setattr(pfc, "append_notification", append)
        mind = SimpleNamespace(pfc=pfc, _active_scopes=set(), driver=SimpleNamespace(request_cycle=MagicMock(), request_session_attention=MagicMock(return_value=False)))
        mind_port.set(mind)
        token = bind_scope("user_webui:shared#origin")
        try:
            first = json.loads(await session_tools.switch_session("user_webui:shared#target"))
            signal = pfc.get_pending_signal("user_webui:shared#target")
            assert signal is not None
            timestamp = signal.created_ts_ns
            second = json.loads(await session_tools.switch_session("user_webui:shared#target"))
            assert first["status"] == second["status"] == "queued"
            assert second["current_scope"] == "user_webui:shared#origin"
            assert list(pfc.pending_user.queue) == ["user_webui:shared#target"]
            assert pfc.get_pending_signal("user_webui:shared#target").created_ts_ns == timestamp
            append.assert_awaited_once()
        finally:
            reset_scope(token)
            mind_port.unbind()

    async def test_switch_unknown_scope_rejected(self) -> None:
        from agent.mind.tools import session_tools

        pfc = _pfc()
        mind = SimpleNamespace(
            pfc=pfc,
            _active_scopes=set(),
            driver=SimpleNamespace(request_cycle=MagicMock(), request_session_attention=MagicMock(return_value=False)),
        )
        mind_port.set(mind)  # type: ignore[arg-type]
        try:
            raw = await session_tools.switch_session("user_nobody")
            result = json.loads(raw)
            assert "error" in result
        finally:
            mind_port.unbind()

    async def test_defer_only_presented_messages_and_reopen_on_correction(self, monkeypatch):
        from agent.mind.driver import MindDriver
        from agent.mind.notifications import build_cross_channel_narrative
        from agent.mind.tools import session_tools
        from core.conversation_scope import bind_scope, reset_scope

        pfc = _pfc()
        origin = MessageUser(uid="me", adapter_key="webui").entity_scope
        target = MessageUser(uid="peer", adapter_key="qq", text_content="麻烦你看看")
        await pfc.add_task(target)
        scope = target.entity_scope
        mind = SimpleNamespace(pfc=pfc, _active_scopes=set(), config=SimpleNamespace(
            cross_channel_enabled=True, cross_channel_narrative_max_items=2, cross_channel_narrative_max_chars=1200,
        ))
        mind.driver = MindDriver(mind)
        monkeypatch.setattr(mind.driver, "request_cycle", MagicMock())
        mind_port.set(mind)
        token = bind_scope(origin)
        try:
            with mind.driver.attention.enter(origin, allow_root=True):
                defer = session_tools.switch_session
                assert json.loads(await defer(scope, when="after_current"))["status"] == "unchanged"
                notice = await build_cross_channel_narrative(mind, origin)
                pfc.observe_notifications(notice)
                assert pfc.pending_conversations()[0]["state"] == "preview"
                pending = pfc.next_direct_input()
                assert pending and pending[0] == scope
                assert mind.driver.request_session_attention(scope, origin=origin)
                assert json.loads(await defer(scope, when="after_current"))["status"] == "deferred"
                assert not mind.driver.has_session_attention(origin)
                assert pfc.pending_conversations()[0]["state"] == "deferred"
                assert pfc.next_direct_input() is None
                assert pfc.pending_conversations()[0]["unhandled_seconds"] == 0
                assert "麻烦你看看" not in str(await build_cross_channel_narrative(mind, origin))
                await pfc.add_task(MessageUser(uid="peer", adapter_key="qq", text_content="先不用看了"))
                assert json.loads(await defer(scope, when="after_current"))["count"] == 1
                assert "先不用看了" in str(await build_cross_channel_narrative(mind, origin))
                assert pfc.pending_conversations()[0]["state"] == "pending"
                assert pfc.next_direct_input() and pending != pfc.next_direct_input()
                assert pfc.get_unread_count(scope) == 2
        finally:
            reset_scope(token)
            mind_port.unbind()

    async def test_list_sessions_reports_unread(self) -> None:
        from agent.mind.tools import session_tools

        pfc = _pfc()
        await pfc.add_task(MessageUser(
            uid="web_user", session_id="tab1", text_content="未读消息",
            adapter_key="webui",
        ))
        mind = SimpleNamespace(pfc=pfc, _active_scopes=set())
        mind_port.set(mind)  # type: ignore[arg-type]
        try:
            result = json.loads(await session_tools.list_sessions())
            assert result["session_count"] == 1
            entry = result["sessions"][0]
            assert entry["scope"] == "user_webui:web_user#tab1"
            assert entry["unread"] == 1
            assert entry["channel"] == "webui"
        finally:
            mind_port.unbind()


def test_internal_session_releases_observation_state_even_on_failure():
    from types import SimpleNamespace
    from unittest.mock import Mock

    import pytest

    from agent.context.prefix_guard import prefix_guard
    from agent.context.prompt_layers import prompt_cache_manager
    from agent.mind.think_session import think_session

    scope = "reflect:disposable-cache-test"
    messages = [{"role": "system", "content": "stable", "_layer": "stable"}]
    with pytest.raises(RuntimeError, match="interrupted"):
        with think_session(SimpleNamespace(clear_dynamic_tools=Mock()), scope, with_token=False):
            prefix_guard.check(scope, messages, kind="reflect")
            prompt_cache_manager.get_or_build(scope, "stable", "transient-test", lambda: "stable")
            raise RuntimeError("interrupted")
    assert (scope, "reflect") not in prefix_guard._chains
    assert all(scope not in entry.scopes for entry in prompt_cache_manager._entries.values())


async def test_reflect_releases_temporary_state_and_keeps_parent_on_cancel(monkeypatch, tmp_path):
    import asyncio

    import pytest

    from agent.context import snapshot
    from agent.llm.prompt_cache import _scope_last_call, observe_scope_idle, release_scope_idle
    from agent.mind.think_session import think_session
    from agent.mind.tool_activation import tool_activation
    from agent.mind.tool_assembly import ToolAssembly

    ta = ToolAssembly()
    scope, child = build_entity_scope("user", "webui", "parent-test"), "reflect:child-test"
    captures = snapshot.ContextSnapshot()
    captures.set_continuous(True)
    monkeypatch.setattr(snapshot, "context_snapshot", captures)
    monkeypatch.setattr(snapshot, "_SNAPSHOT_DIR", str(tmp_path))
    try:
        with think_session(ta, scope, with_token=False):
            tool_activation.activate("p")
            observe_scope_idle(scope)
            await ta.get_active_tool_schemas(scope=scope)
            with pytest.raises(asyncio.CancelledError):
                with think_session(ta, child):
                    tool_activation.activate("a")
                    tool_activation.deactivate("b")
                    status = ContextAssembly(_pfc(), ta).build_execution_context(
                        [], time.time(), 0, temporary_scope=True,
                    )
                    assert "任务退出自动回收" in status["content"] and "常驻" not in status["content"]
                    recovery = ContextAssembly(_pfc(), ta).build_execution_context(
                        [], time.time(), 2, safety_limit=3, temporary_scope=True, summary_only=True,
                    )
                    assert "end_reply" not in recovery["content"] and "已激活工具分组" not in recovery["content"]
                    observe_scope_idle(child)
                    tools = await ta.get_active_tool_schemas(scope=child)
                    await captures.try_capture([{"role": "user", "content": "sample"}], tools, "m", scope=child)
                    assert child not in ta._scope_order
                    raise asyncio.CancelledError
            assert not tool_activation.is_active("a", child)
            assert not tool_activation.is_deactivated("b", child)
            assert not captures._baselines
            assert captures.get()["scope"] == child
            assert child not in _scope_last_call and child not in ta._scope_frozen_tool_names
        assert tool_activation.is_active("p", scope)
        assert scope in _scope_last_call and scope in ta._scope_frozen_tool_names
    finally:
        tool_activation.clear_scope(scope)
        release_scope_idle(scope)
