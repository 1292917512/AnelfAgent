"""决策目标规范化解析回归测试（2026-09-16 影子会话事故）。

事故链：元决策 decide 的 target 是 LLM 自由文本——旧格式 user_123 经
require_pending=False 分支拼出裸 id 会话（真实待回复条目不被消费，随后
重复触发补提轮）；qq:123 / qq_123 经主动消息兜底整串塞进 uid 拼出双前缀
会话。内部触发轮的 [已执行操作摘要] 因此落进影子 scope（user:qq:qq:1292917512
等 7 条实证，09-14 起错位）。

收敛：决策目标一律先规范化（normalize_target_scope）——无法唯一解析的
回退队列消费（REPLY）或放弃（PROACTIVE）；队列内不可路由条目就地清除。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from agent.messages.presets import MessageAssistant, MessageAssistantGroup
from agent.mind.decisions import (
    execute_reply,
    normalize_target_scope,
    pop_next_reply_target,
    resolve_reply_target,
    routable_target,
)
from agent.mind.prefrontal_cortex import PrefrontalCortex
from agent.mind.reply_reasoning import ReplyReasoning

_UID = 1292917512
_CANONICAL = "user_qq:1292917512"


def _mind(*, queued: tuple[str, ...] = (), registered: tuple[tuple[str, str], ...] = ()) -> Any:
    pfc = PrefrontalCortex(SimpleNamespace())  # type: ignore[arg-type]
    for scope in queued:
        (pfc.pending_group if scope.startswith("group_") else pfc.pending_user).append(scope)
    for scope, adapter in registered:
        pfc.set_adapter_key(scope, adapter)
    return SimpleNamespace(pfc=pfc, _active_scopes=set())


def _reply_mind(*, queued: bool = True) -> Any:
    mind = _mind(queued=(_CANONICAL,) if queued else ())
    mind._reply_activated_at = {}
    mind._reply_idle_event = asyncio.Event()
    mind._reply_idle_event.set()
    mind._reset_phase_if_idle = Mock()
    mind.set_phase = Mock()
    mind.models = SimpleNamespace(llm=None)
    mind.reply_reasoning = ReplyReasoning(mind.pfc)
    mind.conversation_data = SimpleNamespace(router=SimpleNamespace(sqlite=AsyncMock()))
    mind.reply = AsyncMock(return_value=True)
    return mind


@pytest.mark.parametrize("stage", ["record_reply_checkpoint", "clear_reply_checkpoint"])
async def test_cancelled_checkpoint_releases_conversation(stage: str) -> None:
    from agent.mind.autonomous import Decision, DecisionType

    mind = _reply_mind()
    sqlite = mind.conversation_data.router.sqlite
    getattr(sqlite, stage).side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await execute_reply(mind, Decision(type=DecisionType.REPLY, target=_CANONICAL))
    assert not mind._active_scopes and not mind._reply_activated_at
    assert mind._reply_idle_event.is_set()
    mind._reset_phase_if_idle.assert_called_once()
    assert mind.reply.await_count == (0 if stage == "record_reply_checkpoint" else 1)


async def test_setting_changed_during_checkpoint_applies_to_the_first_request() -> None:
    from agent.llm import LLMClient, LLMClientConfig
    from agent.llm.reply_reasoning import ReplyPreference
    from agent.mind.autonomous import Decision, DecisionType

    mind = _reply_mind()
    client = LLMClient(LLMClientConfig(name="demo", model="demo", supports_reasoning=True,
                                      thinking={"param": "enable_thinking", "on": True, "off": False}))
    mind.models.llm = client
    manager = mind.reply_reasoning
    mind.conversation_data.router.sqlite.record_reply_checkpoint.side_effect = (
        lambda *_args, **_kwargs: manager.update(_CANONICAL, "demo", "off"))
    observed = []

    async def reply(message, **kwargs) -> bool:
        with manager.turn(message.entity_scope, client, message.reply_reasoning):
            observed.append(manager.options(message.entity_scope, client, 1, None))
        return True

    mind.reply = reply
    assert await execute_reply(mind, Decision(type=DecisionType.REPLY, target=_CANONICAL))
    assert observed == [{"_reply_effort": ReplyPreference(model_id="demo", effort="off")}]
    assert manager.options(_CANONICAL, client, 1, None) is None


class TestNormalizeTargetScope:
    async def test_stale_explicit_target_does_not_consume_another_conversation(self) -> None:
        from agent.mind.autonomous import Decision, DecisionType
        mind = _mind(queued=(_CANONICAL,))
        await execute_reply(mind, Decision(type=DecisionType.REPLY, target="user_webui:missing"))
        assert [row[0] for row in mind.pfc.peek_all_tasks()] == [_CANONICAL]

    def test_canonical_scope_passthrough(self) -> None:
        mind = _mind()
        assert normalize_target_scope(mind, "user_qq:123") == "user_qq:123"
        assert normalize_target_scope(mind, "group_qq:456") == "group_qq:456"
        assert normalize_target_scope(mind, "user_webui:u#chat1") == "user_webui:u#chat1"

    def test_legacy_prefix_resolved_from_known_scopes(self) -> None:
        """旧格式 user_123 按已知会话补频道前缀，不再产出裸 id scope。"""
        mind = _mind(queued=(_CANONICAL,))
        assert normalize_target_scope(mind, f"user_{_UID}") == _CANONICAL
        mind = _mind(queued=("group_qq:1104224649",))
        assert normalize_target_scope(mind, "group_1104224649") == "group_qq:1104224649"

    def test_bare_id_resolved_from_known_scopes(self) -> None:
        mind = _mind(queued=(_CANONICAL,))
        assert normalize_target_scope(mind, str(_UID)) == _CANONICAL

    def test_channel_prefix_forms_resolved(self) -> None:
        """qq:123 与下划线变体 qq_123 均命中已知会话，不拼双前缀。"""
        mind = _mind(queued=(_CANONICAL,))
        assert normalize_target_scope(mind, f"qq:{_UID}") == _CANONICAL
        assert normalize_target_scope(mind, f"qq_{_UID}") == _CANONICAL

    def test_registry_only_scope_resolves(self) -> None:
        """无待回复条目但路由登记在案（主动消息场景）同样可解析。"""
        mind = _mind(registered=((_CANONICAL, "qq"),))
        assert normalize_target_scope(mind, str(_UID)) == _CANONICAL

    def test_ambiguous_bare_id_refused(self) -> None:
        """同 base id 命中多个会话（user/group 同号）时拒绝猜测。"""
        mind = _mind(queued=("user_qq:7", "group_qq:7"))
        assert normalize_target_scope(mind, "7") == ""

    def test_unknown_target_refused(self) -> None:
        mind = _mind(queued=(_CANONICAL,))
        for bad in ("hello", "404", "user_404", "", "  "):
            assert normalize_target_scope(mind, bad) == ""


class TestResolveReplyTarget:
    async def test_legacy_target_consumes_canonical_entry(self) -> None:
        """旧格式目标消费的是规范化后的真实条目——不再残留补提轮。"""
        mind = _mind(queued=(_CANONICAL,))
        msg = resolve_reply_target(mind, f"user_{_UID}")
        assert isinstance(msg, MessageAssistant)
        assert msg.uid == _UID
        assert msg.adapter_key == "qq"
        assert msg.entity_scope == _CANONICAL
        assert mind.pfc.peek_all_tasks() == []

    async def test_channel_prefix_target_consumes_entry(self) -> None:
        mind = _mind(queued=(_CANONICAL,))
        msg = resolve_reply_target(mind, f"qq:{_UID}")
        assert msg is not None
        assert msg.adapter_key == "qq"
        assert mind.pfc.peek_all_tasks() == []

    async def test_unresolvable_target_keeps_queue(self) -> None:
        """无法解析的目标不动队列，由调用方回退顺序消费。"""
        mind = _mind(queued=(_CANONICAL,))
        assert resolve_reply_target(mind, "nonsense") is None
        assert mind.pfc.peek_all_tasks() != []

    async def test_active_scope_not_consumed(self) -> None:
        mind = _mind(queued=(_CANONICAL,))
        mind._active_scopes.add(_CANONICAL)
        assert resolve_reply_target(mind, _CANONICAL) is None
        assert mind.pfc.peek_all_tasks() != []


class TestRoutableTarget:
    def test_canonical_target_without_queue(self) -> None:
        """主动消息到显式规范 scope 不要求待回复事实。"""
        mind = _mind()
        msg = routable_target(mind, "user_qq:123")
        assert isinstance(msg, MessageAssistant)
        assert msg.uid == 123
        assert msg.adapter_key == "qq"

    def test_group_target(self) -> None:
        mind = _mind()
        msg = routable_target(mind, "group_qq:456")
        assert isinstance(msg, MessageAssistantGroup)
        assert msg.group_id == 456
        assert msg.adapter_key == "qq"

    def test_known_scope_by_bare_id(self) -> None:
        mind = _mind(registered=((_CANONICAL, "qq"),))
        msg = routable_target(mind, str(_UID))
        assert msg is not None
        assert msg.entity_scope == _CANONICAL

    def test_unknown_target_refused_no_shadow(self) -> None:
        """无法唯一解析的目标直接放弃——不再产出 qq:qq: / qq_ 影子会话。"""
        mind = _mind()
        for bad in (f"qq:{_UID}", f"qq_{_UID}", str(_UID), "proactive"):
            assert routable_target(mind, bad) is None


class TestPopNextPurgesUnroutable:
    async def test_adapterless_entry_purged_valid_returned(self) -> None:
        """缺频道前缀的队列条目就地清除，后面的规范条目正常返回。"""
        mind = _mind(queued=("user_1", "user_qq:2"))
        target = await pop_next_reply_target(mind)
        assert target is not None
        assert target.uid == 2
        assert target.adapter_key == "qq"
        assert mind.pfc.has_pending_tasks() is False

    async def test_all_unroutable_leaves_queue_empty(self) -> None:
        mind = _mind(queued=("user_1", "2", "_global"))
        assert await pop_next_reply_target(mind) is None
        assert mind.pfc.has_pending_tasks() is False


class TestProactiveEmptyConversation:
    """PROACTIVE 决策对空会话（从未有过用户消息）前置放弃，不进入回复周期。"""

    async def test_proactive_aborts_on_empty_conversation(self, monkeypatch) -> None:
        from agent.mind import decisions as de

        async def _empty(_scope: str):
            return False

        monkeypatch.setattr(de, "_hb_append", lambda _text: None)
        monkeypatch.setattr(
            "agent.channel.outbound_guard.target_has_interaction", _empty)

        mind = _reply_mind()
        await de.execute_proactive(mind, _decision(target=_CANONICAL, content="在吗"))
        mind.reply.assert_not_awaited()
        assert [row[0] for row in mind.pfc.peek_all_tasks()] == [_CANONICAL]

    async def test_proactive_proceeds_when_interacted(self, monkeypatch) -> None:
        from agent.mind import decisions as de

        async def _interacted(_scope: str):
            return True

        monkeypatch.setattr(de, "_hb_append", lambda _text: None)
        monkeypatch.setattr(
            "agent.channel.outbound_guard.target_has_interaction", _interacted)

        mind = _reply_mind(queued=False)
        await de.execute_proactive(mind, _decision(target=_CANONICAL, content="在吗"))
        assert mind.reply.await_count == 1
        # 所有权登记在 finally 中注销，不残留
        assert mind._active_scopes == set()
        assert mind._reply_activated_at == {}

    async def test_query_failure_fails_open(self, monkeypatch) -> None:
        """空会话判定不可知（runtime 未就绪）按非空处理，不误伤正常决策。"""
        from agent.mind.decisions import _target_is_empty_conversation

        async def _unknown(_scope: str):
            return None

        monkeypatch.setattr(
            "agent.channel.outbound_guard.target_has_interaction", _unknown)
        assert await _target_is_empty_conversation(_CANONICAL) is False


def _decision(*, target: str, content: str, reason: str = ""):
    from agent.mind.autonomous import Decision, DecisionType

    return Decision(
        type=DecisionType.PROACTIVE, target=target, content=content, reason=reason,
    )


@pytest.mark.parametrize(("target", "interacted", "can_notify"), [
    (_CANONICAL, True, True),
    (_CANONICAL, False, False),
    ("", True, False),
    ("unknown", True, False),
])
async def test_tool_action_requires_explicit_output_tool(
    monkeypatch: pytest.MonkeyPatch, deliver_mock, target: str, interacted: bool, can_notify: bool,
) -> None:
    from unittest.mock import AsyncMock

    from agent.mind import decisions as de

    monkeypatch.setattr(de, "_hb_append", lambda _text: None)
    monkeypatch.setattr("agent.channel.outbound_guard.target_has_interaction", AsyncMock(return_value=interacted))
    mind = _mind(queued=(_CANONICAL,))
    pending = mind.pfc.peek_all_tasks()
    mind.char = SimpleNamespace(get_personality_msg=lambda: [])
    mind.reflect = AsyncMock(return_value="内部核对结论，不得自动发送")
    await de.execute_tool_action(mind, _decision(target=target, content="核对文件"))

    call = mind.reflect.await_args
    assert call.kwargs["allow_output_tools"] is (not target or can_notify)
    assert call.kwargs["adapter_key"] == ("qq" if can_notify else "")
    prompt = call.args[0][-1]["content"]
    assert "不会自动发送" in prompt
    if can_notify:
        assert "通过 send_message 发送" in prompt
        assert _CANONICAL in prompt
    assert mind.pfc.peek_all_tasks() == pending
    deliver_mock.assert_not_awaited()
