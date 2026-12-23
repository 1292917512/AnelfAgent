"""SQLite 投影异常的单条处置，覆盖旧队列、并发领取与 AI/Web 回执。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing
from unittest.mock import Mock

import httpx
import pytest
from fastapi import FastAPI
from helpers.graph import add_verified_relation

from agent.memory import cognee_tools
from agent.memory.cognee import runtime
from agent.memory.cognee.config import CogneeConfig
from agent.memory.cognee.coordinator import CogneeCoordinator
from agent.memory.memory_store import MemoryStore
from agent.memory.memory_types import MemoryEntry, MemoryType
from agent.memory.note_references import Reference
from web.routers.memory import router

_LEGACY = 'CogneePipelineError: Cognee worker 失败: ContentPolicyViolationError: {"code":"cyber_policy","message":"secret"}'


@pytest.fixture
def coordinator(store: MemoryStore, monkeypatch: pytest.MonkeyPatch) -> CogneeCoordinator:
    client = Mock(publication_status={})
    instance = CogneeCoordinator(store, client, CogneeConfig(enabled=True, sync_enabled=False))
    store.set_cognee_projection_enabled(True)
    monkeypatch.setattr(runtime, "get_cognee_coordinator", lambda: instance)
    monkeypatch.setattr(runtime, "get_cognee_client", lambda: None)
    return instance


async def _add(store: MemoryStore, text: str = "private source") -> int:
    return await store.add(MemoryEntry(content=text, memory_type=MemoryType.SEMANTIC))


async def _reject(store: MemoryStore, *, retries: int = 1) -> int:
    [row] = await store.claim_cognee_sync_batch(1)
    await store.fail_cognee_sync(row["queue_id"], _LEGACY, max_retries=retries, retry_delay_seconds=60)
    return row["queue_id"]


async def test_web_skip_preserves_source_and_previous_mapping(store: MemoryStore, coordinator: CogneeCoordinator):
    entry_id = await _add(store)
    [initial] = await store.claim_cognee_sync_batch(1)
    await store.complete_cognee_sync(initial["queue_id"], entry_id, dataset_name="global", data_id="previous")
    entry = await store.get(entry_id)
    entry.content = "revised text"
    assert await store.update(entry)
    await store.projection_state.stage([("memory", entry_id, "global", "unconfirmed")])
    queue_id = await _reject(store)
    await _add(store, "other")
    other = await _reject(store)

    app = FastAPI()
    app.include_router(router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        page = await client.get("/memory/cognee/issues")
        [item, _] = page.json()["items"]
        assert item["queue_id"] == queue_id and item["reason"] == "policy"
        assert item["reference"] == f"mem:{entry_id}"
        assert "secret" not in page.text and "revised text" not in page.text
        endpoint = f"/memory/cognee/issues/{queue_id}"
        req = {"revision": item["revision"], "action": "skip"}
        assert (await client.post(endpoint, json={**req, "action": "delete"})).status_code == 422
        assert (await client.post(endpoint, json=req)).json()["status"] == "skipped"
        assert (await client.post(endpoint, json=req)).status_code == 409

    assert (await store.get(entry_id)).content == entry.content
    assert (await store.get_cognee_mapping(entry_id))["data_id"] == "previous"
    assert (await store.projection_state.staged("memory", entry_id))[0]["data_id"] == "unconfirmed"
    assert [x["queue_id"] for x in (await coordinator.sync_issues())["items"]] == [other]
    assert await store.retry_failed_cognee_sync() == 1
    assert [x["queue_id"] for x in await store.claim_cognee_sync_batch(10)] == [other]
    entry.content = "future change"
    assert await store.update(entry)
    [new] = await store.claim_cognee_sync_batch(10)
    assert new["queue_id"] > other and new["entry_id"] == entry_id


async def test_ai_retry_paginates_and_never_resumes_paused_sync(store: MemoryStore, coordinator: CogneeCoordinator):
    for i in range(11):
        await _add(store, f"private source {i}")
        await _reject(store)
    summary = await cognee_tools.cognee_status()
    assert "private source" not in summary and "secret" not in summary and "cyber_policy" not in summary
    issues = json.loads(summary)["issues"]
    assert len(issues["items"]) == 10
    last = json.loads(await cognee_tools.cognee_status(after=issues["next_after"]))["issues"]
    [item] = last["items"]
    assert not last["next_after"] and item["queue_id"] > issues["next_after"]
    args = item["queue_id"], item["revision"]
    result = json.loads(await cognee_tools.resolve_cognee_sync(*args, action="retry"))
    assert result["status"] == "queued" and not coordinator.is_running
    assert "error" in json.loads(await cognee_tools.resolve_cognee_sync(*args, action="skip"))
    assert (await coordinator.status()).failed == 10
    [queued] = await store.claim_cognee_sync_batch(10)
    assert queued["queue_id"] == args[0] and queued["attempts"] == 0


async def test_graph_issue_points_to_the_source_without_reading_or_retrying_it(
    store: MemoryStore, coordinator: CogneeCoordinator,
):
    await add_verified_relation(store.graph, "topic:蓝鸢", "部署在", "topic:南京", evidence="internal evidence")
    batch = await store.claim_cognee_sync_batch(10)
    for item in batch:
        await store.fail_cognee_sync(item["queue_id"], _LEGACY, max_retries=1, retry_delay_seconds=0)
    result = await cognee_tools.cognee_status()
    issues = json.loads(result)["issues"]["items"]
    assert len(issues) == 2
    assert "internal evidence" not in result and "node_key" not in result
    for issue in issues:
        ref = Reference.from_input(issue["reference"])
        assert ref and ref.kind == "entity"
        node = await store.graph.get_node(ref.parts[0])
        assert node and node["id"] == issue["entry_id"]
    assert (await coordinator.status()).failed == 2


async def test_retry_and_skip_compete_for_same_backoff(store: MemoryStore, coordinator: CogneeCoordinator):
    await _add(store)
    queue_id = await _reject(store, retries=5)
    [item] = (await coordinator.sync_issues())["items"]
    assert item["status"] == "pending"
    outcomes = await asyncio.gather(*(
        coordinator.resolve_issue(queue_id, item["revision"], action) for action in ("skip", "retry")
    ), return_exceptions=True)
    assert sum(isinstance(value, ValueError) for value in outcomes) == 1
    assert sum(isinstance(value, dict) for value in outcomes) == 1
    assert not (await coordinator.status()).last_error


async def test_cannot_skip_withdrawal_or_inflight_retry(store: MemoryStore, coordinator: CogneeCoordinator):
    entry_id = await _add(store)
    [initial] = await store.claim_cognee_sync_batch(1)
    await store.complete_cognee_sync(initial["queue_id"], entry_id, dataset_name="global", data_id="previous")
    assert await store.delete(entry_id)
    queue_id = await _reject(store)
    [item] = (await coordinator.sync_issues())["items"]
    assert item["operation"] == "delete" and item["actions"] == ["retry"]
    assert item["reference"] is None
    with pytest.raises(ValueError):
        await coordinator.resolve_issue(queue_id, item["revision"], "skip")
    await coordinator.resolve_issue(queue_id, item["revision"], "retry")
    await store.claim_cognee_sync_batch(1)
    with pytest.raises(ValueError):
        await coordinator.resolve_issue(queue_id, item["revision"], "retry")
    assert (await coordinator.status()).processing == 1


@pytest.mark.parametrize("recovery", ["failure", "stale", "restart"])
async def test_new_update_supersedes_interrupted_or_failed_sync(
    store: MemoryStore, coordinator: CogneeCoordinator, recovery: str,
):
    entry_id = await _add(store)
    [old] = await store.claim_cognee_sync_batch(1)
    await store.projection_state.stage([("memory", entry_id, "global", "unconfirmed")])
    entry = await store.get(entry_id)
    assert entry is not None
    entry.content = "latest"
    assert await store.update(entry)
    if recovery == "restart":
        await store.close()
        fresh = MemoryStore(store._db_path)
        try:
            assert (await fresh.get_cognee_sync_status())["pending"] == 1
        finally:
            await fresh.close()
    elif recovery == "stale":
        await store.requeue_stale_cognee_sync(0)
    else:
        await store.fail_cognee_sync(old["queue_id"], _LEGACY, max_retries=1, retry_delay_seconds=0)
    assert not (await coordinator.sync_issues())["items"]
    [latest] = await store.claim_cognee_sync_batch(2)
    assert latest["queue_id"] > old["queue_id"] and latest["payload"]["content"] == "latest"
    assert (await store.projection_state.staged("memory", entry_id))[0]["data_id"] == "unconfirmed"


async def test_memory_only_queue_upgrades_once_and_preserves_pending_withdrawal(store: MemoryStore):
    with closing(sqlite3.connect(store._db_path)) as db, db:
        db.executescript("""
            CREATE TABLE cognee_sync_queue (
                id INTEGER PRIMARY KEY AUTOINCREMENT, memory_id INTEGER NOT NULL, operation TEXT NOT NULL,
                payload_json TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL,
                next_retry_ns INTEGER NOT NULL, last_error TEXT NOT NULL, created_ns INTEGER NOT NULL, updated_ns INTEGER NOT NULL
            );
            CREATE TABLE cognee_memory_map (
                memory_id INTEGER PRIMARY KEY, dataset_name TEXT NOT NULL, dataset_id TEXT NOT NULL,
                data_id TEXT NOT NULL, synced_ns INTEGER NOT NULL
            );
            INSERT INTO cognee_memory_map VALUES(7,'global','original','published',3);
            INSERT INTO cognee_sync_queue VALUES(40,7,'upsert','{}','pending',0,0,'',1,2);
            INSERT INTO cognee_sync_queue VALUES(41,7,'delete','{}','processing',1,0,'TimeoutError',4,5);
        """)
    [item] = await store.claim_cognee_sync_batch(10)
    assert (item["queue_id"], item["entry_kind"], item["entry_id"], item["attempts"]) == (41, "memory", 7, 1)
    assert item["operation"] == "delete" and item["last_error"] == "TimeoutError"
    assert (await store.get_cognee_mapping(7))["data_id"] == "published"
    await store.complete_cognee_sync(41, 7, delete_mapping=True)
    await store.close()
    fresh = MemoryStore(store._db_path)
    try:
        assert not await fresh.get_cognee_mapping(7)
        assert not await fresh.claim_cognee_sync_batch(10)
    finally:
        await fresh.close()


async def test_importance_changes_preserve_skips_and_do_not_reset_retries(store: MemoryStore, coordinator: CogneeCoordinator):
    skipped = await _add(store, "skipped")
    queue_id = await _reject(store)
    [issue] = (await coordinator.sync_issues())["items"]
    await coordinator.resolve_issue(queue_id, issue["revision"], "skip")
    failed = await _add(store, "failed")
    await _reject(store)
    snapshot = await coordinator.sync_issues()

    await store.update_importance(skipped, 0.9)
    await store.update_importance(failed, 0.8)
    changed = await store.get(skipped)
    changed.importance = 0.85
    assert await store.update(changed)
    assert await store.relax_importance(stale_days=0) == 2
    assert await coordinator.sync_issues() == snapshot
    assert (await coordinator.status()).pending == 0
    assert (await store.get(skipped)).importance < 0.9
    await store.update_importance(skipped, 0)
    await store.update_importance(skipped, 0.4)
    [activated] = await store.claim_cognee_sync_batch(5)
    assert activated["entry_id"] == skipped and activated["operation"] == "upsert"
    await store.complete_cognee_sync(activated["queue_id"], skipped, dataset_name="global", data_id="current")
    await store.update_importance(skipped, 0)
    [withdrawal] = await store.claim_cognee_sync_batch(5)
    assert withdrawal["entry_id"] == skipped and withdrawal["operation"] == "delete"
