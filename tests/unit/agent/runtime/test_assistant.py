"""AgentAssistant 的消息受理、心跳热更与关停契约。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from agent.messages import MessageGroupUser, MessageUser
from agent.mind.mind import Mind
from agent.mind.prefrontal_cortex import PrefrontalCortex
from agent.runtime.assistant import AgentAssistant


def _admission_mind(*, work: str = "") -> Any:
    mind = Mind.__new__(Mind)
    mind.config = SimpleNamespace(cross_channel_window_minutes=30)
    mind._active_scopes = set()
    mind._reflect_depth = 0
    mind._reflecting = bool(work)
    mind.driver = SimpleNamespace(is_running=bool(work), is_busy=bool(work), current_work=work, request_cycle=Mock(), close=AsyncMock())
    mind.channel_manager = SimpleNamespace(reply=AsyncMock())
    mind.conversation_data = SimpleNamespace(add_conversation_record_by_everything=AsyncMock(return_value=True))
    mind.set_phase = Mock()
    mind._reset_phase_if_idle = Mock()
    entity = SimpleNamespace(add_conversations_num=lambda: 0, personality={})
    mind.pfc = PrefrontalCortex(SimpleNamespace(get_anything=AsyncMock(return_value=entity)))
    return mind


class TestFeelAdmission:
    async def test_transient_write_failure_retries_before_admission(self) -> None:
        mind = _admission_mind()
        write = mind.conversation_data.add_conversation_record_by_everything
        write.side_effect = [OSError("busy"), True]
        assistant = AgentAssistant(mind, heartbeat_enabled=False)
        message = MessageUser(uid="1", adapter_key="qq", text_content="确认一次")
        await assistant.feel(message)
        assert write.await_count == 2 and mind.pfc.get_unread_count(message.entity_scope) == 1
        mind.driver.request_cycle.assert_called_once()

    async def test_failed_perception_does_not_wake_driver(self) -> None:
        mind = _admission_mind()
        write = mind.conversation_data.add_conversation_record_by_everything
        write.side_effect = RuntimeError("write failed")
        assistant = AgentAssistant(mind, heartbeat_enabled=False)
        with pytest.raises(RuntimeError, match="write failed"):
            await assistant.feel(MessageUser(uid="1", adapter_key="qq", text_content="无法入库"))
        assert write.await_count == 2 and not mind.pfc.has_pending_tasks()
        mind.driver.request_cycle.assert_not_called()

    async def test_optional_steps_fail_independently_after_group_message_commit(self) -> None:
        mind = _admission_mind()
        mind.pfc.observe_channel = Mock(side_effect=OSError())
        mind.pfc._scan_message_tags = Mock(side_effect=ValueError())
        mind.pfc._handle_group_message = AsyncMock(side_effect=OSError())
        message = MessageGroupUser(uid="2", group_id="1", adapter_key="qq", to_me=True, text_content="定向")
        await AgentAssistant(mind, heartbeat_enabled=False).feel(message)
        mind.conversation_data.add_conversation_record_by_everything.assert_awaited_once()
        mind.driver.request_cycle.assert_called_once()
        mind.pfc.everything_data.get_anything.assert_awaited_once_with("1", "2", "qq")
        assert mind.pfc.has_pending_scope(message.entity_scope) and mind.pfc.message_revision == 1

    async def test_cancellation_after_admission_is_not_swallowed_or_retried(self) -> None:
        mind = _admission_mind()
        mind.pfc.everything_data.get_anything.side_effect = asyncio.CancelledError
        message = MessageUser(uid="1", adapter_key="qq", text_content="等待中止")
        with pytest.raises(asyncio.CancelledError):
            await AgentAssistant(mind, heartbeat_enabled=False).feel(message)
        mind.conversation_data.add_conversation_record_by_everything.assert_awaited_once()
        mind.driver.request_cycle.assert_called_once()

    @pytest.mark.parametrize("trigger", [True, False])
    async def test_duplicate_or_nontrigger_input_does_not_wake_driver(self, trigger: bool) -> None:
        mind = _admission_mind()
        mind.conversation_data.add_conversation_record_by_everything.return_value = not trigger
        assistant = AgentAssistant(mind, heartbeat_enabled=False)
        await assistant.feel(MessageUser(uid="1", adapter_key="qq", text_content="仅记录", trigger_mind=trigger))
        mind.driver.request_cycle.assert_not_called()
        assert not mind.pfc.has_pending_tasks()
        assert bool(mind.pfc.channel_snapshots) == (not trigger)


class TestBusyAdmission:
    """忙碌期间只受理消息与唤醒，不发送固定排队提示。"""

    @pytest.mark.parametrize("work", ["", "cycle", "heartbeat", "tick", "task:self_reflection"])
    async def test_busy_messages_are_admitted_without_automatic_reply(self, work: str) -> None:
        mind = _admission_mind(work=work)
        assistant = AgentAssistant(mind, heartbeat_enabled=False)
        try:
            for uid in ("1", "1", "2"):
                await assistant.feel(MessageUser(uid=uid, adapter_key="qq", text_content="补充消息"))
            assert mind.conversation_data.add_conversation_record_by_everything.await_count == mind.driver.request_cycle.call_count == 3
            assert mind.pfc.pending_inbox_stats()[0] == 2
            mind.channel_manager.reply.assert_not_called()
        finally:
            await assistant.stop()


class TestHeartbeatIntervalHotReload:
    """间隔配置热更：ConfigManager 监听在真实变更时唤醒进行中的 sleep 重排。"""

    @staticmethod
    def _fake_mind() -> Any:
        return SimpleNamespace(
            driver=SimpleNamespace(is_busy=False, close=AsyncMock()),
            execute_mind=AsyncMock(),
        )

    async def test_same_value_sync_does_not_wake(self) -> None:
        """同值写入不得重置 sleep 进度。"""
        assistant = AgentAssistant(self._fake_mind(), heartbeat_interval=300.0)
        assistant._loop = asyncio.get_running_loop()
        assistant._applied_interval = 300.0
        assistant._on_interval_config_changed("heartbeat_interval", 300.0)
        await asyncio.sleep(0)
        assert not assistant._interval_wake.is_set()

    async def test_real_change_wakes(self) -> None:
        assistant = AgentAssistant(self._fake_mind(), heartbeat_interval=300.0)
        assistant._loop = asyncio.get_running_loop()
        assistant._applied_interval = 300.0
        assistant._on_interval_config_changed("heartbeat_interval", 600.0)
        await asyncio.sleep(0)
        assert assistant._interval_wake.is_set()

    async def test_loop_applies_new_interval_after_wake(self, monkeypatch) -> None:
        """长 sleep 被配置变更唤醒，立即按新短间隔触发心跳。"""
        mind = self._fake_mind()
        assistant = AgentAssistant(mind, heartbeat_interval=3600.0)
        holder = [3600.0]
        monkeypatch.setattr(assistant, "_current_heartbeat_interval", lambda: holder[0])
        task = asyncio.create_task(assistant._heartbeat_loop())
        try:
            await asyncio.sleep(0.05)
            assert mind.execute_mind.await_count == 0
            holder[0] = 0.02
            assistant._on_interval_config_changed("heartbeat_interval", 0.02)
            for _ in range(200):
                await asyncio.sleep(0.01)
                if mind.execute_mind.await_count > 0:
                    break
            assert mind.execute_mind.await_count > 0
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def test_listener_removed_on_stop(self) -> None:
        """循环退出时注销监听，防重启后监听器泄漏重复唤醒。"""
        from core.config import ConfigManager

        assistant = AgentAssistant(self._fake_mind(), heartbeat_interval=3600.0)
        task = asyncio.create_task(assistant._heartbeat_loop())
        await asyncio.sleep(0.02)
        assert assistant._on_interval_config_changed in ConfigManager._listeners.get(
            "heartbeat_interval", [])
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        assert assistant._on_interval_config_changed not in ConfigManager._listeners.get(
            "heartbeat_interval", [])
