"""消息窗口时序（到达即写历史 + 循环内合并）单元测试。

复现问题场景：用户连续发送两条消息，第二条在 AI 回复期间到达。
修复前第二条消息等 LLM 分析结束后才入库（时序错乱，排在 AI 回复之后）；
修复后到达即按到达时间戳写入对话历史，并被 think_loop 合并机制并入当前上下文。
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
from collections import Counter
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any, List
from unittest.mock import AsyncMock

import pytest
from helpers.think_loop_fakes import (
    FakeMind,
    FakeModelInvoker,
    FakePFC,
    FakeToolAssembly,
    run_think_loop,
    text_result,
    tool_result,
)

from agent.channel.schemas import MessageSegment, SegmentType
from agent.llm.types import ChatResult, ImageContent, ToolCall
from agent.messages import EntityData, Everything, MessageGroupUser, MessageUser
from agent.mind.autonomous import MindPhase
from agent.mind.driver import MindDriver
from agent.mind.execution.messages import _user_initiated, snapshot_watermark
from agent.mind.execution.state import ThinkMode
from agent.mind.interrupt import InterruptRegistry
from agent.mind.mind import Mind
from agent.mind.think_session import think_session
from agent.runtime.assistant import AgentAssistant
from agent.storage.data_center import ConversationData
from agent.storage.storage_router import StorageDomain, StorageRouter
from core.tags import etag_all, format_time, get_time_tag, strip_functional_tags

# ------------------------------------------------------------------
# 到达时间戳与时间标签
# ------------------------------------------------------------------

class TestArrivalTimestamp:
    def test_time_tag_uses_created_ts(self) -> None:
        """时间标签取消息到达时间，而非字符串化时刻。"""
        ts = time.time_ns() - 60 * 1_000_000_000  # 1 分钟前到达
        msg = MessageUser(uid=1, created_ts_ns=ts)
        msg.set_text_content("你好")
        assert get_time_tag(ts) in str(msg)

    def test_time_tag_stable_across_calls(self) -> None:
        """多次字符串化时间标签不变（修复前每次取当前时间，处理完时间被改写）。"""
        msg = MessageUser(uid=1)
        msg.set_text_content("你好")
        first = str(msg)
        time.sleep(0.02)
        assert str(msg) == first

    def test_format_time_matches_time_tag(self) -> None:
        ts = time.time_ns()
        assert format_time(ts) == get_time_tag(ts)[len("[time:"):-1]


# ------------------------------------------------------------------
# 对话历史入库时序
# ------------------------------------------------------------------

@pytest.fixture
async def conv_data(sqlite):
    yield ConversationData(StorageRouter(sqlite=sqlite))


class TestConversationOrdering:
    async def test_inline_image_replay_keeps_the_reference_and_original_pixels(self, conv_data, tmp_path, monkeypatch):
        from agent.llm.llm_client import LLMClientConfig
        from agent.mind.execution.vision import apply_vision
        from core.path import ConfigPaths

        monkeypatch.setattr(ConfigPaths, "UPLOAD_DIR", tmp_path / "upload[1]")
        encoded = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        uri = f"data:image/png;base64,{encoded}"
        msg = MessageUser(uid=7, adapter_key="webui", adapter_message_id="photo", text_content="这是什么",
                          images=[ImageContent(data=uri, is_url=True)])
        assert await conv_data.add_conversation_record_by_everything(msg)
        replay = msg.model_copy(update={"created_ts_ns": time.time_ns(),
                                        "images": [ImageContent(data=encoded)]})
        assert not await conv_data.add_conversation_record_by_everything(replay)
        history = await conv_data.get_conversation_record_by_everything(msg)
        assert len(history) == 1 and encoded not in history[0]["content"]
        source = Path(dict(etag_all(history[0]["content"]))["media_path"])
        assert source.read_bytes() == base64.b64decode(encoded)
        assert list(source.parent.iterdir()) == [source]
        mind = FakeMind(rounds=[])
        mind.models.llm = SimpleNamespace(config=LLMClientConfig(name="v", supports_vision=True))
        request = await apply_vision(mind, history, {msg._conversation_row_id: msg.images})
        text, picture = request[0]["content"]
        assert text["text"] == history[0]["content"]
        assert picture["image_url"]["url"] == uri
        changed = msg.model_copy(update={"created_ts_ns": time.time_ns(),
                                         "images": [ImageContent(data=uri[:-4] + "AAAA")]})
        assert await conv_data.add_conversation_record_by_everything(changed)
        updated = await conv_data.get_conversation_record_by_everything(changed)
        assert len(updated) == 2
        assert Path(dict(etag_all(updated[1]["content"]))["media_path"]) != source
        assert source.read_bytes() == base64.b64decode(encoded)

    async def test_write_uses_arrival_ts(self, conv_data) -> None:
        """入库 ts_ns 为消息到达时间，保证历史严格按到达时序排列。"""
        arrival = time.time_ns() - 30 * 1_000_000_000
        msg = MessageUser(uid=1, created_ts_ns=arrival)
        msg.set_text_content("第一条")
        await conv_data.add_conversation_record_by_everything(msg)

        rows = await conv_data.router.sqlite.fetch_conversation(
            scope_type="user", scope_id="1", limit=10,
        )
        assert len(rows) == 1
        assert rows[0]["ts_ns"] == arrival

    async def test_late_processed_message_keeps_arrival_order(self, conv_data) -> None:
        """AI 回复先入库、用户消息（到达更早）后入库时，历史仍按到达时序排列。"""
        arrival = time.time_ns() - 5 * 1_000_000_000
        msg = MessageUser(uid=1, created_ts_ns=arrival)
        msg.set_text_content("处理期间到达的消息")
        await conv_data.router.append(
            StorageDomain.CONVERSATION,
            scope_type="user", scope_id="1", role="assistant", content="AI 回复",
        )
        await conv_data.add_conversation_record_by_everything(msg)

        rows = await conv_data.router.sqlite.fetch_conversation(
            scope_type="user", scope_id="1", limit=10,
        )
        assert [r["role"] for r in rows] == ["user", "assistant"]

    async def test_fetch_records_watermark_and_strips_ts(self, conv_data) -> None:
        """快照记录最大 ts_ns 水位，且返回记录不携带 ts_ns（防泄漏进 LLM 消息）。"""
        t1 = time.time_ns()
        await conv_data.router.append(
            StorageDomain.CONVERSATION,
            scope_type="user", scope_id="1", role="user", content="m1", ts_ns=t1,
        )
        await conv_data.router.append(
            StorageDomain.CONVERSATION,
            scope_type="user", scope_id="1", role="user", content="m2", ts_ns=t1 + 1,
        )
        records = await conv_data.get_conversation_record_by_everything(MessageUser(uid=1))

        assert [{"role": m["role"], "content": m["content"]} for m in records] == [
            {"role": "user", "content": "m1"},
            {"role": "user", "content": "m2"},
        ]
        assert snapshot_watermark(records) == (t1 + 1, 2)
        assert snapshot_watermark([]) == (0, 0)


# ------------------------------------------------------------------
# feel() 到达即感知
# ------------------------------------------------------------------

class TestFeelImmediateAccept:
    @pytest.mark.parametrize("message_id", ["", "platform-id"])
    async def test_committed_input_wakes_before_slow_profile_and_survives_failure(self, conv_data, message_id: str) -> None:
        mind = _QueuedMind(conv_data)
        assistant = AgentAssistant(mind, heartbeat_enabled=False)
        message = MessageUser(uid="1", adapter_key="qq", text_content="收到一次", adapter_message_id=message_id)
        started, release = asyncio.Event(), asyncio.Event()
        seen: list[frozenset[int]] = []

        async def profile(*args: object) -> None:
            await release.wait()
            raise OSError("profile unavailable")

        async def cycle(*, is_heartbeat: bool) -> None:
            seen.append(mind.pfc.get_pending_signal(message.entity_scope).row_ids)
            started.set()

        mind.pfc.everything_data.get_anything = profile
        mind._autonomous_cycle = cycle
        accepting = asyncio.create_task(assistant.feel(message))
        try:
            await asyncio.wait_for(started.wait(), 2)
            assert not accepting.done()
            original = message._conversation_row_id
            assert original > 0
            rows = await conv_data.router.sqlite.fetch_conversation(scope_type="user", scope_id="qq:1", limit=5)
            assert [row["id"] for row in rows] == [original]
            release.set()
            await accepting
            assert message._conversation_row_id == original
            await mind.driver.when_idle()
            assert seen == [frozenset({original})]
            assert mind.pfc.get_unread_count(message.entity_scope) == 1
            assert len(await conv_data.router.sqlite.pending_replies(0)) == 1
        finally:
            release.set()
            await asyncio.gather(accepting, return_exceptions=True)
            await assistant.stop()

    async def test_first_profile_finishing_after_reply_waits_for_maintenance(self, conv_data) -> None:
        mind = _QueuedMind(conv_data)
        assistant = AgentAssistant(mind, heartbeat_enabled=False)
        message = MessageUser(uid="1", adapter_key="qq", text_content="首次来信")
        batches: list[tuple[int, int]] = []

        async def profile(*args: object) -> EntityData:
            await asyncio.wait_for(mind.driver.when_idle(), 2)
            return EntityData(uid=message.uid, adapter_key=message.adapter_key)

        async def cycle(*, is_heartbeat: bool) -> None:
            batches.append((mind.pfc.get_unread_count(message.entity_scope), len(mind.pfc.peek_general_tasks())))
            mind.pfc.consume_scope_task(message.entity_scope)

        mind._autonomous_cycle = cycle
        mind.pfc.everything_data.get_anything = profile
        try:
            await assistant.feel(message)
            await asyncio.wait_for(mind.driver.when_idle(), 2)
            assert batches == [(1, 0)]
            assert mind.pfc.pending_analysis.popleft() == (0, message.uid, "qq")
            assert not mind.pfc.has_pending_tasks()
        finally:
            await assistant.stop()

    async def test_post_commit_error_does_not_replay_history(self, conv_data, monkeypatch: pytest.MonkeyPatch) -> None:
        mind = _QueuedMind(conv_data)
        assistant = AgentAssistant(mind, heartbeat_enabled=False)
        message = MessageUser(uid="1", adapter_key="qq", text_content="保留待处理")
        failure = AsyncMock(side_effect=RuntimeError("queue unavailable"))
        monkeypatch.setattr(mind.pfc, "add_task", failure)
        try:
            with pytest.raises(RuntimeError, match="queue unavailable"):
                await assistant.feel(message)
            failure.assert_awaited_once()
            assert not mind.driver.is_busy
            assert len(await conv_data.router.sqlite.pending_replies(0)) == 1
        finally:
            await assistant.stop()


# ------------------------------------------------------------------
# think_loop 循环内合并
# ------------------------------------------------------------------

class _MergeMemory(FakePFC):
    """记录媒体收集/工具重建调用次数的 PFC 替身。"""

    def __init__(self) -> None:
        super().__init__()
        self.consumed: List[int] = []
        self.attachments_collected: list[frozenset[int]] = []
        self.pending_images: dict = {}

    def consume_scope_task(self, scope, **kwargs) -> bool:
        self.consumed.append(scope)
        return True

    def collect_attachments(self, scope: str, *, row_ids: frozenset[int]) -> nullcontext[tuple[dict, list]]:
        self.attachments_collected.append(row_ids)
        images, self.pending_images = self.pending_images, {}
        return nullcontext((images, []))

class _MergeTools(FakeToolAssembly):
    def __init__(self) -> None:
        super().__init__()
        self.media_activated: List[tuple] = []
        self.tools_rebuilt = 0

    def activate_media_tools(self, images: list, media_segments: list) -> None:
        self.media_activated.append((images, media_segments))

    async def get_active_tool_schemas(self, adapter_key: str = "", scope: str = "") -> list:
        self.tools_rebuilt += 1
        return self.schemas


class _MergeModel(FakeModelInvoker):
    async def invoke(self, messages, tools, anything=None, *, tool_choice=None, options=None,
        stream=False, on_delta=None, purpose="reply", iteration=None, cache_tail_anchor=True,
        abort_event=None, on_tool_call_ready=None, tool_view=None):
        self._mind.llm_calls += 1
        self._mind.sent_messages.append(list(messages))
        return ChatResult(content="", tool_calls=[ToolCall(id="c1", name="end_reply", arguments="{}")], model="fake")



class _MergeMind(FakeMind):
    """LLM 首轮即 end_reply 的 Mind 替身，conversation_data 为真实临时库。"""

    def __init__(self, conv_data: ConversationData) -> None:
        super().__init__(
            pfc=_MergeMemory(), tool_assembly=_MergeTools(),
            config_overrides={"force_tool_use": True},
            tool_results={"end_reply": '{"ok": true, "action": "end_reply"}'},
        )
        self.conversation_data = conv_data
        self.model_invoker = _MergeModel(self)

    def _resolve_adapter_key(self) -> str:
        return "test"


def _attach_pending_work(mind):
    from unittest.mock import AsyncMock

    from agent.mind.prefrontal_cortex import PrefrontalCortex
    from agent.mind.reply_reasoning import ReplyReasoning

    entity = SimpleNamespace(add_conversations_num=lambda: 0, personality={})
    work = PrefrontalCortex(SimpleNamespace(get_anything=AsyncMock(return_value=entity)))
    mind.pfc = work
    mind.reply_reasoning = ReplyReasoning(work)
    return work


class _QueuedTools(FakeToolAssembly):
    def clear_when_idle(self, active_scopes: set[str], idle: asyncio.Event) -> None:
        self.clear_dynamic_tools()


class _QueuedMind(FakeMind):
    """真实受理、PFC、Driver 与回复循环；仅模型、工具外部效果和初始召回替换。"""

    def __init__(self, conv_data: ConversationData) -> None:
        super().__init__(tool_assembly=_QueuedTools(["switch_session", "send_message"]))
        self.conversation_data = conv_data
        _attach_pending_work(self)
        self._active_scopes: set[str] = set()
        self._reply_activated_at: dict[str, float] = {}
        self._reply_idle_event = asyncio.Event()
        self._reply_idle_event.set()
        self._reflecting = False
        self._reflect_depth = 0
        self._auto_cycle_retry = 0
        self.phase = MindPhase.IDLE
        self.interrupts = InterruptRegistry()
        self.driver = MindDriver(self)
        self.channel_manager = SimpleNamespace(reply=AsyncMock(), get=lambda _: None)
        self.heartbeat_engine = SimpleNamespace(tick=AsyncMock(return_value=[]))
        self.delivered_scopes: list[str] = []
        self.tool_scopes: list[tuple[str, str]] = []

    def set_phase(self, phase: MindPhase) -> None:
        self.phase = phase

    def _reset_phase_if_idle(self) -> None:
        Mind._reset_phase_if_idle(self)

    def _schedule_next_cycle(self, reason: str, *, backoff: bool = False) -> None:
        Mind._schedule_next_cycle(self, reason, backoff=backoff)

    async def accept_feel(self, anything: Everything) -> None:
        await Mind.accept_feel(self, anything)

    async def _autonomous_cycle(self, *, is_heartbeat: bool = False) -> None:
        await Mind._autonomous_cycle(self, is_heartbeat=is_heartbeat)

    async def reply(self, anything: Everything, *, adapter_key: str = "") -> bool:
        with think_session(self.tool_assembly, anything.entity_scope):
            base = await self.conversation_data.get_conversation_record_by_everything(anything)
            await run_think_loop(self, anything=anything, base_messages=base, completion={})
        return True

    async def execute_tool(self, tc: ToolCall) -> str:
        from agent.channel.delivery import delivery_tags, record_delivery
        from agent.mind.tools.session_tools import switch_session
        from core.conversation_scope import current_scope

        scope = current_scope()
        self.tool_scopes.append((scope, tc.name))
        if tc.name == "switch_session":
            return await switch_session(**json.loads(tc.arguments))
        if tc.name == "send_message":
            self.delivered_scopes.append(scope)
            record_delivery(scope)
            return json.dumps({"success": True, "delivery": delivery_tags("channel", "sent", scope)})
        return await super().execute_tool(tc)


@pytest.mark.parametrize("decision", ["switch", "continue", "notifications_off", "defer", "fail"])
async def test_reflection_receives_messages_and_drains_without_losing_work(
    conv_data: ConversationData, monkeypatch: pytest.MonkeyPatch, decision: str,
) -> None:
    from agent.context.message_schema import normalize_for_send
    from agent.mind.tools.ports import mind_port
    from core.conversation_scope import current_scope

    mind = _QueuedMind(conv_data)
    mind.config.cross_channel_enabled = decision != "notifications_off"
    assistant = AgentAssistant(mind, heartbeat_enabled=False)
    reflection_entered, reflection_release = asyncio.Event(), asyncio.Event()
    reply_entered, reply_release = asyncio.Event(), asyncio.Event()
    reflection_scope = "reflect:attention-test"
    messages = [
        MessageUser(uid="1", adapter_key="qq", text_content="第一条需求"),
        MessageUser(uid="1", adapter_key="qq", text_content="以这句补充为准"),
        MessageUser(uid="1", adapter_key="webui", session_id="other", text_content="同用户另一个频道"),
        MessageGroupUser(uid="2", group_id="3", adapter_key="qq", to_me=True, text_content="群里的定向请求"),
    ]
    selected = messages[0].entity_scope
    correction = MessageUser(uid="1", adapter_key="qq", text_content="模型请求期间的最终纠正")
    snapshots: dict[str, list[list[dict[str, Any]]]] = {}
    order: list[str] = []

    async def invoke(inputs: list[dict[str, Any]], tools: Any, anything: Any = None, **kwargs: Any) -> Any:
        scope = current_scope()
        sent = snapshots.setdefault(scope, [])
        sent.append(deepcopy(normalize_for_send(inputs)))
        order.append(scope)
        if scope == reflection_scope:
            if len(sent) == 1:
                reflection_entered.set()
                await reflection_release.wait()
                return tool_result("", ["recall"])
            if len(sent) == 2:
                if decision == "fail":
                    raise RuntimeError("reflection model unavailable")
                if decision == "switch":
                    return tool_result("", ["switch_session"], json.dumps({"scope": selected}))
                if decision in {"continue", "notifications_off"}:
                    return tool_result("", ["list_sessions"])
            return tool_result("", ["end_reply"])
        if scope == selected and len(sent) == 1:
            reply_entered.set()
            await reply_release.wait()
            return tool_result("", ["recall"])
        return tool_result("", ["send_message", "end_reply"])

    async def reflect(**kwargs: Any) -> list[str]:
        mind._reflecting = True
        try:
            with think_session(mind.tool_assembly, reflection_scope, with_token=False):
                await run_think_loop(mind, mode=ThinkMode.REFLECT,
                                     base_messages=[{"role": "user", "content": "原自主任务：检查已有记录"}])
        finally:
            mind._reflecting = False
        return []

    monkeypatch.setattr(mind.model_invoker, "invoke", invoke)
    mind.heartbeat_engine.tick.side_effect = reflect
    mind_port.set(mind)
    try:
        mind.driver.request_cycle(is_heartbeat=True)
        await asyncio.wait_for(reflection_entered.wait(), 2)
        for message in messages:
            await assistant.feel(message)
        assert {scope for scope, *_ in mind.pfc.peek_all_tasks()} == {m.entity_scope for m in messages}
        assert not mind.delivered_scopes
        mind.channel_manager.reply.assert_not_called()
        assert len(snapshots) == 1
        reflection_release.set()
        await asyncio.wait_for(reply_entered.wait(), 3)
        await assistant.feel(correction)
        reply_release.set()
        await asyncio.wait_for(mind.driver.when_idle(), 3)

        notices = str(snapshots[reflection_scope][1])
        if decision == "notifications_off":
            task = str(snapshots[reflection_scope])
            assert not any(message.text_content in task for message in [*messages, correction])
            assert selected not in task and "[自主工作中的新消息]" not in task
        else:
            assert all(message.text_content in notices for message in messages)
            assert "[自主工作中的新消息]" in notices
        assert Counter(mind.delivered_scopes) == Counter({m.entity_scope: 1 for m in messages})
        assert not mind.pfc.has_pending_tasks()
        for message in [*messages, correction]:
            final = snapshots[message.entity_scope][-1]
            assert sum(message.text_content in str(item["content"]) for item in final if item["role"] == "user") == 1
        assert correction.text_content not in str(snapshots[selected][0])
        assert mind.tool_scopes.count((reflection_scope, "recall")) == 1
        if decision in {"switch", "continue", "notifications_off"}:
            resumed = snapshots[reflection_scope][2]
            assert order[:5] == [reflection_scope, reflection_scope, selected, selected, reflection_scope]
            assert "原自主任务：检查已有记录" in str(resumed)
            assert "[返回原任务]" in str(resumed)
            assert "[自主工作中的新消息]" not in str(resumed)
            assert any(item["role"] == "tool" and item["tool_call_id"] == "tc_recall" for item in resumed)
            assert all(item.get("tool_call_id") != "tc_send_message" for item in resumed)
            assert current_scope() != selected
        else:
            assert order[:2] == [reflection_scope, reflection_scope]
            assert len(snapshots[reflection_scope]) == 2
        mind.channel_manager.reply.assert_not_called()
    finally:
        reflection_release.set()
        reply_release.set()
        await assistant.stop()
        mind_port.unbind()


@pytest.mark.parametrize("arrival", ["generation", "approval", "journal", "sent"])
async def test_new_direct_input_reconsiders_only_unsent_work(
    conv_data: ConversationData, monkeypatch: pytest.MonkeyPatch, arrival: str,
) -> None:
    mind = _QueuedMind(conv_data)
    assistant = AgentAssistant(mind, heartbeat_enabled=False)
    first = MessageUser(uid="1", adapter_key="qq", text_content="原请求")
    changes = [MessageUser(uid="1", adapter_key="qq", text_content=body)
               for body in ("另一件事", "还有一个细节")]
    snapshots: list[list[dict[str, Any]]] = []
    store = conv_data.router.sqlite
    append, execute = store.append_reply_tool_row, mind.execute_tool

    async def interject(phase: str) -> None:
        if phase == arrival and len(snapshots) == 1 and not changes[0]._conversation_row_id:
            for message in changes:
                await assistant.feel(message)

    async def invoke(inputs: list[dict[str, Any]], *args: Any, **kwargs: Any) -> ChatResult:
        snapshots.append(deepcopy(inputs))
        await interject("generation")
        if arrival == "sent" and len(snapshots) > 1:
            return tool_result("", ["end_reply"])
        return tool_result("", ["send_message", "end_reply"])

    async def approve(*args: Any, **kwargs: Any) -> None:
        await interject("approval")

    async def journal(*args: Any, **kwargs: Any) -> int:
        row = await append(*args, **kwargs)
        await interject("journal")
        return row

    async def dispatch(call: ToolCall) -> str:
        result = await execute(call)
        await interject("sent")
        return result

    monkeypatch.setattr(mind.model_invoker, "invoke", invoke)
    monkeypatch.setattr("agent.mind.execution.tool_execution.check_tool_permission", approve)
    monkeypatch.setattr(store, "append_reply_tool_row", journal)
    monkeypatch.setattr(mind, "execute_tool", dispatch)
    try:
        await assistant.feel(first)
        await asyncio.wait_for(mind.driver.when_idle(), 3)
        assert len(snapshots) == 2
        for change in changes:
            assert change.text_content not in str(snapshots[0])
            assert sum(change.text_content in str(item["content"]) for item in snapshots[1]
                       if item["role"] == "user") == 1
        receipts = [item["content"] for item in snapshots[1] if item["role"] == "tool"]
        assert len(receipts) == 2
        assert ("INPUT_REVISED" in receipts[0]) == (arrival != "sent")
        assert "INPUT_REVISED" in receipts[1]
        assert json.loads(receipts[1])["outcome"] == "deferred" and "error" not in json.loads(receipts[1])
        assert mind.delivered_scopes == [first.entity_scope]
        assert not mind.pfc.has_pending_tasks()
        mind.channel_manager.reply.assert_not_called()
    finally:
        await assistant.stop()


async def test_only_newly_addressed_group_rows_invalidate_decisions() -> None:
    pfc = _attach_pending_work(FakeMind())
    group = dict(uid="1", group_id="room", adapter_key="qq")
    for row, stamp, direct in [(7, 100, True), (8, 200, False), (9, 90, True)]:
        message = MessageGroupUser(**group, text_content="同一句话", to_me=direct, created_ts_ns=stamp)
        message._conversation_row_id = row
        await pfc.add_task(message)
        signal = pfc.get_pending_signal(message.entity_scope)
        assert signal.has_addressed_after(7) == (row == 9)
        assert not signal.has_addressed_after(row)


class TestThinkLoopMerge:
    async def test_attachments_follow_visible_rows_across_interrupt_and_delivery(self, conv_data):
        mind = FakeMind(rounds=[])
        work = _attach_pending_work(mind)
        stamp = time.time_ns()
        first, second, other = messages = [
            MessageUser(uid="1", adapter_key=adapter, created_ts_ns=stamp, text_content="附件",
                        images=[ImageContent(data=f"/photos/{name}.png")],
                        media_segments=[MessageSegment(type=SegmentType.FILE, file_id=name)])
            for adapter, name in (("qq", "a"), ("qq", "b"), ("telegram", "c"))
        ]
        for message in messages:
            assert await conv_data.add_conversation_record_by_everything(message)
            await work.add_task(message)
        all_ids = frozenset(m._conversation_row_id for m in messages)
        scope = first.entity_scope
        with pytest.raises(asyncio.CancelledError):
            with work.collect_attachments(scope, row_ids=all_ids) as (images, segments):
                assert len(images) == len(segments) == 2
                raise asyncio.CancelledError
        with work.collect_attachments(scope, row_ids=frozenset({second._conversation_row_id})) as (images, segments):
            assert images == {second._conversation_row_id: second.images}
            assert segments == second.media_segments
        with work.collect_attachments(scope, row_ids=all_ids) as (images, segments):
            assert images == {first._conversation_row_id: first.images}
            assert segments == first.media_segments
        await work.acknowledge_delivery(other.entity_scope, frozenset({other._conversation_row_id}))
        for current in (scope, other.entity_scope):
            with work.collect_attachments(current, row_ids=all_ids) as remaining:
                assert remaining == ({}, [])

    async def test_attachment_keeps_user_turn_and_owner_during_recall(self, conv_data, monkeypatch, tmp_path):
        from helpers.think_loop_fakes import current_fake_mind

        from agent.mind.execution.reply import reply_loop

        mind = FakeMind(rounds=[tool_result("", ["end_reply"])])
        mind.conversation_data = conv_data
        work = _attach_pending_work(mind)
        path = tmp_path / "计划[二].txt"
        path.write_text("项目计划", encoding="utf-8")
        first = MessageGroupUser(uid=1, group_id="team", adapter_key="qq", to_me=True, text_content="核对计划",
                                 media_segments=[MessageSegment(type=SegmentType.FILE, file_path=str(path))])
        url = "https://example.com/agenda.ogg"
        late = MessageGroupUser(uid=2, group_id="team", adapter_key="qq", to_me=True, text_content="再听录音",
                                media_segments=[MessageSegment(type=SegmentType.VOICE, url=url)])
        initial = []

        async def receive(message):
            assert await conv_data.add_conversation_record_by_everything(message)
            await work.add_task(message)

        async def recollect(_mind, *, anything, reply_effort=None):
            initial.extend(await conv_data.get_conversation_record_by_everything(anything))
            await receive(late)
            return initial.copy()

        await receive(first)
        monkeypatch.setattr("agent.mind.recall.coordinator.prepare_recollection", recollect)
        token = current_fake_mind.set(mind)
        try:
            await reply_loop(mind, first)
        finally:
            current_fake_mind.reset(token)

        assert _user_initiated(initial)
        inputs = [m for m in mind.sent_messages[0] if m.get("_source", {}).get("origin") == "conversation"]
        assert [m["role"] for m in inputs] == ["user", "user"]
        first_text, late_text = (m["content"] for m in inputs)
        assert ("media_path", path.as_posix()) in etag_all(first_text)
        assert "计划[" not in strip_functional_tags(first_text)
        assert url not in first_text and late_text.count(url) == 1
        assert "voice_to_text(audio_source=media_path)" in late_text
        assert "voice_to_text" not in strip_functional_tags(late_text)

    async def test_reply_preserves_each_image_owner_across_snapshot_and_merge(self, conv_data, monkeypatch):
        from helpers.think_loop_fakes import current_fake_mind

        from agent.llm.llm_client import LLMClientConfig
        from agent.mind.execution.reply import reply_loop

        mind = FakeMind(rounds=[tool_result("", ["end_reply"])])
        mind.conversation_data = conv_data
        mind.models.llm = SimpleNamespace(config=LLMClientConfig(name="local", supports_vision=True))
        work = _attach_pending_work(mind)
        stamp = time.time_ns()
        images = ["YQ==", "Yg==", "Yw==", "ZA=="]
        messages = [MessageGroupUser(uid=str(i), group_id="group", adapter_key="qq", to_me=True,
                                     created_ts_ns=stamp, text_content=f"图片 {i}", images=[ImageContent(data=data)])
                    for i, data in enumerate(images, 1)]

        async def receive(message):
            assert await conv_data.add_conversation_record_by_everything(message)
            await work.add_task(message)

        for m in messages[:2]:
            await receive(m)

        initial_ids = frozenset(m._conversation_row_id for m in messages[:2])
        with pytest.raises(asyncio.CancelledError):
            with work.collect_attachments(messages[0].entity_scope, row_ids=initial_ids) as (preparing, segments):
                assert preparing.keys() == initial_ids and not segments
                raise asyncio.CancelledError

        async def recollect(_mind, *, anything, reply_effort=None):
            snapshot = await conv_data.get_conversation_record_by_everything(anything)
            for m in messages[2:]:
                await receive(m)
            return [*snapshot, {"role": "user", "content": "工具图片提示", "_source": {"origin": "tool_media"}}]

        monkeypatch.setattr("agent.mind.recall.coordinator.prepare_recollection", recollect)
        token = current_fake_mind.set(mind)
        try:
            await reply_loop(mind, messages[0])
        finally:
            current_fake_mind.reset(token)
        first_request = mind.sent_messages[0]
        actual = {m["_source"]["id"]: [b["image_url"]["url"] for b in m["content"] if b["type"] == "image_url"]
                  for m in first_request if m.get("_source", {}).get("origin") == "conversation"}
        assert actual == {m._conversation_row_id: [f"data:image/jpeg;base64,{data}"]
                          for m, data in zip(messages, images, strict=True)}
        assert any(m["content"] == "工具图片提示" for m in first_request)

    async def test_claim_keeps_the_choice_of_the_last_uncancelled_input(
        self, conv_data: ConversationData, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from agent.llm import LLMClient, LLMClientConfig
        from agent.llm.reply_reasoning import ReplyPreference
        from agent.mind.decisions import resolve_reply_target
        from agent.mind.execution.reply import reply_loop
        from agent.mind.model_route import execution_client

        mind = _QueuedMind(conv_data)
        selected = LLMClient(LLMClientConfig(name="chosen"))
        default = LLMClient(LLMClientConfig(name="default"))
        mind.models = SimpleNamespace(llm=default, llm_manager=SimpleNamespace(get_enabled_client={"chosen": selected}.get))
        sessions = conv_data.router.sqlite.sessions
        preference = ReplyPreference(model_id="chosen", use_model=True, effort="model")
        for cid, choice in (("first", preference), ("withdrawn", None)):
            message = MessageUser(uid="sample", adapter_key="webui", adapter_message_id=cid,
                                  text_content=cid, reply_reasoning=choice)
            scope = message.entity_scope
            assert await sessions.reserve(scope, cid, cid)
            assert await conv_data.add_conversation_record_by_everything(message)
            await mind.pfc.add_task(message)
        target = resolve_reply_target(mind, scope)
        assert target and target.reply_reasoning is None
        assert (await sessions.cancel_queued(scope, "withdrawn"))["status"] == "cancelled"

        async def recall(_mind: Any, *, conversation_list: list[dict], **kwargs: Any) -> list[dict]:
            assert execution_client(mind.models) is selected
            assert "first" in str(conversation_list) and "withdrawn" not in str(conversation_list)
            return conversation_list

        monkeypatch.setattr("agent.mind.recall.coordinator.prepare_recollection", recall)
        monkeypatch.setattr("agent.mind.execution.reply.think_loop", AsyncMock())
        await reply_loop(mind, target)
        assert target.reply_reasoning == preference and execution_client(mind.models) is default

    @pytest.mark.parametrize("switch_at_dispatch", [False, True])
    async def test_reply_follows_the_snapshot_and_interjections_without_losing_images(
        self, conv_data: ConversationData, monkeypatch: pytest.MonkeyPatch, switch_at_dispatch: bool,
    ) -> None:
        from helpers.think_loop_fakes import current_fake_mind

        from agent.llm import LLMClient, LLMClientConfig
        from agent.llm.image_recovery import has_image_inputs, image_input_sources
        from agent.llm.reply_reasoning import ReplyPreference
        from agent.mind.execution import loop
        from agent.mind.execution.reply import reply_loop
        from agent.mind.model_route import execution_client

        text = LLMClient(LLMClientConfig(name="text", supports_vision=False))
        vision = LLMClient(LLMClientConfig(name="vision", supports_vision=True, vision_format="url"))
        source = "https://example.test/original.png"
        select = ReplyPreference(model_id="vision", use_model=True, effort="inherit")
        clients = {"vision": vision, "text": text}
        mind = FakeMind(rounds=[tool_result("", ["end_reply"]) for _ in range(3)], default_text=None)
        mind.models = SimpleNamespace(llm=text, llm_manager=SimpleNamespace(get_enabled_client=clients.get))
        mind.conversation_data = conv_data
        work = _attach_pending_work(mind)
        first = MessageUser(uid="sample", adapter_key="webui", text_content="核对原件")
        assert await conv_data.add_conversation_record_by_everything(first)
        first._reply_input_ids = frozenset({first._conversation_row_id})

        async def receive(body: str, choice: ReplyPreference | None, *, image: bool = False) -> None:
            msg = MessageUser(uid=first.uid, adapter_key="webui", text_content=body, reply_reasoning=choice,
                              images=[ImageContent(data=source, is_url=True)] if image else [])
            assert await conv_data.add_conversation_record_by_everything(msg)
            await work.add_task(msg)

        async def recall(_mind: Any, *, conversation_list: list[dict], **kwargs: Any) -> list[dict]:
            return conversation_list

        calls: list[tuple[str, bool]] = []
        invoke = mind.model_invoker.invoke
        prepare = loop.prepare_round_context

        async def rotate(*args: Any, **kwargs: Any) -> tuple[list[dict], bool]:
            prepared = await prepare(*args, **kwargs)
            if len(calls) == 1:
                mind.models.llm = text
            return prepared

        async def capture(messages: list[dict], *args: Any, **kwargs: Any) -> Any:
            model = execution_client(mind.models)
            assert isinstance(model, LLMClient)
            calls.append((model.config.name, has_image_inputs(messages)))
            if len(calls) == 1:
                if switch_at_dispatch:
                    mind.models.llm = vision
                await receive("跟随路由", None)
            elif len(calls) == 2:
                await receive("再看原图", select)
            return await invoke(messages, *args, **kwargs)

        await receive("补充原图", select, image=True)
        if switch_at_dispatch:
            monkeypatch.setattr(loop, "prepare_round_context", rotate)
        monkeypatch.setattr("agent.mind.recall.coordinator.prepare_recollection", recall)
        monkeypatch.setattr(mind.model_invoker, "invoke", capture)
        token = current_fake_mind.set(mind)
        try:
            await reply_loop(mind, first)
        finally:
            current_fake_mind.reset(token)
        assert calls == [("vision", True), ("text", False), ("vision", True)]
        assert "补充原图" in str(mind.sent_messages[1]) and source in str(mind.sent_messages[1])
        assert image_input_sources(mind.sent_messages[2]) == {source}
        assert execution_client(mind.models) is text

    async def test_each_call_includes_messages_and_notifications_arriving_during_preparation(self, conv_data, monkeypatch) -> None:
        from copy import deepcopy

        from agent.context.message_schema import normalize_for_send
        from agent.mind.execution import round_context

        current = MessageUser(uid="1", adapter_key="webui", session_id="a", text_content="开始处理")
        other = MessageUser(uid="1", adapter_key="qq", text_content="另一个会话的通知")
        mind = FakeMind(rounds=[tool_result("", ["recall"]), tool_result("", ["end_reply"])], default_text=None)
        mind.conversation_data = conv_data
        work = _attach_pending_work(mind)
        await conv_data.add_conversation_record_by_everything(current)
        prefix = [{"role": "system", "content": "STABLE", "_layer": "stable"},
                  *await conv_data.get_conversation_record_by_everything(current)]
        frozen_prefix = deepcopy(prefix)
        calls = 0

        async def arrive(message, text):
            message = message.model_copy(update={"text_content": text, "created_ts_ns": time.time_ns()})
            await conv_data.add_conversation_record_by_everything(message)
            await work.add_task(message)

        async def prepare(*args):
            nonlocal calls
            calls += 1
            if calls == 1:
                for index in range(25):
                    await arrive(current, f"补充 {index}")
                await arrive(current, "长文" * 11000)
                await arrive(current, "先不要执行，最后以这句话为准")
                for index in range(conv_data.max_size + 2):
                    await arrive(other, f"其他会话补充 {index}")
            else:
                await arrive(other, "其他会话的最新纠正")
            return [{"role": "system", "content": f"环境 {calls}", "_layer": "provider"}]

        invoke = mind.model_invoker.invoke
        async def invoke_with_arrival(*args, **kwargs):
            result = await invoke(*args, **kwargs)
            if mind.llm_calls == 1:
                await arrive(current, "模型请求期间到达")
            return result

        monkeypatch.setattr(round_context, "collect_provider_messages", prepare)
        monkeypatch.setattr(mind.model_invoker, "invoke", invoke_with_arrival)
        await run_think_loop(mind, anything=current, base_messages=prefix)
        first, second = mind.sent_messages
        assert first[:len(prefix)] == second[:len(prefix)] == frozen_prefix
        first_users = [message["content"] for message in first if message["role"] == "user"]
        assert len(first_users) == 28
        assert "先不要执行" in first_users[-1]
        assert "模型请求期间到达" not in str(first)
        assert sum("模型请求期间到达" in str(message) for message in second) == 1
        first_notices = [message for message in first if message.get("_source", {}).get("id")
                         and message.get("_source", {}).get("origin") == "cross_channel_narrative"]
        assert len(first_notices) == conv_data.max_size + 2
        assert all("[kind:notification]" in message["content"] for message in first_notices)
        assert "其他会话的最新纠正" in str(second)
        assert "其他会话的最新纠正" not in str(first)
        assert [message["content"] for message in second if message.get("_layer") == "provider"
                and not message.get("_source")] == ["环境 2"]
        assert not work.get_pending_signal(current.entity_scope)
        assert work.get_pending_signal(other.entity_scope) is not None
        assert normalize_for_send(first)[:len(prefix)] == normalize_for_send(prefix)
        assert any(message["role"] == "tool" for message in second)

    async def test_cross_reply_acknowledges_the_input_seen_by_the_model(self, conv_data, monkeypatch) -> None:
        from unittest.mock import AsyncMock

        from agent.channel.output_tools import execute_send_action
        from core.conversation_scope import bind_scope, reset_scope

        current = MessageUser(uid="1", adapter_key="webui", session_id="a", text_content="A 的请求")
        other = MessageUser(uid="1", adapter_key="qq", text_content="B 的请求")
        monkeypatch.setattr("agent.channel.outbound_guard._recent", {})
        monkeypatch.setattr("agent.channel.output_tools._validate_channel", lambda key: (object(), None))
        monkeypatch.setattr("agent.channel.output_tools._resolve_send_target", lambda *args: ("1", "private", ""))
        monkeypatch.setattr("agent.channel.output_tools.guard_outbound", lambda *args: None)
        monkeypatch.setattr("agent.channel.output_tools.guard_empty_conversation", AsyncMock(return_value=None))

        class CrossReplyModel(_MergeModel):
            async def invoke(self, *args, **kwargs):
                result = await super().invoke(*args, **kwargs)
                await execute_send_action(channel_id="qq", target_id="1", operation="消息",
                                          invoke=AsyncMock(return_value={"success": True}))
                return result

        mind = _MergeMind(conv_data)
        mind.model_invoker = CrossReplyModel(mind)
        work = _attach_pending_work(mind)
        for message in (current, other):
            await conv_data.add_conversation_record_by_everything(message)
            work.observe_channel(message, window_minutes=mind.config.cross_channel_window_minutes)
        await work.add_task(other)
        token = bind_scope(current.entity_scope)
        try:
            await run_think_loop(mind, anything=current,
                                 base_messages=await conv_data.get_conversation_record_by_everything(current))
        finally:
            reset_scope(token)
        assert any("B 的请求" in str(message) for message in mind.sent_messages[0])
        assert other.entity_scope not in work.pending_user.queue

    async def test_one_unavailable_scope_does_not_hide_other_live_conversations(self, conv_data, monkeypatch) -> None:
        from unittest.mock import AsyncMock

        from agent.mind.cross_channel import build_cross_channel_narrative

        monkeypatch.setattr("agent.channel.outbound_guard._recent", {})
        mind = _MergeMind(conv_data)
        work = _attach_pending_work(mind)
        messages = [MessageUser(uid="1", adapter_key=adapter, text_content=text)
                    for adapter, text in [("qq", "仍可感知的消息"), ("telegram", "暂时无法恢复的消息")]]
        for message in messages:
            await conv_data.add_conversation_record_by_everything(message)
            await mind.pfc.add_task(message)
            work.observe_channel(message, window_minutes=mind.config.cross_channel_window_minutes)
        sqlite = conv_data.router.sqlite
        await sqlite.fetch_live_conversation(scope_type="user", scope_id=messages[0].scope_id, limit=30)
        monkeypatch.setattr(sqlite, "_get_db", AsyncMock(side_effect=OSError("storage unavailable")))
        narrative = await build_cross_channel_narrative(mind, "user_webui:1#a")
        assert "仍可感知的消息" in str(narrative)
        assert "暂时无法恢复的消息" not in str(narrative)

    @pytest.mark.parametrize("with_new_message", [False, True])
    async def test_folded_tail_is_not_reintroduced_as_new_messages(self, conv_data, with_new_message) -> None:
        message = MessageUser(uid="1", adapter_key="webui", session_id="a")
        for text in ["保留的要求", "已放弃的步骤", "已放弃的结果"]:
            await conv_data.router.append(StorageDomain.CONVERSATION,
                scope_type=message.scope_type, scope_id=message.scope_id, role="user", content=text)
        sqlite = conv_data.router.sqlite
        rows = await sqlite.fetch_conversation(scope_type=message.scope_type, scope_id=message.scope_id, limit=10)
        await sqlite.create_conversation_fold(scope_type=message.scope_type, scope_id=message.scope_id,
            from_msg_id=rows[0]["id"], to_msg_id=rows[-1]["id"], summary="旧方向已放弃", folded_count=2)
        baseline = await conv_data.get_conversation_record_by_everything(message)
        assert "已放弃的步骤" not in str(baseline)
        if with_new_message:
            await conv_data.router.append(StorageDomain.CONVERSATION,
                scope_type=message.scope_type, scope_id=message.scope_id, role="user", content="请改用新方向")
        mind = _MergeMind(conv_data)
        await run_think_loop(mind, anything=message, base_messages=baseline)
        assert "已放弃的步骤" not in str(mind.sent_messages)
        assert "已放弃的结果" not in str(mind.sent_messages)
        assert ("请改用新方向" in str(mind.sent_messages)) is with_new_message
        assert snapshot_watermark(baseline) == (rows[-1]["ts_ns"], rows[-1]["id"])

    async def test_cross_channel_refresh_keeps_identity_and_stable_prefix(self, conv_data, monkeypatch) -> None:
        from unittest.mock import Mock

        from agent.channel.outbound_guard import note_outbound
        from core.conversation_scope import bind_scope, reset_scope

        monkeypatch.setattr("agent.channel.outbound_guard._recent", {})
        current = MessageUser(uid="1", adapter_key="webui", session_id="a", text_content="处理当前工作")
        others = [
            MessageUser(uid="1", adapter_key="qq", text_content="QQ 上的请求"),
            MessageUser(uid="1", adapter_key="webui", session_id="b", text_content="另一个 Web 会话"),
        ]
        await conv_data.add_conversation_record_by_everything(current)
        baseline = await conv_data.get_conversation_record_by_everything(current)

        class ConcurrentModel(_MergeModel):
            async def invoke(self, *args, **kwargs):
                result = await super().invoke(*args, **kwargs)
                if self._mind.llm_calls == 1:
                    incoming = MessageUser(uid="1", adapter_key="qq", text_content="QQ 更新了要求")
                    await conv_data.add_conversation_record_by_everything(incoming)
                    await self._mind.pfc.add_task(incoming)
                    await conv_data.router.append(StorageDomain.CONVERSATION,
                        scope_type="user", scope_id="qq:1", role="assistant", content="QQ 已收到进度")
                    await conv_data.router.append(StorageDomain.CONVERSATION,
                        scope_type=current.scope_type, scope_id=current.scope_id, role="user", content="继续")
                    await conv_data.router.append(StorageDomain.CONVERSATION,
                        scope_type="user", scope_id="telegram:1", role="assistant", content="主动投递的完整内容")
                    note_outbound("user_telegram:1", current.entity_scope, "主动投递")
                    return tool_result("", ["recall"])
                return result

        mind = _MergeMind(conv_data)
        mind.model_invoker = ConcurrentModel(mind)
        work = _attach_pending_work(mind)
        monkeypatch.setattr(work, "consume_scope_task", Mock(wraps=work.consume_scope_task))
        for message in [current, *others]:
            if message is not current:
                await conv_data.add_conversation_record_by_everything(message)
                await mind.pfc.add_task(message)
            work.observe_channel(message, window_minutes=mind.config.cross_channel_window_minutes)
        sqlite = conv_data.router.sqlite
        for scope_id in [current.scope_id, *(message.scope_id for message in others), "telegram:1"]:
            await sqlite.fetch_live_conversation(scope_type="user", scope_id=scope_id, limit=30)
        queries: list[str] = []
        db = await sqlite._get_db()
        await db.set_trace_callback(queries.append)
        token = bind_scope(current.entity_scope)
        try:
            await run_think_loop(mind, anything=current, base_messages=baseline)
        finally:
            reset_scope(token)
            await db.set_trace_callback(None)
        assert mind.llm_calls == 2
        assert not [sql for sql in queries if sql.lstrip().upper().startswith("SELECT") and "conversation_messages" in sql]
        for sent in mind.sent_messages:
            assert sent[:len(baseline)] == baseline
            dynamic = [m for m in sent if m.get("_source", {}).get("origin") == "cross_channel_narrative"]
            assert dynamic and all(m["_layer"] == "provider" for m in dynamic)
            text = "\n".join(m["content"] for m in dynamic)
            assert "[scope:user_qq:1][channel:qq][role:user]" in text
            assert "[scope:user_webui:1#b]" in text
            assert "[scope:user_webui:1#a]" not in text
        assert "QQ 更新了要求" not in str(mind.sent_messages[0])
        assert "QQ 已收到进度" not in str(mind.sent_messages[1])
        assert "QQ 更新了要求" in str(mind.sent_messages[1])
        assert "主动投递的完整内容" not in "\n".join(
            m.get("content", "") for m in mind.sent_messages[1] if isinstance(m.get("content"), str))
        assert all(call.args[0] == current.entity_scope for call in work.consume_scope_task.call_args_list)

    async def test_other_reader_cannot_advance_active_snapshot(self, conv_data) -> None:
        message = MessageUser(uid=1)
        await conv_data.router.append(StorageDomain.CONVERSATION,
            scope_type="user", scope_id="1", role="user", content="开始检查", ts_ns=100)
        baseline = await conv_data.get_conversation_record_by_everything(message)
        await conv_data.router.append(StorageDomain.CONVERSATION,
            scope_type="user", scope_id="1", role="user", content="先别执行，改成只读", ts_ns=100)
        await conv_data.get_conversation_record_by_everything(message)
        mind = _MergeMind(conv_data)
        await run_think_loop(mind, anything=message, base_messages=baseline)
        assert "先别执行，改成只读" in [m.get("content") for m in mind.sent_messages[0]]

    async def test_message_during_final_llm_call_continues_same_turn(self, conv_data) -> None:
        message = MessageUser(uid=1)
        await conv_data.add_conversation_record_by_everything(message)
        baseline = await conv_data.get_conversation_record_by_everything(message)

        class InterjectedModel(_MergeModel):
            async def invoke(self, *args, **kwargs):
                result = await super().invoke(*args, **kwargs)
                if self._mind.llm_calls == 1:
                    await conv_data.router.append(StorageDomain.CONVERSATION,
                        scope_type="user", scope_id="1", role="user", content="还有一件事")
                    return text_result("已完成前一项。")
                return result

        mind = _MergeMind(conv_data)
        mind.model_invoker = InterjectedModel(mind)
        await run_think_loop(mind, anything=message, base_messages=baseline)
        assert mind.llm_calls == 2
        assert "还有一件事" in [m.get("content") for m in mind.sent_messages[1]]

    async def test_sent_message_is_visible_without_restarting_turn(self, conv_data) -> None:
        message = MessageUser(uid=1)
        await conv_data.add_conversation_record_by_everything(message)
        baseline = await conv_data.get_conversation_record_by_everything(message)
        await conv_data.router.append(StorageDomain.CONVERSATION,
            scope_type="user", scope_id="1", role="assistant", content="已发送的进度")
        mind = _MergeMind(conv_data)
        await run_think_loop(mind, anything=message, base_messages=baseline)
        sent = [m for m in mind.sent_messages[0] if m.get("content") == "已发送的进度"]
        assert len(sent) == 1 and sent[0]["role"] == "assistant"
        assert mind.llm_calls == 1

    async def test_merges_message_arrived_after_snapshot(self, conv_data) -> None:
        """快照后到达（已实时入库）的新消息并入当前上下文，并消费待处理条目。"""
        t1 = time.time_ns()
        await conv_data.router.append(
            StorageDomain.CONVERSATION,
            scope_type="user", scope_id="1", role="user", content="第一条", ts_ns=t1,
        )
        # 快照（水位=t1）
        base_records = await conv_data.get_conversation_record_by_everything(MessageUser(uid=1))
        assert snapshot_watermark(base_records)[0] == t1

        # 循环期间到达的第二条消息：到达即入库（ts > 水位）
        await conv_data.router.append(
            StorageDomain.CONVERSATION,
            scope_type="user", scope_id="1", role="user", content="第二条", ts_ns=t1 + 1,
        )

        mind = _MergeMind(conv_data)
        await run_think_loop(
            mind, anything=MessageUser(uid=1),
            safety_limit=5, base_messages=list(base_records),
        )

        # LLM 收到的上下文中包含第二条消息
        flat = [m.get("content") for m in mind.sent_messages[0]]
        assert "第二条" in flat
        # 待处理条目已消费（不会另起周期重复回复）
        assert mind.pfc.consumed == ["user_1"]
        # 待处理媒体已清空（媒体标签随内容并入，不残留到后续周期）
        assert len(mind.pfc.attachments_collected) == 1
        assert mind.pfc.attachments_collected[0]

    async def test_snapshot_covered_message_not_remerged(self, conv_data) -> None:
        """快照已覆盖的消息（ts <= 水位）不重复并入。"""
        t1 = time.time_ns()
        await conv_data.router.append(
            StorageDomain.CONVERSATION,
            scope_type="user", scope_id="1", role="user", content="第一条", ts_ns=t1,
        )
        base_records = await conv_data.get_conversation_record_by_everything(MessageUser(uid=1))

        mind = _MergeMind(conv_data)
        await run_think_loop(
            mind, anything=MessageUser(uid=1),
            safety_limit=5, base_messages=list(base_records),
        )

        flat = [m.get("content") for m in mind.sent_messages[0]]
        assert flat.count("第一条") == 1
        assert mind.pfc.consumed == []

    async def test_merge_with_media_activates_tools(self, conv_data) -> None:
        """并入携带媒体的新消息时：激活媒体工具并重建工具集（供后续轮次识别图片）。"""
        t1 = time.time_ns()
        await conv_data.router.append(
            StorageDomain.CONVERSATION,
            scope_type="user", scope_id="1", role="user", content="第一条", ts_ns=t1,
        )
        base_records = await conv_data.get_conversation_record_by_everything(MessageUser(uid=1))
        await conv_data.router.append(
            StorageDomain.CONVERSATION,
            scope_type="user", scope_id="1", role="user",
            content="看看这个\n[media_type:image][media_path:/tmp/x.jpg]", ts_ns=t1 + 1,
        )

        mind = _MergeMind(conv_data)
        row = (await conv_data.get_conversation_record_by_everything(MessageUser(uid=1)))[-1]
        mind.pfc.pending_images = {row["_source"]["id"]: [ImageContent(data="/tmp/x.jpg")]}
        await run_think_loop(
            mind, anything=MessageUser(uid=1),
            safety_limit=5, base_messages=list(base_records),
        )

        # 媒体工具已激活且工具集已重建
        assert len(mind.tool_assembly.media_activated) == 1
        assert mind.tool_assembly.media_activated[0][0] and not mind.tool_assembly.media_activated[0][1]
        assert mind.tool_assembly.tools_rebuilt == 1


# ------------------------------------------------------------------
# 媒体工具激活（PFC.activate_media_tools）
# ------------------------------------------------------------------

class TestActivateMediaTools:
    def test_activates_by_image_and_segment_type(self) -> None:
        """按图片与媒体段类型激活对应标签工具（recognize_image / voice_to_text）。"""
        from agent.mind.tool_assembly import ToolAssembly
        from core.entity import EntityRegistry

        EntityRegistry.register_tool(
            name="test_recognize_image_x", func=lambda: "s",
            group="media", tags=["media:image"],
        )
        EntityRegistry.register_tool(
            name="test_voice_to_text_x", func=lambda: "s",
            group="media", tags=["media:voice"],
        )
        try:
            tools = ToolAssembly()
            seg = SimpleNamespace(type=SimpleNamespace(value="voice"))
            tools.activate_media_tools([SimpleNamespace(data="/tmp/x.jpg")], [seg])

            assert "test_recognize_image_x" in tools.tag_activated_tools
            assert "test_voice_to_text_x" in tools.tag_activated_tools
        finally:
            EntityRegistry.unregister("test_recognize_image_x")
            EntityRegistry.unregister("test_voice_to_text_x")

    def test_no_media_no_activation(self) -> None:
        from agent.mind.tool_assembly import ToolAssembly

        tools = ToolAssembly()
        tools.activate_media_tools([], [])
        assert not tools.tag_activated_tools


class TestInterjectionGuardrailReset:
    """用户插话重置工具守卫链（对齐 dsh repeat-tool-reminder）。"""

    @staticmethod
    def _genuine_user_msg(text: str) -> dict:
        """真实渠道到达的用户消息（带到达元数据标签）。"""
        return {"role": "user", "content": f"[time:2026年08月14日][uid:10001] {text}"}

    def test_genuine_user_message_resets_guardrail(self) -> None:
        from agent.mind.execution.messages import _maybe_reset_guardrail_for_interjection
        from agent.mind.guardrails import GuardrailConfig, GuardrailController
        ctl = GuardrailController(GuardrailConfig(enabled=True, exact_failure_warn_after=2))
        # 先累积失败计数
        ctl.after_call("read_file", '{"p": "/a"}', '{"error": "x"}')
        assert _maybe_reset_guardrail_for_interjection(ctl, [self._genuine_user_msg("等一下")])
        # 重置后计数归零：再失败一次不触发 warn（阈值 2）
        d = ctl.after_call("read_file", '{"p": "/a"}', '{"error": "x"}')
        assert d.action == "allow"

    def test_machine_user_message_no_reset(self) -> None:
        from agent.mind.execution.messages import _maybe_reset_guardrail_for_interjection
        from agent.mind.guardrails import GuardrailConfig, GuardrailController
        ctl = GuardrailController(GuardrailConfig(enabled=True, exact_failure_warn_after=2))
        ctl.after_call("read_file", '{"p": "/a"}', '{"error": "x"}')
        # 机器生成的 user 消息（无到达标签）不触发重置
        assert not _maybe_reset_guardrail_for_interjection(
            ctl, [{"role": "user", "content": "[系统任务] 继续"}])
        # 计数仍在：再失败一次即达 warn 阈
        d = ctl.after_call("read_file", '{"p": "/a"}', '{"error": "x"}')
        assert d.action == "warn"

    def test_empty_msgs_no_reset(self) -> None:
        from agent.mind.execution.messages import _maybe_reset_guardrail_for_interjection
        from agent.mind.guardrails import GuardrailConfig, GuardrailController
        ctl = GuardrailController(GuardrailConfig(enabled=True))
        assert not _maybe_reset_guardrail_for_interjection(ctl, [])


@pytest.mark.parametrize("switch_again", [False, True])
async def test_reply_can_yield_and_resume_without_crossing_recipients(conv_data, monkeypatch, switch_again):
    from agent.mind.tools import session_tools
    from agent.mind.tools.ports import mind_port
    from core.conversation_scope import current_scope

    mind = _QueuedMind(conv_data)
    assistant = AgentAssistant(mind, heartbeat_enabled=False)
    first = MessageUser(uid="1", adapter_key="webui", text_content="写报告")
    second = MessageGroupUser(uid="2", group_id="3", adapter_key="qq", to_me=True, text_content="补充数据")
    third = MessageUser(uid="3", adapter_key="telegram", text_content="确认方案")
    order = []
    attention = []

    async def invoke(inputs, *args, **kwargs):
        scope = current_scope()
        order.append(scope)
        attention.append([(f["scope"], f["state"]) for f in mind.driver.attention.snapshot()])
        if len(order) == 1:
            await assistant.feel(second)
            return tool_result("", ["switch_session"], json.dumps({"scope": second.entity_scope}))
        if scope == second.entity_scope:
            assert not mind.driver.request_session_attention(first.entity_scope, origin=scope)
            assert json.loads(await session_tools.switch_session(first.entity_scope))["status"] == "paused"
            if switch_again and len(order) == 2:
                await assistant.feel(third)
                return tool_result("", ["switch_session"], json.dumps({"scope": third.entity_scope}))
        if scope == third.entity_scope:
            await assistant.feel(MessageUser(uid="1", adapter_key="webui", text_content="只写摘要"))
        if scope == first.entity_scope and switch_again:
            assert "只写摘要" in str(inputs)
        if order.count(scope) == 2:
            returned = [m for m in inputs if m.get("_source", {}).get("origin") == "session_resume"]
            assert len(returned) == 1 and order[-2] in returned[0]["content"]
        return tool_result("", ["send_message", "end_reply"])

    monkeypatch.setattr(mind.model_invoker, "invoke", invoke)
    mind_port.set(mind)
    try:
        await assistant.feel(first)
        await asyncio.wait_for(mind.driver.when_idle(), 5)
        path = [first.entity_scope, second.entity_scope] + ([third.entity_scope] if switch_again else [])
        assert order == path + path[-2::-1]
        assert attention[len(path) - 1] == [(scope, "paused") for scope in path[:-1]] + [(path[-1], "active")]
        assert not mind.driver.attention.snapshot()
        assert mind.delivered_scopes == list(reversed(path))
        assert not await conv_data.router.sqlite.pending_replies(0)
        assert not mind.pfc.has_pending_tasks() and not mind._active_scopes
    finally:
        await assistant.stop()
        mind_port.unbind()
