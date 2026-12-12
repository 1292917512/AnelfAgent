"""用指定的上一版源码写入原生卷，再让当前版本开库、续跑并重启。

ANELF_MEMORY_PREVIOUS_PROJECT 指向相邻版本的源码目录。两个进程共用当前锁定的 Python 环境。
所有配置、数据库和便签均在 pytest 临时目录中，不读取上一版工程自己的运行数据。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest


def _fingerprints(path: Path, tables: dict[str, str]) -> dict[str, str]:
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        result: dict[str, str] = {}
        for table, columns in tables.items():
            digest = hashlib.sha256()
            for row in db.execute(f"SELECT {columns} FROM {table} ORDER BY rowid"):
                digest.update(repr(row).encode("utf-8"))
            result[table] = digest.hexdigest()
        return result


def _message_columns(path: Path) -> list[str]:
    with sqlite3.connect(path) as db:
        return [row[1] for row in db.execute("PRAGMA table_info(conversation_messages)")]


async def _exercise(root: Path, mode: str) -> None:
    from agent.memory import notes, rules_doc
    from agent.memory.auto_capture import AutoCapturePipeline, CaptureOutcome
    from agent.memory.capture_state import CaptureBatch, CaptureItem, CaptureJournal, CaptureState
    from agent.memory.embedding import Embedder
    from agent.memory.memory_store import MemoryStore
    from agent.memory.memory_sync import sync_files
    from agent.memory.memory_types import MemoryEntry, MemoryType
    from agent.memory.memory_utils import hash_text
    from agent.memory.provenance import capture_origin
    from agent.storage.sqlite_backend import SqliteBackend
    from core.storage_volume import get_volume_registry

    if root.name == "volumes" and mode == "seed":
        for volume in ("agent", "memory"):
            get_volume_registry().write_location(volume, str(root / volume / f"{volume}.sqlite3"))
    main, store = SqliteBackend(), MemoryStore()
    journal = CaptureJournal(store)
    path = "memory/owner.md"
    topic_key = "memory/projects/alpha/guide.md"
    topic = notes.resolve_memory_file(topic_key)
    checkpoint = root / "proof.json"
    scope = "group:qq:42"
    custom_rules = {"customdb": b"# Local rules\r\n", "volumes": b""}
    rule_file = rules_doc.rules_path()
    if mode == "seed":
        rules_doc.save_rules(rules_doc.DEFAULT_RULES)
        if root.name in custom_rules:
            rule_file.write_bytes(custom_rules[root.name])
    else:
        rules_doc.upgrade_stock_rules()
        if root.name in custom_rules:
            assert rule_file.read_bytes() == custom_rules[root.name]
        else:
            assert rules_doc.load_rules() == rules_doc.DEFAULT_RULES

    def entry(content: str) -> MemoryEntry:
        return MemoryEntry(content=content, memory_type=MemoryType.SEMANTIC)

    try:
        await main._get_db()
        await store._get_db()
        volumes = [Path(main.db_path).resolve(), Path(store._db_path).resolve(), notes.get_memory_dir().resolve()]
        assert all(p.is_relative_to(root) for p in volumes)
        if mode == "seed":
            store.set_cognee_projection_enabled(True)
            row = entry("sunflower original")
            row.embedding = [0.1, 0.9]
            row.metadata = {"sensitivity": "secret"}
            mid = await store.add(row)
            for i in range(3):
                await main.append_conversation(scope_type="group", scope_id="qq:42", role="user",
                                               ts_ns=i + 10, content=f"[uid:7] synthetic message {i}")
            messages = await main.fetch_conversation_with_id(scope_type="group", scope_id="qq:42", after_id=0)
            batch = CaptureBatch(rows=messages[1:], background=messages[:1], next_item=1, failures=1,
                                 items=[CaptureItem(content="captured first"), CaptureItem(content="captured second")])
            saved = entry("captured first")
            saved.metadata = capture_origin("group_qq:42", messages, capture_key=batch.item_key(scope, 0))
            reference = await store.add(saved)
            await journal.save(scope, CaptureState(last_msg_id=1, counted_msg_id=3, batch=batch))
            notes.write_memory_file(path, "owner's note\n")
            topic.parent.mkdir(parents=True)
            topic_text = f"# Release\nprojectalias links to mem:{reference}\n"
            topic.write_bytes(topic_text.replace("\n", "\r\n").encode())
            await store.put_cached_embedding(hash_text(topic_text), [0.1, 0.9])
            await sync_files(store, Embedder(), volumes[2], uploads_dir=root / "uploads")
            assert (await store.get_index_status())["chunks_with_embedding"] >= 1
            assert (await store.get_cognee_sync_status())["pending"] > 0
            from services.volume_ops import _archive_tree
            await _archive_tree(get_volume_registry().get("notes"), volumes[2], root / "previous-notes.tar.gz", {})
            await main.append_conversation(scope_type="user", scope_id="webui:upgrade", role="system",
                                           content="[已执行操作摘要] 上一版留下的简要工作记录")
            proof = {"id": mid, "paths": [str(v) for v in volumes],
                     "reference": reference, "topic_revision": notes.read_note_snapshot(topic_key)[1],
                     "topic_sha": hashlib.sha256(topic.read_bytes()).hexdigest(),
                     "index": _fingerprints(volumes[1], {"files": "*", "chunks": "*", "embedding_cache": "*"}),
                     "message_columns": _message_columns(volumes[0]),
                     "messages": _fingerprints(volumes[0], {"conversation_messages": "*"}),
                     "memory": _fingerprints(volumes[1], {"memories": "*", "capture_cursors": "*", "memory_audit": "*"})}
            checkpoint.write_text(json.dumps(proof), encoding="utf-8")
            return

        proof = json.loads(checkpoint.read_text(encoding="utf-8"))
        assert proof["paths"] == [str(v) for v in volumes]
        restored = root / "restored-notes"
        if not restored.exists():
            from agent.storage.volume_restore import _swap_tree
            sibling = restored / "projects" / "alpha" / "added-after-backup.md"
            sibling.parent.mkdir(parents=True)
            sibling.write_bytes(b"post-backup note")
            _swap_tree(root / "previous-notes.tar.gz", restored, whole_replace=False)
            assert (restored / "owner.md").read_bytes() == b"owner's note\n"
            assert sibling.read_bytes() == b"post-backup note"
        original = proof["message_columns"]
        assert set(_message_columns(volumes[0])) == set(original) | {"reply_pending"}
        assert proof["messages"] == _fingerprints(volumes[0], {"conversation_messages": ",".join(original)})
        expected = [1, 2, 3] if "reply_pending" in original else [3]
        assert [row["id"] for row in await main.pending_replies(0)] == expected
        from agent.storage.work_history import WorkCoverage
        legacy = await main.recent_work("user_webui:upgrade")
        assert len(legacy) == 1 and legacy[0].coverage == WorkCoverage.SUMMARY
        assert "上一版留下的简要工作记录" in legacy[0].summary
        assert notes.read_note_snapshot(path)[0] == "owner's note\n"
        assert hashlib.sha256(topic.read_bytes()).hexdigest() == proof["topic_sha"]
        assert notes.read_note_snapshot(topic_key)[1] == proof["topic_revision"]
        queue = await store.get_cognee_sync_status()
        stats = await sync_files(store, Embedder(), volumes[2], uploads_dir=root / "uploads")
        assert stats == {"synced": 0, "unchanged": 2, "failed": 0, "removed": 0, "chunks": 0}
        assert proof["index"] == _fingerprints(volumes[1], {key: "*" for key in proof["index"]})
        citations = await store.references.citations([f"mem:{proof['reference']}"])
        assert [row["path"] for row in citations] == [topic_key]
        from agent.memory.note_navigation import resolve_note_links
        hits = await store.search_unified("projectalias")
        assert hits and hits[0].path == topic_key
        scoped_hits = await store.search_unified("projectalias", [0.1, 0.9], exclude_note_dirs=("memory/projects/alpha",))
        assert all(hit.path != topic_key for hit in scoped_hits)
        assert await store.search_unified("projectalias") == hits
        linked = await resolve_note_links(store, hits, "group_qq:42")
        assert [item.id for item in linked] == [f"mem:{proof['reference']}"]
        assert await store.get_cognee_sync_status() == queue
        assert (await store.search_fts("sunflower"))[0][0].id == proof["id"]
        assert (await store.get(proof["id"])).metadata["sensitivity"] == "secret"
        state = await journal.load(scope)
        if mode == "reopen":
            assert state.last_msg_id == 3 and state.batch is None
            contents = [item.content for item in await store.list_recent()]
            assert contents.count("captured first") == contents.count("captured second") == 1
            return
        assert proof["memory"] == _fingerprints(volumes[1], {key: "*" for key in proof["memory"]})
        assert state.batch and state.batch.next_item == 1 and state.batch.failures == 1
        if mode == "resume":
            pipeline = AutoCapturePipeline(SimpleNamespace(memory_store=store, embedder=None), main)
            with (patch("agent.memory.auto_capture.get_config_bool", return_value=False),
                  patch("agent.memory.auto_capture.gather_dedup_candidates", return_value=[]),
                  patch("agent.memory.auto_capture.judge_write", return_value={"action": "store"})):
                result = await pipeline._process_scope(main, "group", "qq:42", every_n=4, idle_seconds=0, now=1)
            assert result is CaptureOutcome.COMPLETED
    finally:
        await main.close()
        await store.close()


@pytest.mark.integration
@pytest.mark.skipif(not os.getenv("ANELF_MEMORY_PREVIOUS_PROJECT"), reason="需要相邻版本的源码目录")
@pytest.mark.parametrize("layout", ["default", "moved data", "customdb", "volumes"])
def test_previous_native_memory_volumes(tmp_path: Path, layout: str) -> None:
    previous = Path(os.environ["ANELF_MEMORY_PREVIOUS_PROJECT"]).resolve(strict=True)
    assert (previous / "agent/memory/memory_store.py").is_file()
    current = Path(__file__).resolve().parents[2]
    root = (tmp_path / layout).resolve()
    root.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("ANELF_")}
    env.update(PYTHONUTF8="1", ANELF_CONFIG_DIR=str(root / "config"))
    if layout != "default":
        env["ANELF_DATA_DIR"] = str(root / "data")
    if layout == "customdb":
        env["ANELF_BOT_SQLITE_PATH"] = str(root / "custom" / "main.db")
    for mode in ("seed", "open", "open", "resume", "reopen"):
        source = previous if mode == "seed" else current
        subprocess.run([sys.executable, "-I", str(Path(__file__).resolve()), str(source), str(root), mode],
                       cwd=root, env=env, check=True, timeout=60)


if __name__ == "__main__":
    sys.path.insert(0, sys.argv[1])
    asyncio.run(_exercise(Path(sys.argv[2]), sys.argv[3]))
