"""会话记忆边界、Web 请求重放与工作反馈的联合持久化。"""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from agent.memory.access import effective_mode, memory_boundary, memory_denial, observe_inputs, sessions_port
from agent.memory.memory_store import MemoryStore
from agent.messages import MessageUser
from agent.mind.prefrontal_cortex import PrefrontalCortex
from agent.mind.tools import session_tools
from agent.storage.data_center import ConversationData
from agent.storage.session_state import RequestConflict
from agent.storage.sqlite_backend import SqliteBackend
from agent.storage.storage_router import StorageRouter
from agent.storage.work_history import WorkReceipt
from core.entity import EntityRegistry
from services.chat import ChatService, normalize_web_scope_id


def incoming(cid: str, text: str, session: str = "check") -> MessageUser:
    return MessageUser(uid="web_user", adapter_key="webui", session_id=session, adapter_message_id=cid,
                       text_content=text, to_me=True)


async def test_replay_and_work_evidence(sqlite: SqliteBackend) -> None:
    data = ConversationData(StorageRouter(sqlite=sqlite))
    msg = incoming("first", "部署")
    scope = msg.entity_scope
    store = sqlite.sessions
    assert sum(await asyncio.gather(*(store.reserve(scope, "first", "payload") for _ in range(8)))) == 1
    with pytest.raises(RequestConflict):
        await store.reserve(scope, "first", "other-attachment")
    assert await data.add_conversation_record_by_everything(msg)
    rid = msg._conversation_row_id
    assert (await store.receipt(scope, "first"))["row_id"] == rid
    assert (await store.receipt(msg.model_copy(update={"session_id": "elsewhere"}).entity_scope, "first"))["status"] == "unknown"
    ids = frozenset({rid})
    await store.progress(scope, ids, "turn", "running")
    await store.progress(scope, ids, "turn", "delivered")
    await store.progress(scope, ids, "other", "completed")
    await sqlite.insert_conversation(scope_type="user", scope_id=msg.scope_id, role="system", content="工作记录",
                                     work=WorkReceipt(scope, "已执行部署", input_ids=ids))
    assert await data.add_conversation_record_by_everything(incoming("second", "验收失败，请回滚"))
    await sqlite.close()
    assert not await store.reserve(scope, "first", "payload")
    assert (await store.receipt(scope, "first"))["status"] == "delivered"
    evidence = await sqlite.fetch_conversation_with_id(scope_type="user", scope_id=msg.scope_id, for_memory=True)
    assert [r["content"] for r in evidence if r.get("work_receipt")] == ["工作记录"]
    work, = await sqlite.recent_work(scope)
    assert "部署" in work.request and "回滚" in work.follow_up
    await sqlite.delete_conversation_by_id(rid)
    assert not (await sqlite.recent_work(scope))[0].request
    assert (await store.receipt(scope, "first"))["status"] == "unknown"


async def test_restart_only_reclaims_unsubmitted_web_receipts(tmp_path: Path) -> None:
    path = str(tmp_path / "chat.db")
    scope = incoming("first", "hello").entity_scope
    db = SqliteBackend(path)
    try:
        for cid in ("first", "second", "third"):
            assert await db.sessions.reserve(scope, cid, "same")
        msg = incoming("second", "hello")
        assert await ConversationData(StorageRouter(sqlite=db)).add_conversation_record_by_everything(msg)
        await db.sessions.progress(scope, frozenset({msg._conversation_row_id}), "turn", "running")
        await db.sessions.cancel_queued(scope, "third")
    finally:
        await db.close()

    db = SqliteBackend(path)
    try:
        with pytest.raises(RequestConflict):
            await db.sessions.reserve(scope, "first", "different")
        assert sum(await asyncio.gather(*(db.sessions.reserve(scope, "first", "same") for _ in range(6)))) == 1
        assert not await db.sessions.reserve(scope, "second", "same")
        assert (await db.sessions.receipt(scope, "second"))["row_id"] == msg._conversation_row_id
        assert not await db.sessions.reserve(scope, "third", "same")
        assert (await db.sessions.receipt(scope, "third"))["status"] == "cancelled"
    finally:
        await db.close()


async def test_restricted_rows_stay_private_after_reopening(sqlite: SqliteBackend, monkeypatch: pytest.MonkeyPatch) -> None:
    data = ConversationData(StorageRouter(sqlite=sqlite))
    msg = incoming("first", "仅在本轮处理")
    scope = msg.entity_scope
    monkeypatch.setattr(sessions_port, "_box", [sqlite.sessions])
    assert await data.add_conversation_record_by_everything(msg)
    with memory_boundary(scope, frozenset({msg._conversation_row_id})):
        await observe_inputs(scope, frozenset(), private=True)
        assert effective_mode(scope) == "read-only"
        await sqlite.sessions.set_mode(scope, "off")
        with memory_boundary("reflect:test"):
            assert effective_mode("reflect:test") == "off"
            await sqlite.sessions.set_mode(scope, "normal")
            assert effective_mode("reflect:test") == "off"
    await sqlite.sessions.set_mode(scope, "read-only")
    assert await data.add_conversation_record_by_everything(incoming("second", "只读记忆"))
    await sqlite.close()
    assert await sqlite.sessions.mode(scope) == "read-only"
    with monkeypatch.context() as patch:
        patch.setattr(EntityRegistry, "get", lambda name: SimpleNamespace(group="notes"))
        assert memory_denial("write_notes", scope)
        assert not memory_denial("read_notes", scope)
        await sqlite.sessions.set_mode(scope, "off")
        assert memory_denial("read_notes", scope)
    await sqlite.sessions.set_mode(scope, "normal")
    assert await data.add_conversation_record_by_everything(incoming("third", "普通消息"))
    rows = await sqlite.fetch_conversation_with_id(scope_type="user", scope_id=msg.scope_id, for_memory=True)
    assert len(rows) == 1 and "普通消息" in rows[0]["content"]
    visible = await sqlite.fetch_live_inputs(scope_type="user", scope_id=msg.scope_id,
                                             row_ids=(msg._conversation_row_id,), max_chars=100, limit=1)
    assert not visible
    assert len(await sqlite.fetch_conversation_with_id(scope_type="user", scope_id=msg.scope_id)) == 3


async def _enqueue(data: ConversationData, msg: MessageUser) -> int:
    assert await data.router.sqlite.sessions.reserve(msg.entity_scope, msg.adapter_message_id, "synthetic")
    assert await data.add_conversation_record_by_everything(msg)
    return msg._conversation_row_id


async def test_capture_waits_for_web_settlement_without_skipping_later_inputs(
    sqlite: SqliteBackend, store: MemoryStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agent.memory.auto_capture as capture
    from agent.memory.capture_state import CaptureItem

    data = ConversationData(StorageRouter(sqlite=sqlite))
    msg = incoming("withdraw", "错误代号 blueferry")
    scope = msg.entity_scope
    row = await _enqueue(data, msg)
    later = await _enqueue(data, incoming("replace", "实际代号 greenferry"))
    assert await sqlite.count_pending_conversation_embeddings() == 0
    source = {"scope_type": "user", "scope_id": msg.scope_id}
    rows = await sqlite.fetch_conversation_with_id(**source)
    await sqlite.acknowledge_inputs(scope, frozenset({later}), turn_id="second")
    assert await sqlite.count_pending_conversation_embeddings() == 1
    embedder = SimpleNamespace(embed_text=AsyncMock(return_value=[[1.0, 0.0]]))
    assert await sqlite.backfill_conversation_embeddings(embedder) == 1
    assert embedder.embed_text.await_args.args[0] == [rows[1]["content"]]
    monkeypatch.setattr(sessions_port, "_box", [sqlite.sessions])
    pipeline = capture.AutoCapturePipeline(SimpleNamespace(memory_store=store, embedder=None), sqlite)
    extraction = AsyncMock(return_value=[CaptureItem(content="实际代号 greenferry", source_index=0, quote="greenferry")])
    monkeypatch.setattr(pipeline, "_extract", extraction)
    monkeypatch.setattr(capture, "judge_write", AsyncMock(return_value={"action": "store"}))
    monkeypatch.setattr(capture, "get_config_bool", lambda key, default=True: key == "memory_auto_capture_enabled")
    await pipeline.run()
    extraction.assert_not_awaited()
    assert not await sqlite.sessions.valid_sources(rows)
    assert {r["id"] for r in await sqlite.pending_replies(0)} == {row}
    assert (await sqlite.sessions.cancel_queued(scope, "withdraw"))["status"] == "cancelled"
    await pipeline.run()
    extraction.assert_awaited_once()
    assert [r["id"] for r in extraction.await_args.args[0]] == [later]
    assert not await store.search_unified("blueferry")
    assert await store.search_unified("greenferry")


async def test_cancelled_sources_do_not_reenter_recall_after_upgrade(
    sqlite: SqliteBackend, store: MemoryStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent.memory import dedup
    from agent.memory.embedding import Embedder
    from agent.memory.memory_retriever import MemoryRetriever
    from agent.memory.memory_types import MemoryEntry, MemorySearchResult, MemoryType
    from agent.memory.provenance import capture_origin, merge_metadata

    monkeypatch.setattr(sessions_port, "_box", [sqlite.sessions])
    data = ConversationData(StorageRouter(sqlite=sqlite))
    msg = incoming("withdrawn", "旧版自动捕获的 coho")
    row_id = await _enqueue(data, msg)
    old = capture_origin(msg.entity_scope, [{"id": row_id, "ts_ns": msg.created_ts_ns}])
    elsewhere = capture_origin(incoming("other", "", "second").entity_scope, [{"id": row_id}])
    different_time = capture_origin(msg.entity_scope, [{"id": row_id, "ts_ns": msg.created_ts_ns + 10**9}])
    shared = merge_metadata(elsewhere, old)

    async def record(text: str, metadata: dict, source: str = "auto_capture") -> int:
        return await store.add(MemoryEntry(content=text, source=source, metadata=metadata,
                                           memory_type=MemoryType.SEMANTIC))

    retired = await record("coho obsoletefact", old)
    keep = [
        await record("coho independent", shared),
        await record("coho anotherchannel", elsewhere),
        await record("coho differenttime", different_time),
        await record("coho handwritten", old, "webui"),
        await record("coho noattribution", {}),
    ]
    original = await store.search_unified("coho")
    assert len(original) == 6
    await sqlite.sessions.cancel_queued(msg.entity_scope, "withdrawn")
    evidence: list[MemorySearchResult] = []
    hits = await store.search_unified("coho", evidence_candidates=evidence)
    assert {r.id for r in hits} == {f"mem:{mid}" for mid in keep}
    kept = next(r for r in hits if r.id == f"mem:{keep[0]}")
    assert kept.provenance["origins"] == elsewhere["origins"]
    assert all(r.id != f"mem:{retired}" for r in evidence)
    assert {r.id for r in await store.resolve_memory_references(original)} == {r.id for r in hits}

    fallback = await MemoryRetriever(store, Embedder())._fallback_recent(10)
    assert "obsoletefact" not in str(fallback) and "independent" in str(fallback)
    assert not await store.has_duplicate_content("coho obsoletefact", tags=[])
    candidates = await dedup.gather_dedup_candidates(store, None, "obsoletefact")
    assert all(item.id != retired for item in candidates)
    assert await dedup.apply_update(store, retired, "coho obsoletefact 补充", expected_version=1) is None
    entry = await store.get(retired)
    assert entry is not None
    entry.content = "coho humanrevision"
    assert await store.update(entry, expected_version=entry.version, actor="web")
    assert await store.search_unified("humanrevision")


async def test_running_and_recoverable_web_inputs_wait_for_final_receipt(sqlite: SqliteBackend) -> None:
    data = ConversationData(StorageRouter(sqlite=sqlite))
    msg = incoming("wait", "恢复后继续处理")
    ids = frozenset({await _enqueue(data, msg)})
    await sqlite.sessions.claim(msg.entity_scope, ids, "original")
    other = MessageUser(uid="42", adapter_key="qq", text_content="单独约定", to_me=True)
    assert await data.add_conversation_record_by_everything(other)

    async def eligible(db: SqliteBackend, sid: str) -> set[int]:
        rows = await db.fetch_conversation_with_id(scope_type="user", scope_id=sid, after_id=0, for_memory=True)
        return {m["id"] for m in rows}

    assert not await eligible(sqlite, msg.scope_id)
    assert await eligible(sqlite, other.scope_id) == {other._conversation_row_id}
    await sqlite.close()
    restarted = SqliteBackend(sqlite.db_path)
    try:
        assert (await restarted.sessions.receipt(msg.entity_scope, "wait"))["status"] == "unknown"
        assert not await eligible(restarted, msg.scope_id)
        await restarted.acknowledge_inputs(msg.entity_scope, ids, turn_id="resumed")
        assert await eligible(restarted, msg.scope_id) == ids
    finally:
        await restarted.close()


@pytest.mark.parametrize("stage", ["before", "queued", "accepted"])
async def test_cancel_is_durable_and_scoped(sqlite: SqliteBackend, stage: str) -> None:
    from agent.mind.interrupt import InterruptRegistry

    msg = incoming("stop", "准备一份说明")
    scope = msg.entity_scope
    data = ConversationData(StorageRouter(sqlite=sqlite))
    pfc = PrefrontalCortex(SimpleNamespace())
    mind = SimpleNamespace(interrupts=InterruptRegistry(), pfc=pfc)
    runtime = SimpleNamespace(mind=mind, data_center=SimpleNamespace(sqlite=sqlite))
    if stage == "accepted":
        await _enqueue(data, msg)
        row, = await sqlite.pending_replies(0)
        assert pfc.restore_input(row)
    elif stage == "queued":
        assert await sqlite.sessions.reserve(scope, "stop", "synthetic")
    with patch("services.chat.get_runtime", return_value=runtime):
        stop = await ChatService().interrupt_chat("check", "" if stage == "accepted" else "stop")
    assert stop["cancelled_input"] and not pfc.has_pending_scope(scope)
    await sqlite.close()
    assert not await sqlite.sessions.reserve(scope, "stop", "synthetic")
    assert not await data.add_conversation_record_by_everything(msg)
    assert (await sqlite.sessions.receipt(scope, "stop"))["status"] == "cancelled"
    assert await sqlite.pending_replies(0) == []
    assert not await data.get_conversation_record_by_everything(msg)
    if stage == "accepted":
        from services.chat import clean_message_for_display
        history, = await sqlite.fetch_conversation_with_id(scope_type="user", scope_id=msg.scope_id)
        assert clean_message_for_display(history)["delivery"] == "cancelled"
        assert not await sqlite.fetch_conversation(scope_type="user", scope_id=msg.scope_id, limit=1)
        assert not await sqlite.fetch_conversation_from_id("user", msg.scope_id, history["id"])
        assert not await sqlite.find_conversation_by_message_id("stop")
        assert await sqlite.count_pending_conversation_embeddings() == 0
    assert await sqlite.sessions.reserve(incoming("stop", "其他", "other").entity_scope, "stop", "synthetic")


async def test_settlement_is_owned_by_exact_turn(sqlite: SqliteBackend) -> None:
    data = ConversationData(StorageRouter(sqlite=sqlite))
    first, second = incoming("a", "整理清单"), incoming("b", "修改标题")
    scope = first.entity_scope
    a = frozenset({await _enqueue(data, first)})
    await sqlite.sessions.claim(scope, a, "A")
    await sqlite.acknowledge_inputs(scope, a, turn_id="late-turn", delivered=a)
    assert {r["id"] for r in await sqlite.pending_replies(0)} == a
    await sqlite.insert_conversation(scope_type="user", scope_id=first.scope_id, role="system", content="已整理",
                                    work=WorkReceipt(scope, "已整理", input_ids=a, turn_id="A"))
    await sqlite.close()
    assert (await sqlite.sessions.receipt(scope, "a"))["status"] == "completed"
    b = frozenset({await _enqueue(data, second)})
    await sqlite.sessions.claim(scope, b, "B")
    await sqlite.acknowledge_inputs(scope, a | b, turn_id="B", delivered=a | b)
    assert (await sqlite.sessions.receipt(scope, "b"))["status"] == "delivered"
    assert (await sqlite.sessions.receipt(scope, "a"))["turn_id"] == "A"
    assert await sqlite.pending_replies(0) == []


async def test_exclusion_survives_delayed_reply(sqlite: SqliteBackend, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sessions_port, "_box", [sqlite.sessions])
    data = ConversationData(StorageRouter(sqlite=sqlite))
    msg = incoming("private", "仅本轮使用代号 PINE")
    scope = msg.entity_scope
    await sqlite.sessions.set_mode(scope, "off")
    ids = frozenset({await _enqueue(data, msg)})
    await sqlite.sessions.set_mode(scope, "normal")
    await sqlite.close()
    with memory_boundary(scope, ids):
        await observe_inputs(scope, ids)
        assert effective_mode(scope) == "off"
        await sqlite.insert_conversation(scope_type="user", scope_id=msg.scope_id,
                                         role="assistant", content="收到，代号 PINE")
    assert not await sqlite.fetch_conversation_with_id(scope_type="user", scope_id=msg.scope_id, for_memory=True)
    await sqlite.acknowledge_inputs(scope, ids, turn_id="turn")
    with memory_boundary(scope):
        await observe_inputs(scope, ids)
        assert effective_mode(scope) == "normal"


@pytest.mark.parametrize("chat_id, user_id", [
    (None, "web_user"), ("default", "web_user"), ("default", "custom"), ("web_user", "web_user"),
    ("thread", "custom"), ("work:12", "web_user"),
])
async def test_default_chat_has_one_scope(sqlite: SqliteBackend, chat_id: str | None, user_id: str) -> None:
    """发送、历史、回执和记忆设置必须定位到同一会话。"""
    svc = ChatService()
    runtime = SimpleNamespace(data_center=SimpleNamespace(sqlite=sqlite))
    data = ConversationData(StorageRouter(sqlite=sqlite))
    admitted: list[MessageUser] = []

    async def deliver(text: str, **kwargs: object) -> None:
        sent = incoming(str(kwargs["message_id"]), text, str(kwargs["chat_id"] or ""))
        sent.uid = str(kwargs["user_id"])
        assert await data.add_conversation_record_by_everything(sent)
        admitted.append(sent)

    with patch("services.chat.require_runtime", return_value=runtime), patch.object(
        svc, "send_message", side_effect=deliver,
    ):
        await svc.memory_mode(chat_id or "default", "off", user_id)
        await svc.send_web_message("合成消息", chat_id=chat_id, message_id="m", user_id=user_id)
        found = await svc.receipt(chat_id or "default", "m", user_id)
        target, = admitted
        assert target.scope_id == normalize_web_scope_id(user_id, chat_id)
        assert target.scope_id == normalize_web_scope_id(target.scope_id, chat_id)
        assert target.scope_id == normalize_web_scope_id(target.scope_id.removeprefix("webui:"))
        observed = (found["status"], await sqlite.sessions.mode(target.entity_scope))
        assert observed == ("accepted", "off")


async def test_other_session_previews_respect_source_limits(sqlite: SqliteBackend, monkeypatch: pytest.MonkeyPatch) -> None:
    """评估主动查询预览与自动跨会话通知是否使用同一来源规则。"""
    monkeypatch.setattr(sessions_port, "_box", [sqlite.sessions])
    msg = incoming("private", "仅在原会话展示 PINE-032")
    await sqlite.sessions.set_mode(msg.entity_scope, "off")
    pfc = PrefrontalCortex(SimpleNamespace())
    pfc.observe_channel(msg, window_minutes=15)
    with patch.object(session_tools, "_current_scope", return_value=incoming("other", "普通会话", "other").entity_scope), patch.object(
        session_tools.mind_port, "_box", [SimpleNamespace(pfc=pfc)],
    ):
        result = await session_tools.list_sessions()
    assert "PINE-032" not in result


async def test_folded_path_not_reintroduced_as_feedback(sqlite: SqliteBackend) -> None:
    """换向已隐藏的操作路线，不能再作为上一项工作的当前反馈返回。"""
    data = ConversationData(StorageRouter(sqlite=sqlite))
    msg = incoming("plan", "讨论方案")
    row = await _enqueue(data, msg)
    kind, sid = msg.scope_type, msg.scope_id
    scope = msg.entity_scope
    anchor = await sqlite.insert_conversation(scope_type=kind, scope_id=sid, role="system", content="已整理",
                                         work=WorkReceipt(scope, "已整理", input_ids=frozenset({row})))
    assert anchor
    end = await _enqueue(data, incoming("discard", "采用 DISCARD-BASE 路线"))
    await sqlite.create_conversation_fold(scope_type=kind, scope_id=sid, from_msg_id=anchor,
                                      to_msg_id=end, folded_count=1, summary="已弃置旧路线")
    window = await data.get_conversation_record_by_everything(msg)
    assert not any("DISCARD-BASE" in r["content"] for r in window)
    latest, = await sqlite.recent_work(scope)
    assert "DISCARD-BASE" not in latest.follow_up


async def test_fold_failure_does_not_strand_unanswered_input(
    sqlite: SqliteBackend, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """模拟恢复积压，只有第一条是未处理来信。摘要失败后仍须能取到原文。"""
    from unittest.mock import AsyncMock

    from agent.storage import conversation_fold as fold

    data = ConversationData(StorageRouter(sqlite=sqlite), max_size=30)
    msg = incoming("cancel", "先暂停发布，等我确认")
    pending = await _enqueue(data, msg)
    kind, sid = msg.scope_type, msg.scope_id
    for i in range(39):
        await sqlite.insert_conversation(scope_type=kind, scope_id=sid, role="system", content=f"进度 {i}")
    folder = fold.ConversationFolder()
    summarize = AsyncMock(side_effect=TimeoutError("模拟摘要超时"))
    monkeypatch.setattr(folder, "_resolve_summarizer", AsyncMock(return_value=summarize))
    await folder._fold_locked(data, kind, sid, [(kind, sid)], {}, {})
    await folder.aclose()
    assert {r["id"] for r in await sqlite.pending_replies(0)} == {pending}
    with patch.object(fold.conversation_folder, "maybe_schedule_fold"):
        window = await data.get_conversation_record_by_everything(msg)
    meta = await sqlite.get_conversation_summary(scope_type=kind, scope_id=sid)
    assert sum(m["_source"]["id"] == pending for m in window) == 1, (pending, meta, len(window))


async def test_cancel_during_interjection_claim_preserves_other_inputs(sqlite: SqliteBackend) -> None:
    from agent.mind.execution.messages import _fetch_new_messages
    from core.activity import activity_scope

    data = ConversationData(StorageRouter(sqlite=sqlite))
    first, second = incoming("cancel", "不应出现"), incoming("stay", "保留补充")
    scope = first.entity_scope
    cancelled = await _enqueue(data, first)
    active = await _enqueue(data, second)
    assert (await sqlite.sessions.cancel_queued(scope, ""))["status"] == "ambiguous"
    # 将停止固定在读完窗口、向本轮认领之前。
    claim = sqlite.sessions.claim

    async def stop_then_claim(scope: str, ids: frozenset[int], turn_id: str) -> frozenset[int]:
        assert ids == {cancelled, active}
        await sqlite.sessions.cancel_queued(scope, "cancel")
        return await claim(scope, ids, turn_id)

    with patch.object(sqlite.sessions, "claim", side_effect=stop_then_claim):
        async with activity_scope("turn", scope, kind="conversation"):
            rows = await _fetch_new_messages(SimpleNamespace(conversation_data=data), first, 0)
    assert [r["id"] for r in rows] == [active]
    assert first._reply_input_ids == {active}
    assert (await sqlite.sessions.receipt(scope, "stay"))["turn_id"] == "turn"
    assert (await sqlite.sessions.receipt(scope, "cancel"))["status"] == "cancelled"


async def test_oversize_input_stays_unsettled(sqlite: SqliteBackend) -> None:
    from agent.storage.sqlite_backend import _LIVE_CHARS

    data = ConversationData(StorageRouter(sqlite=sqlite))
    msg = incoming("oversize", "内容" * (_LIVE_CHARS // 2))
    rid = await _enqueue(data, msg)
    with pytest.raises(ValueError, match="待回复原文超出会话容量"):
        await data.get_conversation_record_by_everything(msg)
    assert {r["id"] for r in await sqlite.pending_replies(0)} == {rid}


async def test_stop_between_history_and_pending_snapshot(sqlite: SqliteBackend) -> None:
    data = ConversationData(StorageRouter(sqlite=sqlite))
    msg = incoming("withdrawn", "旧请求")
    await _enqueue(data, msg)
    snapshot = sqlite.pending_window
    stop = True

    async def cancel_before_pending(kind: str, sid: str) -> list[dict]:
        nonlocal stop
        if stop:
            stop = False
            await sqlite.sessions.cancel_queued(msg.entity_scope, "withdrawn")
        return await snapshot(kind, sid)

    with patch.object(sqlite, "pending_window", side_effect=cancel_before_pending):
        assert not await data.get_conversation_record_by_everything(msg)
