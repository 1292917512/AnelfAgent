"""全局搜索保留独立来源和可回读的原文位置。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent.memory.memory_store import MemoryStore
from agent.memory.memory_types import MemoryEntry, MemorySearchResult, MemoryType
from services.memory import _diagnostic_hit, _search_hit
from services.search import SearchService
from services.workspace import WorkspaceService


async def test_file_search_failure_preserves_conversation_evidence_and_reports_partial_results(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = {"id": 5, "scope_type": "user", "scope_id": "webui:42#beta", "role": "user",
           "content": "旧消息" * 200 + "build_25% 进度"}
    db = SimpleNamespace(search_conversation_global=AsyncMock(return_value=[row]))
    monkeypatch.setattr("services.search.get_runtime", lambda: SimpleNamespace(data_center=SimpleNamespace(sqlite=db)))
    monkeypatch.setattr(SearchService, "_search_memory", AsyncMock(return_value=[]))

    def unavailable(*args: object) -> None:
        raise OSError("workspace offline")

    monkeypatch.setattr(WorkspaceService, "search_files", unavailable)
    result = await SearchService().global_search("build_25%", 10)
    assert result["unavailable"] == ["files"]
    assert result["files"] == []
    hit, = result["conversations"]
    assert hit["scope"] == "user_webui:42#beta"
    assert "build_25%" in hit["snippet"] and len(hit["snippet"]) <= 200


async def test_memory_hits_keep_their_original_reference_and_line(
    store: MemoryStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("services.memory.require_runtime", lambda: SimpleNamespace(memory_store=store, embedder=None))
    monkeypatch.setattr("agent.memory.cognee.runtime.get_cognee_client", lambda: None)
    mid = await store.add(MemoryEntry(content="背景" * 503 + " Project amberledger milestone", memory_type=MemoryType.SEMANTIC))
    await store.upsert_chunks([{
        "id": "chapter", "path": "guides/events.md", "start_line": 7, "end_line": 8, "hash": "event",
        "text": "A" * 405 + "\nCheck amberledger on Wednesday.", "updated_ns": 17,
    }])
    hits = await SearchService()._search_memory("amberledger", 10)
    by_source = {hit["source"]: hit for hit in hits}
    assert by_source["memory"]["reference"] == f"mem:{mid}"
    assert all("amberledger" in hit["snippet"] and len(hit["snippet"]) <= 300 for hit in hits)
    assert by_source["file"]["path"] == "guides/events.md"
    assert by_source["file"]["start_line"] == 8
    assert not by_source["file"].get("reference")


def test_file_coordinates_follow_the_rendered_passage_and_preserve_unmappable_ranges() -> None:
    text = "A" * 520 + "\n库存盘点"
    result = MemorySearchResult(
        source="file", id="doc", path="guides/warehouse.md", score=.8,
        snippet=text, start_line=10, end_line=11, snippet_span=(521, len(text)),
    )
    for hit in (_search_hit(result, "问题改写"), _diagnostic_hit(result),
                _search_hit(result.model_copy(update={"snippet_span": None}), "库存盘点")):
        assert (hit["start_line"], hit["end_line"]) == (11, 11)
        assert "库存盘点" in hit.get("snippet", hit.get("content", ""))

    rewritten = result.model_copy(update={"end_line": 15})
    for hit in (_search_hit(rewritten, "库存盘点"), _diagnostic_hit(rewritten)):
        assert (hit["start_line"], hit["end_line"]) == (10, 15)
    unknown = result.model_copy(update={"start_line": 0, "end_line": 0})
    assert "start_line" not in _search_hit(unknown, "库存盘点")
