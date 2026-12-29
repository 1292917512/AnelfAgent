"""用合成数据验证离线评测、在线备份及失败/取消后的资源回收。"""

import asyncio
import json
import sqlite3
from functools import partial
from tempfile import TemporaryDirectory

import pytest

from agent.memory.memory_store import MemoryStore
from agent.memory.memory_types import MemoryEntry, MemoryType
from scripts import eval_memory_recall as evaluation


@pytest.fixture
def snapshots(tmp_path, monkeypatch):
    directory = tmp_path / "snapshots"
    directory.mkdir()
    monkeypatch.setattr(evaluation, "TemporaryDirectory", partial(TemporaryDirectory, dir=directory))
    return directory


async def test_bundled_corpus_and_metrics(snapshots, capsys):
    assert await evaluation.run(evaluation.DEFAULT_CASES, None, 5) == 0
    output = capsys.readouterr().out
    assert "Hit@5: 5/5" in output and "Empty queries: 2/2" in output
    assert "Candidate coverage: 5/5" in output and "Hit@3: 5/5" in output
    assert "P95 ms:" in output and "Off-topic excerpts: 0" in output
    assert "Recall@5 (macro, labeled targets): 100.0%" in output
    assert await evaluation.run(evaluation.DEFAULT_CASES, None, 1) == 1
    output = capsys.readouterr().out
    assert "Hit@1: 5/5" in output and "Recall@1 (macro, labeled targets): 80.0%" in output
    assert list(snapshots.iterdir()) == []


async def test_visible_lines_require_the_displayed_evidence(tmp_path, capsys):
    source = tmp_path / "index.db"
    path = "uploads/docs/guide.md"
    store = MemoryStore(str(source))
    try:
        await store.upsert_chunks([{
            "id": "article", "hash": "sample", "path": path, "start_line": 12, "end_line": 14,
            "text": "birchledger\n" + "甲" * 360 + "\n凭证寄存处", "updated_ns": 1,
        }])
    finally:
        await store.close()
    cases = tmp_path / "lines.json"
    case = {"query": "birchledger", "expect": ["凭证寄存处"], "path": path, "line": 14}
    cases.write_text(json.dumps([case]), encoding="utf-8")
    assert await evaluation.run(cases, source, 5) == 1
    assert "candidate=1 rank=0" in capsys.readouterr().out
    assert await evaluation.run(cases, source, 5, auto=True) == 0
    output = capsys.readouterr().out
    assert "L12-14" in output and "凭证寄存处" not in output and "birchledger" not in output
    cases.write_text(json.dumps([{**case, "line": 13}]), encoding="utf-8")
    assert await evaluation.run(cases, source, 5, auto=True) == 1


async def test_vector_conflicts_fail_even_when_the_target_is_first(tmp_path, capsys):
    cases = tmp_path / "competition.json"
    cases.write_text(json.dumps({
        "memories": [{"key": "a", "content": "北岸场馆在河东", "embedding": [1., 0.]},
                     {"key": "b", "content": "南岸场馆在河西", "embedding": [.9, .1]}],
        "cases": [{"query": "场馆", "vector": [1., 0.], "relevant": ["a"], "forbid": ["河西"], "group": "近名"}],
    }), encoding="utf-8")
    assert await evaluation.run(cases, None, 5) == 1
    output = capsys.readouterr().out
    assert "rank=1 conflict=1" in output and "[近名]" in output
    assert "Vector queries: 1/1" in output and "'matched': 2" in output


async def test_live_wal_snapshot_reads_commits_and_legacy_alternatives(tmp_path, snapshots):
    source = tmp_path / "source.db"
    db = MemoryStore(str(source))
    cases = tmp_path / "cases.json"
    cases.write_text(json.dumps([{"query": "birchfolio", "expect": ["absent", "birchfolio"]},
                                 {"query": "uncommitted", "empty": True}]), encoding="utf-8")
    try:
        await db.add(MemoryEntry(memory_type=MemoryType.SEMANTIC, content="birchfolio"))
        writer = sqlite3.connect(source)
        try:
            assert writer.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
            writer.execute("UPDATE memories SET content='uncommitted'")
            assert await evaluation.run(cases, source, 3) == 0
            assert writer.in_transaction
            writer.rollback()
            assert writer.execute("SELECT content FROM memories").fetchall() == [("birchfolio",)]
        finally:
            writer.close()
    finally:
        await db.close()
    assert list(snapshots.iterdir()) == []


@pytest.mark.parametrize("fault", [RuntimeError, asyncio.CancelledError])
async def test_failure_and_cancellation_remove_open_snapshot(snapshots, monkeypatch, fault):
    async def fail(*args, **kwargs):
        raise fault()
    monkeypatch.setattr(MemoryStore, "search_unified", fail)
    with pytest.raises(fault):
        await evaluation.run(evaluation.DEFAULT_CASES, None, 5)
    assert list(snapshots.iterdir()) == []
