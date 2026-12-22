"""记忆详情 HTTP 契约：完整原文可读，读取不改写权威记忆或访问计数。"""

import time
from types import SimpleNamespace

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from agent.memory.memory_store import MemoryStore
from agent.memory.memory_types import MemoryEntry, MemoryType
from web.routers.memory import router


async def test_edit_receipt_uses_committed_version_and_skips_vector_reads(store: MemoryStore, monkeypatch) -> None:
    from agent.memory.store import _shared

    monkeypatch.setattr("services.memory.require_runtime", lambda: SimpleNamespace(memory_store=store))
    mid = await store.add(MemoryEntry(
        content="完整条件" * 500, memory_type=MemoryType.SEMANTIC, importance=0.7,
        metadata={"origins": [{"kind": "note"}]}, tags=["topic:a"], embedding=[0.5, 0.25],
    ))
    endpoint = f"/memory/ltm/{mid}"
    app = FastAPI()
    app.include_router(router)
    before = await store.get(mid)
    async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as http:
        with monkeypatch.context() as patch:
            def unexpected(_: bytes) -> None:
                raise AssertionError("编辑不需要解码向量")

            patch.setattr(_shared, "unpack_embedding", unexpected)
            edit = (await http.get(endpoint, params={"view": "edit"})).json()
            assert edit == before.model_dump(mode="json", include={"id", "content", "memory_type", "importance", "version", "tags"})
            body = {"content": edit["content"], "importance": 0.7, "expected_version": edit["version"]}
            same = await http.put(endpoint, json=body)
            assert same.json() == {"ok": True, "version": before.version}
            body["importance"] = 0.8
            changed = await http.put(endpoint, json=body)
            assert changed.json() == {"ok": True, "version": before.version + 1}
            assert (await http.put(endpoint, json=body)).status_code == 409
        record = await store.get(mid)
        assert record.embedding == before.embedding and record.metadata == before.metadata
        assert record.importance == 0.8 and record.tags == before.tags


async def test_create_requires_available_memory_store(monkeypatch) -> None:
    monkeypatch.setattr("services.memory.require_runtime", lambda: SimpleNamespace(memory_store=None))
    app = FastAPI()
    app.include_router(router)
    async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as http:
        assert (await http.post("/memory/ltm", json={"content": "待保存的事实"})).status_code == 503


async def test_merge_commits_exact_selection_or_preserves_every_source(store: MemoryStore, monkeypatch) -> None:
    runtime = SimpleNamespace(memory_store=store, embedder=None)
    monkeypatch.setattr("services.memory.require_runtime", lambda: runtime)
    first = await store.add(MemoryEntry(content="项目周五交付", memory_type=MemoryType.SEMANTIC, importance=0.9))
    other = await store.add(MemoryEntry(content="项目采用蓝色封面", memory_type=MemoryType.SEMANTIC, importance=0.3))
    fixed = await store.add(MemoryEntry(content="不可覆盖", memory_type=MemoryType.PERMANENT))
    protected = await store.add(MemoryEntry(content="保留原文", memory_type=MemoryType.SEMANTIC,
                                            metadata={"protected": True}))
    app = FastAPI()
    app.include_router(router)
    async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as http:
        endpoint = "/memory/ltm/merge"
        messages = (await http.get("/memory/ltm/paginated")).json()["items"]
        versions = {m["id"]: m["version"] for m in messages}
        assert {m["id"] for m in messages if m.get("merge_blocked")} == {protected, fixed}
        selection = [first, other]
        body = {"ids": selection, "content": "周五交付蓝色封面"}
        assert (await http.post(endpoint, json=body)).status_code == 428
        body["expected_versions"] = {i: versions[i] for i in selection}
        for invalid in ({"content": "  "}, {"ids": [first, first]}, {"expected_versions": {first: versions[first]}},
                        {"ids": [*selection, fixed, protected], "expected_versions": versions}):
            assert (await http.post(endpoint, json={**body, **invalid})).status_code == 422
        edited = await store.get(first)
        edited.content = "项目改为下周一交付"
        assert await store.update(edited, expected_version=versions[first])
        before = {i: await store.get(i) for i in versions}
        conflict = await http.post(endpoint, json=body)
        assert conflict.status_code == 409 and conflict.json()["detail"]["changed_ids"] == [first]
        assert {i: await store.get(i) for i in versions} == before
        body["expected_versions"][first] = before[first].version
        body["content"] = "下周一交付蓝色封面"
        merged = await http.post(endpoint, json=body)
        assert merged.json() == {"ok": True, "keep_id": first, "merged_from": [other]}
        assert (await store.get(first)).content == body["content"]
        retired = await store.get(other)
        assert retired.metadata["merged_into"] == first
        detail = f"/memory/ltm/{other}"
        assert (await http.get(detail, params={"view": "edit"})).status_code == 404
        assert (await http.put(detail, json={"content": "过期草稿", "expected_version": retired.version})).status_code == 404
        assert await store.get(other) == retired
        assert (await http.post(endpoint, json=body)).status_code == 409
        runtime.memory_store = None
        assert (await http.post(endpoint, json=body)).status_code == 503


async def test_ltm_detail_serializes_entry_and_preserves_read_only_contract(store: MemoryStore, monkeypatch) -> None:
    monkeypatch.setattr("services.memory.require_runtime", lambda: SimpleNamespace(memory_store=store))
    mid = await store.add(MemoryEntry(
        content="已经更新的完整事实，保留限定条件。" * 100,
        memory_type=MemoryType.SEMANTIC, tags=["person:甲", "state:current"],
        metadata={"origins": [{"kind": "note", "scope": "project:验收"}]}, embedding=[0.1, 0.2],
    ))
    before = await store.get(mid)
    app = FastAPI()
    app.include_router(router)
    async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as http:
        result = await http.get(f"/memory/ltm/{mid}")
        assert result.status_code == 200
        assert result.json() == before.model_dump(mode="json")
        original = (await http.get(f"/memory/ltm/{mid}/source")).json()
        assert original["reference"] == f"mem:{mid}" and original["content"] == before.content
        assert "embedding" not in original and original["provenance"]["attribution"] == "unrecorded"
        assert await store.get(mid) == before
        assert await store.archive_memory(mid)
        missing = await http.get(f"/memory/ltm/{mid}")
        assert missing.status_code == 404
        archive = (await http.get(f"/memory/ltm/{mid}/source")).json()
        assert archive["status"] == "archived" and archive["content"] == before.content
        assert (await http.get("/memory/ltm/9223372036854775807/source")).status_code == 404
        assert (await http.get("/memory/ltm/9223372036854775808/source")).status_code == 422


async def test_source_follows_merge_and_withholds_private_tombstone(store: MemoryStore, monkeypatch) -> None:
    monkeypatch.setattr("services.memory.require_runtime", lambda: SimpleNamespace(memory_store=store))
    current = await store.add(MemoryEntry(content="corrected source", memory_type=MemoryType.SEMANTIC,
                                          metadata={"sensitivity": "secret"}))
    old = await store.add(MemoryEntry(content="outdated source", memory_type=MemoryType.SEMANTIC))
    await store.merge_into_keep(current, [old])
    app = FastAPI()
    app.include_router(router)
    async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as http:
        active = (await http.get(f"/memory/ltm/{old}/source")).json()
        assert (active["reference"], active["content"]) == (f"mem:{current}", "corrected source")
        await store.archive_memory(current)
        future = time.time() + 3 * 86400
        monkeypatch.setattr(time, "time", lambda: future)
        assert await store.purge_archived_memories(1) == 1
        removed = (await http.get(f"/memory/ltm/{old}/source")).json()
        assert removed == {"status": "tombstone", "reference": f"mem:{current}", "gist": None, "gist_withheld": True}
