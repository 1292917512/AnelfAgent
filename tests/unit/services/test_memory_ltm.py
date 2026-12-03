"""记忆详情 HTTP 契约：完整原文可读，读取不改写权威记忆或访问计数。"""

import time
from types import SimpleNamespace

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from agent.memory.memory_store import MemoryStore
from agent.memory.memory_types import MemoryEntry, MemoryType
from web.routers.memory import router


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
