"""同轮新消息完整并入、水位隔离与回执去重。"""

import time
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent.mind.execution import messages as message_updates
from agent.mind.execution.messages import _merge_new_messages
from agent.mind.execution.state import RoundState, ThinkMode
from agent.mind.pending_inputs import PendingInput, PendingSignal
from agent.mind.reply_reasoning import ReplyReasoning


def _msgs(n: int, chars: int = 0) -> list:
    return [
        {"id": i + 1, "role": "user",
         "content": f"[time:t{i}] 消息{i}" + "长" * chars,
         "ts_ns": (i + 1) * 10}
        for i in range(n)
    ]


def _ctx(consumed: list, pending: PendingSignal | None = None) -> SimpleNamespace:
    pfc = SimpleNamespace(
        get_pending_signal=lambda scope: pending,
        collect_attachments=lambda scope, *, row_ids: nullcontext(({}, [])),
        consume_scope_task=lambda scope, **kwargs: consumed.append(scope),
    )
    return SimpleNamespace(
        mode=ThinkMode.REPLY,
        anything=SimpleNamespace(entity_scope="user_web:u1"),
        mind=SimpleNamespace(pfc=pfc, models=SimpleNamespace(), reply_reasoning=ReplyReasoning(pfc)),
        base_messages=[],
        active_tools=[],
        tool_chain=[],
        execution_steps=[],
        current_scope="user_web:u1",
        guardrail=SimpleNamespace(reset=lambda: None),
        adapter_key="webui",
    )


@pytest.fixture()
def fetch(monkeypatch):
    """替换 DB 查询为可控假数据，返回 (fetched_list_holder, calls)。"""
    holder = {"msgs": []}
    calls: list = []

    async def fake(mind, anything, since_ts, since_id=0):
        calls.append((since_ts, since_id))
        return holder["msgs"]

    monkeypatch.setattr(message_updates, "_fetch_new_messages", fake)
    return holder, calls


class TestMergeMessages:
    async def test_out_of_order_timestamps_do_not_replay_the_late_row(self, sqlite) -> None:
        ctx, state = _ctx([]), RoundState()
        ctx.mind.conversation_data = SimpleNamespace(router=SimpleNamespace(sqlite=sqlite))
        ctx.anything.scope_type, ctx.anything.scope_id = "user", "web:u1"
        for ts in (200, 100):
            await sqlite.append_conversation(scope_type="user", scope_id="web:u1", role="user",
                                              content=f"[uid:u1] 消息{ts}", ts_ns=ts)
        assert await _merge_new_messages(ctx, state)
        assert not await _merge_new_messages(ctx, state)
        assert [m["_source"]["ts_ns"] for m in ctx.tool_chain] == [100, 200]
        assert state.last_merged_ts == 200
        assert state.last_merged_id == max(m["_source"]["id"] for m in ctx.tool_chain)

    async def test_sent_messages_sync_once_without_duplicate_activity(self, fetch, monkeypatch) -> None:
        holder, _ = fetch
        receipt = "[delivery_mode:auto][delivery_status:unknown][delivery_scope:user_web:u1] 发送中断，请核对"
        holder["msgs"] = [
            {"id": 1, "ts_ns": 10, "role": "system", "content": receipt},
            {"id": 2, "ts_ns": 20, "role": "assistant", "content": "实际发送的回复"},
            {"id": 3, "ts_ns": 30, "role": "user", "content": "[time:now] 新消息"},
        ]
        ctx, state = _ctx([]), RoundState()
        ctx.tool_chain.append({"role": "system", "content": receipt, "_source": {"origin": "reply_delivery"}})
        observe = AsyncMock()
        monkeypatch.setattr("agent.context.observation.emit_context_update", observe)
        assert await _merge_new_messages(ctx, state)
        assert [m["content"] for m in ctx.tool_chain] == [receipt, "实际发送的回复", "[time:now] 新消息"]
        assert observe.await_args.args[0] == [holder["msgs"][-1]]
        assert state.last_merged_id == 3 and state.last_merged_ts == 30

    async def test_merges_all_and_consumes(self, fetch) -> None:
        holder, _ = fetch
        holder["msgs"] = _msgs(3)
        consumed: list = []
        pending = PendingSignal()
        now = time.time_ns()
        for row, age in ((2, 12), (4, 300)):
            pending.record(PendingInput(row, "来信", "web", row_id=row, received_ns=now - age * 10**9, addressed=True))
        ctx, state = _ctx(consumed, pending), RoundState()
        await _merge_new_messages(ctx, state)
        assert 12 <= state.delivery.wait_seconds < 300
        assert [m["content"] for m in ctx.tool_chain] == [m["content"] for m in holder["msgs"]]
        assert state.last_merged_ts == 30 and state.last_merged_id == 3
        assert consumed == ["user_web:u1"]  # 全量并入：消费待处理队列

    @pytest.mark.parametrize(("count", "chars"), [(50, 0), (3, 25000)])
    async def test_backlog_never_defers_the_latest_correction(self, fetch, count, chars) -> None:
        holder, calls = fetch
        holder["msgs"] = _msgs(count, chars)
        holder["msgs"][-1]["content"] = "[time:now] 先不要执行，我需要修改要求"
        consumed: list = []
        ctx, state = _ctx(consumed), RoundState()
        assert await _merge_new_messages(ctx, state)
        assert [m["content"] for m in ctx.tool_chain] == [m["content"] for m in holder["msgs"]]
        assert state.last_merged_id == count
        assert consumed == ["user_web:u1"]
        holder["msgs"] = []
        assert not await _merge_new_messages(ctx, state)
        assert calls[-1] == (count * 10, count)
        assert len(ctx.tool_chain) == count
