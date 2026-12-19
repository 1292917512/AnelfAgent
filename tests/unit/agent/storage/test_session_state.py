"""会话记忆边界、Web 请求重放与工作反馈的联合持久化。"""

import asyncio
from types import SimpleNamespace

import pytest

from agent.memory.access import effective_mode, memory_boundary, memory_denial, observe_inputs, sessions_port
from agent.messages import MessageUser
from agent.storage.data_center import ConversationData
from agent.storage.session_state import RequestConflict
from agent.storage.sqlite_backend import SqliteBackend
from agent.storage.storage_router import StorageRouter
from agent.storage.work_history import WorkReceipt
from core.entity import EntityRegistry


def incoming(cid: str, text: str) -> MessageUser:
    return MessageUser(uid="web_user", adapter_key="webui", session_id="check", adapter_message_id=cid,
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
