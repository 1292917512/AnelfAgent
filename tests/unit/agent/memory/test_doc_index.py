"""文档解析与 uploads 索引链路测试。"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import threading
import time
from collections.abc import Awaitable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agent.memory.doc_extract import extract_document_text
from agent.memory.embedding import Embedder
from agent.memory.memory_store import MemoryStore
from agent.memory.memory_sync import index_single_file, sync_files
from agent.memory.memory_utils import file_signature, indexed_signatures, list_indexable_files, pack_embedding


def test_signature_batch_preserves_parent_boundaries_and_rechecks_each_call(tmp_path: Path) -> None:
    root = (tmp_path / "docs").resolve()
    folder = root / "notes"
    folder.mkdir(parents=True)
    outside = tmp_path / "unindexed.md"
    outside.write_text("other", encoding="utf-8")
    paths = [root / "a.md", folder / "b.md", folder / "c.md"]
    for path in paths:
        path.write_text("first", encoding="utf-8")
    indexed = {"uploads/docs/" + path.relative_to(root).as_posix(): path for path in paths}
    keys = [*indexed, *indexed, "uploads/docs/../unindexed.md", "uploads/docs/notes/../../unindexed.md",
            "uploads/docs/" + outside.as_posix(), "uploads/docs/notes/.", "memory/a.md"]
    assert indexed_signatures(keys, docs_root=root) == {k: file_signature(p.stat()) for k, p in indexed.items()}
    paths[-1].write_text("replacement", encoding="utf-8")
    assert indexed_signatures(keys, docs_root=root) == {k: file_signature(p.stat()) for k, p in indexed.items()}


@pytest.fixture
def memory_dir(tmp_path) -> Path:
    ws = tmp_path / "custom-data"
    ws.mkdir(parents=True)
    (ws / "note.md").write_text("# 便签\n这是记忆文件内容", encoding="utf-8")
    return ws


@pytest.fixture
def uploads(tmp_path) -> Path:
    up = tmp_path / "uploads"
    docs = up / "docs"
    docs.mkdir(parents=True)
    (docs / "doc1.txt").write_text("上传文档一的内容，包含若干文字。", encoding="utf-8")
    return up


def _make_docx(path: Path, text: str) -> None:
    import docx
    document = docx.Document()
    document.add_paragraph(text)
    document.save(str(path))


class TestExtractDocumentText:
    def test_txt_and_md(self, tmp_path) -> None:
        p = tmp_path / "a.txt"
        p.write_text("纯文本内容", encoding="utf-8")
        assert extract_document_text(p) == "纯文本内容"

    def test_docx(self, tmp_path) -> None:
        p = tmp_path / "a.docx"
        _make_docx(p, "Word 文档段落内容")
        assert "Word 文档段落内容" in extract_document_text(p)

    def test_xlsx(self, tmp_path) -> None:
        """xlsx 逐表提取：表名标题 + 制表符单元格行，空表跳过。"""
        from openpyxl import Workbook

        wb = Workbook()
        ws1 = wb.active
        ws1.title = "成绩"
        ws1.append(["姓名", "分数"])
        ws1.append(["张三", 95])
        wb.create_sheet("空表")
        wb.save(str(tmp_path / "t.xlsx"))
        text = extract_document_text(tmp_path / "t.xlsx")
        assert "[成绩]" in text
        assert "姓名\t分数" in text
        assert "张三\t95" in text
        assert "空表" not in text  # 空表跳过

    def test_pptx(self, tmp_path) -> None:
        """pptx 逐页提取：文本框 + 备注，空页跳过。"""
        from pptx import Presentation

        prs = Presentation()
        slide = prs.slides.add_slide(prs.slide_layouts[1])
        slide.shapes.title.text = "季度汇报"
        slide.placeholders[1].text = "收入增长 20%"
        prs.save(str(tmp_path / "t.pptx"))
        text = extract_document_text(tmp_path / "t.pptx")
        assert "[幻灯片 1]" in text
        assert "季度汇报" in text
        assert "收入增长 20%" in text

    def test_empty_xlsx_raises(self, tmp_path) -> None:
        """全空工作簿无可用文本，显式报错。"""
        from openpyxl import Workbook

        wb = Workbook()
        wb.save(str(tmp_path / "empty.xlsx"))
        with pytest.raises(ValueError, match="无可用文本"):
            extract_document_text(tmp_path / "empty.xlsx")

    def test_unsupported_ext(self, tmp_path) -> None:
        p = tmp_path / "a.exe"
        p.write_bytes(b"fake")
        with pytest.raises(ValueError, match="不支持"):
            extract_document_text(p)

    def test_invalid_pdf_raises(self, tmp_path) -> None:
        p = tmp_path / "broken.pdf"
        p.write_bytes(b"not a real pdf")
        with pytest.raises(Exception):
            extract_document_text(p)


class TestListIndexableFiles:
    def test_namespaces(self, memory_dir: Path, uploads: Path) -> None:
        pairs = dict((rel, p) for p, rel in list_indexable_files(memory_dir, uploads))
        assert "memory/note.md" in pairs
        assert "uploads/docs/doc1.txt" in pairs

    def test_no_uploads_dir(self, memory_dir: Path) -> None:
        pairs = list_indexable_files(memory_dir, None)
        assert [rel for _, rel in pairs] == ["memory/note.md"]


async def _chunk_texts(store: MemoryStore, path: str) -> list[str]:
    db = await store._get_db()
    cursor = await db.execute("SELECT text FROM chunks WHERE path=?", (path,))
    return [row["text"] for row in await cursor.fetchall()]


async def test_file_rechunk_recovers_without_invalidating_note_references(memory_dir, tmp_path, monkeypatch):
    from agent.memory import memory_sync

    path = memory_dir / "note.md"
    key = "memory/note.md"
    line = ("🦊 重复文字 " * 420) + " literal <|endoftext|> jadecoil"
    path.write_text("# 标题\n" + line, encoding="utf-8")
    store = MemoryStore(str(tmp_path / "segments.sqlite"), notes_root=memory_dir)

    async def update() -> int:
        return await index_single_file(store, Embedder(), path, key)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(memory_sync, "_get_encoder", lambda: None)
            cold = await update()
            assert cold > 1 and await update() == 0
            original = await store.get_file(key)
        warm = await update()
        assert warm == len(await _chunk_texts(store, key)) > 1
        current = await store.get_file(key)
        assert original["hash"] == current["hash"] == current["link_revision"]
        assert original["chunk_profile"] != current["chunk_profile"]
        assert await update() == 0
        with monkeypatch.context() as patch:
            patch.setattr(memory_sync, "_get_encoder", lambda: None)
            assert await update() == 0
        hits = await store.search_chunks_fts("jadecoil")
        assert hits and all("jadecoil" in h["snippet"] and h["start_line"] == h["end_line"] == 2
                            and h["provenance"]["truncated"] for h in hits)
        path.write_text("# 标题\n修改" + line, encoding="utf-8")
        assert not await store.search_chunks_fts("jadecoil")
    finally:
        await store.close()


@pytest.mark.parametrize("cancel", [False, True])
async def test_fts_maintenance_is_bounded_and_separate_from_source_commits(
    store: MemoryStore, memory_dir: Path, uploads: Path, monkeypatch: pytest.MonkeyPatch, cancel: bool,
) -> None:
    db = await store._get_db()
    execute = db.execute
    pages: list[int] = []

    async def interrupt(sql: str, params: tuple[int, ...]) -> None:
        await execute(sql, params)
        pages.append(params[0])
        if len(pages) == 1:
            raise asyncio.CancelledError() if cancel else sqlite3.OperationalError("merge unavailable")

    def checked(sql: str, *args: Any, **kwargs: Any) -> Awaitable[object]:
        if "VALUES('merge'" in sql:
            return interrupt(sql, *args, **kwargs)
        return execute(sql, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(db, "execute", checked)
        if cancel:
            with pytest.raises(asyncio.CancelledError):
                await sync_files(store, Embedder(), memory_dir, uploads_dir=uploads)
        else:
            stats = await sync_files(store, Embedder(), memory_dir, uploads_dir=uploads)
            assert stats["synced"] == 2 and stats["failed"] == 0
    assert not db.in_transaction
    assert len(pages) == (1 if cancel else 2) and min(pages) > 0
    before = await store.search_chunks_fts("上传文档")
    stats = await sync_files(store, Embedder(), memory_dir, uploads_dir=uploads)
    assert stats["unchanged"] == 2
    assert before and await store.search_chunks_fts("上传文档") == before


class TestSyncFilesWithDocs:
    async def test_docs_indexed(self, store: MemoryStore, memory_dir: Path, uploads: Path) -> None:
        stats = await sync_files(store, Embedder(), memory_dir, uploads_dir=uploads)
        assert stats["synced"] == 2

        files = {f["path"] for f in await store.list_files()}
        assert files == {"memory/note.md", "uploads/docs/doc1.txt"}

        texts = await _chunk_texts(store, "uploads/docs/doc1.txt")
        assert any("上传文档一的内容" in t for t in texts)

    async def test_removed_doc_cleaned(self, store: MemoryStore, memory_dir: Path, uploads: Path) -> None:
        await sync_files(store, Embedder(), memory_dir, uploads_dir=uploads)
        (uploads / "docs" / "doc1.txt").unlink()

        stats = await sync_files(store, Embedder(), memory_dir, uploads_dir=uploads)
        assert stats["removed"] == 1
        files = {f["path"] for f in await store.list_files()}
        assert files == {"memory/note.md"}
        assert await _chunk_texts(store, "uploads/docs/doc1.txt") == []

    async def test_docx_indexed(self, store: MemoryStore, memory_dir: Path, uploads: Path) -> None:
        _make_docx(uploads / "docs" / "report.docx", "季度报告正文内容")
        stats = await sync_files(store, Embedder(), memory_dir, uploads_dir=uploads)
        assert stats["synced"] == 3
        texts = await _chunk_texts(store, "uploads/docs/report.docx")
        assert any("季度报告正文内容" in t for t in texts)

    async def test_incremental_skip_unchanged(self, store: MemoryStore, memory_dir: Path, uploads: Path) -> None:
        await sync_files(store, Embedder(), memory_dir, uploads_dir=uploads)
        stats = await sync_files(store, Embedder(), memory_dir, uploads_dir=uploads)
        assert stats["synced"] == 0
        assert stats["unchanged"] == 2
        assert stats["failed"] == 0

    async def test_office_formats_and_partial_failure(self, store, memory_dir, uploads) -> None:
        from openpyxl import Workbook
        from pptx import Presentation

        workbook = Workbook()
        workbook.active.append(["回款计划", 120])
        workbook.save(uploads / "docs" / "plan.xlsx")
        presentation = Presentation()
        slide = presentation.slides.add_slide(presentation.slide_layouts[1])
        slide.shapes.title.text = "执行安排"
        presentation.save(uploads / "docs" / "plan.pptx")
        (uploads / "docs" / "broken.pdf").write_bytes(b"invalid pdf")
        stats = await sync_files(store, Embedder(), memory_dir, uploads_dir=uploads)
        assert stats["synced"] == 4
        assert stats["failed"] == 1
        assert "回款计划" in "".join(await _chunk_texts(store, "uploads/docs/plan.xlsx"))
        assert "执行安排" in "".join(await _chunk_texts(store, "uploads/docs/plan.pptx"))


@pytest.mark.parametrize("mode", ["fts", "like", "vector", "unified"])
async def test_file_retrieval_preserves_tail_evidence_and_lines(store, mode) -> None:
    text = "不相关的背景介绍。\n" * 100 + "重试预算 应当保留这条关键事实。\n" + "附录内容\n" * 40
    await store.upsert_chunks([{
        "id": "chunk", "path": "memory/retry.md", "start_line": 30,
        "end_line": 30 + text.count("\n"), "hash": "content", "text": text,
        "embedding": pack_embedding([1.0, 0.0]), "updated_ns": time.time_ns(),
    }])
    if mode == "like":
        store._files._conn.chunks_fts_available = False
    if mode == "vector":
        store._files._conn.vec_available = False
        results = await store.search_chunks_vector([1.0, 0.0], query="重试预算")
    elif mode == "unified":
        results = [r.model_dump() for r in await store.search_unified("重试预算", [1.0, 0.0])]
    else:
        results = await store.search_chunks_fts("重试预算")
    assert len(results) == 1
    result = results[0]
    assert "重试预算" in result["snippet"]
    assert len(result["snippet"]) <= 500
    assert 30 < result["start_line"] <= 130 <= result["end_line"]
    assert result["provenance"]["chunk_start_line"] == 30
    assert result["provenance"]["truncated"]


@pytest.mark.parametrize("fts", [True, False])
@pytest.mark.parametrize(("query", "symbol"), [("scope_id", "scope_id"), ("flowmachine", "FlowMachine")])
async def test_symbol_at_file_tail_survives_both_excerpt_budgets(
    store: MemoryStore, fts: bool, query: str, symbol: str,
) -> None:
    from unittest.mock import patch

    from agent.memory.store import tokenizer

    text = "请帮我确认在项目里具体有什么用。" + "普通说明" * 108 + f"用 {symbol} 标明来源。"
    await store.upsert_chunks([{
        "id": "tail", "path": "uploads/guide.md", "start_line": 2, "end_line": 2,
        "hash": "tail", "text": text, "embedding": pack_embedding([1.0, 0.0]), "updated_ns": time.time_ns(),
    }])
    store._conn.chunks_fts_available = fts
    with patch.object(tokenizer, "tokenize_for_query", wraps=tokenizer.tokenize_for_query) as tokenize:
        result, = await store.search_unified(f"请帮我确认 {query} 在项目里具体有什么用？", [1.0, 0.0])
        assert tokenize.call_count == 1
    assert result.start_line == result.end_line == 2
    assert result.snippet == text
    for budget in (300, 100):
        assert symbol in result.display_text(budget) and len(result.display_text(budget)) <= budget


async def test_full_text_supplement_keeps_limits_and_directory_filters(store: MemoryStore) -> None:
    generic = "how to troubleshoot problems with project documentation and configuration"
    texts = [generic] * 5 + ["其他资料"] * 30 + ["ReplyPolicy 选择助手", "PrivateNoticeKey 受限"]
    await store.upsert_chunks([{
        "id": str(index), "hash": str(index), "text": text,
        "path": "uploads/hidden/admin.md" if index == len(texts) - 1 else "uploads/help.md",
        "start_line": index + 1, "end_line": index + 1, "updated_ns": time.time_ns(),
    } for index, text in enumerate(texts)])
    db = await store._get_db()
    statements: list[str] = []
    await db.set_trace_callback(statements.append)
    try:
        for target, present in (("ReplyPolicy", True), ("replypolicy", True),
                                ("PrivateNoticeKey", False), ("privatenoticekey", False)):
            statements.clear()
            results = await store._files.search_chunks_fts(
                f"{generic} {target}", limit=3, exclude_note_dirs=("uploads/hidden",),
            )
            assert len(results) == 3
            assert any(target.casefold() in item["snippet"].casefold() for item in results) is present
            assert sum("WHERE chunks_fts MATCH" in sql for sql in statements) == 2
        for query, size in (("ReplyPolicy", 1), ("Explain unavailable documentation for ReplyPolicy", 2)):
            statements.clear()
            rows = await store.search_chunks_fts(query, limit=size)
            assert len(rows) == size and any("ReplyPolicy" in item["snippet"] for item in rows)
            assert sum("WHERE chunks_fts MATCH" in sql for sql in statements) == 1
    finally:
        await db.set_trace_callback(None)


@pytest.mark.parametrize("mode", ["fts", "like", "vec", "scan"])
async def test_reference_dirs_and_failed_indexes_filter_before_file_top_k(store, monkeypatch, mode):
    hidden = "memory/资料_%/月报"
    siblings = ["memory/资料_%/月报表/note.md", "memory/资料_X/月报/note.md", "uploads/docs/note.md"]
    paths = [f"{hidden}/deep/{i}.md" for i in range(30)] + siblings
    await store.upsert_chunks([{
        "id": f"c{i:02d}", "path": path, "start_line": 1, "end_line": 1, "hash": str(i),
        "text": "scopeword" if i < 30 else "scopeword with other context",
        "embedding": pack_embedding([1.0, 0.0] if i < 30 else [0.8, 0.6]), "updated_ns": 1,
    } for i, path in enumerate(paths)])
    files = store._files
    if mode in {"fts", "like"}:
        if mode == "fts":
            monkeypatch.setattr(files, "_search_chunks_like", AsyncMock(side_effect=AssertionError("FTS fallback")))
        else:
            monkeypatch.setattr(files._conn, "chunks_fts_available", False)
        query = "scopeword"
        search = files.search_chunks_fts
    else:
        if mode == "vec":
            monkeypatch.setattr(files, "_fetch_chunks_vector_batch", AsyncMock(side_effect=AssertionError("vec fallback")))
        else:
            monkeypatch.setattr(files._conn, "vec_available", False)
        query = [1.0, 0.0]
        search = files.search_chunks_vector
    full = await search(query, limit=3)
    assert len(full) == 3 and all(hit["path"].startswith(hidden + "/") for hit in full)
    scoped = await search(query, limit=3, exclude_note_dirs=(hidden,))
    assert {hit["path"] for hit in scoped} == set(siblings)
    assert await search(query, limit=3) == full

    # 失效文件与目录限制共用候选边界，两者都不能挤掉排在后面的有效证据。
    await store.upsert_file(siblings[-1], "v1", 1, 1)
    await store.mark_file_stale(siblings[-1])
    selected = await search(query, limit=3, exclude_note_dirs=(hidden,))
    assert {hit["path"] for hit in selected} == set(siblings[:-1])
    for path in paths[:-len(siblings)]:
        await store.upsert_file(path, "v1", 1, 1)
        await store.mark_file_stale(path)
    assert {hit["path"] for hit in await search(query, limit=2)} == set(siblings[:-1])

    # 没有原件需要核验时，线程池中的其他工作不能阻塞记忆检索。
    queued = AsyncMock(wraps=asyncio.to_thread)
    monkeypatch.setattr(asyncio, "to_thread", queued)
    assert not await search(query, limit=2, exclude_note_dirs=("memory", "uploads"))
    queued.assert_not_awaited()


async def test_live_document_checks_source_on_selection_and_delivery(tmp_path, uploads, memory_dir):
    from agent.memory.note_navigation import recheck_note_hits

    store = MemoryStore(str(tmp_path / "live-docs.sqlite"), uploads_root=uploads)
    file = uploads / "docs" / "doc1.txt"
    key = "uploads/docs/doc1.txt"
    try:
        file.write_text("blueharbor", encoding="utf-8")
        assert await index_single_file(store, Embedder(), file, key) == 1
        hits = await store.search_unified("blueharbor")
        assert len(hits) == 1 and hits[0].path == key and hits[0].file_signature
        assert "file_signature" not in hits[0].model_dump()
        assert await recheck_note_hits(store, hits) == hits

        replacement = file.with_suffix(".tmp")
        replacement.write_text("greenriver", encoding="utf-8")
        stamp = file.stat().st_mtime_ns
        os.utime(replacement, ns=(stamp, stamp))
        replacement.replace(file)
        assert file.stat().st_size == len("blueharbor") and file.stat().st_mtime_ns == stamp
        assert not await recheck_note_hits(store, hits)
        assert not await store.search_unified("blueharbor")
        assert (await sync_files(store, Embedder(), memory_dir))["synced"] == 2
        assert (await store.search_unified("greenriver"))[0].path == key
        file.unlink()
        assert not await store.search_unified("greenriver")
        assert (await sync_files(store, Embedder(), memory_dir))["removed"] == 1
    finally:
        await store.close()


async def test_bad_source_pauses_index_and_restores_unchanged_chunks(store, uploads, monkeypatch):
    from services.memory import MemoryService

    file = uploads / "docs" / "doc1.txt"
    key = "uploads/docs/doc1.txt"
    original = b"blueharbor"
    file.write_bytes(original)
    stamp = file.stat().st_mtime_ns
    await index_single_file(store, Embedder(), file, key)
    db = await store._get_db()
    sql = "SELECT id, hash, updated_ns, embedding FROM chunks ORDER BY id"
    chunks = await db.execute_fetchall(sql)
    monkeypatch.setattr("services.memory.require_runtime", lambda: SimpleNamespace(memory_store=store))

    # 解析失败即使文件属性完全相同也生效。回填途中失效的结果不能再进入向量库。
    async def invalidate(texts: list[str]) -> list[list[float]]:
        assert texts == ["blueharbor"]
        file.write_bytes(b"\xff" * len(original))
        os.utime(file, ns=(stamp, stamp))
        with pytest.raises(UnicodeDecodeError):
            await index_single_file(store, Embedder(), file, key)
        return [[1.0, 0.0]]

    assert not await store.backfill_chunk_embeddings(SimpleNamespace(embed_text=invalidate))
    assert (await store.count_pending_embeddings())["chunks"] == 0
    assert (await store.get_index_status())["stale_files"] == 1
    assert (await MemoryService().list_documents())[0]["stale"]
    assert not await store.search_chunks_fts("blueharbor")
    assert await db.execute_fetchall(sql) == chunks
    file.write_text("   ", encoding="utf-8")
    with pytest.raises(ValueError, match="无可用文本"):
        await index_single_file(store, Embedder(), file, key)

    file.write_bytes(original)
    changed = stamp + 3_000_000_000
    os.utime(file, ns=(changed, changed))
    assert await index_single_file(store, Embedder(), file, key) == 0
    assert await db.execute_fetchall(sql) == chunks
    assert (await store.get_file(key))["mtime_ns"] == file.stat().st_mtime_ns
    assert not (await MemoryService().list_documents())[0]["stale"]
    assert "stale_files" not in await store.get_index_status()
    assert (await store.count_pending_embeddings())["chunks"] == 1
    assert (await store.search_chunks_fts("blueharbor"))[0]["path"] == key


async def test_source_change_during_index_publication_rolls_back(store, uploads, monkeypatch):
    path = uploads / "docs" / "doc1.txt"
    key = "uploads/docs/doc1.txt"
    path.write_bytes(b"original")
    await index_single_file(store, Embedder(), path, key)
    stamp = path.stat().st_mtime_ns
    path.write_bytes(b"replaced")
    os.utime(path, ns=(stamp, stamp))
    write = store._files._write_chunks
    staged, release = asyncio.Event(), asyncio.Event()

    async def change_after_write(*args):
        await write(*args)
        staged.set()
        await release.wait()
        path.write_bytes(b"second change")

    monkeypatch.setattr(store._files, "_write_chunks", change_after_write)
    publish = asyncio.create_task(index_single_file(store, Embedder(), path, key))
    try:
        await asyncio.wait_for(staged.wait(), 5)
        query = asyncio.create_task(store.search_chunks_fts("replaced"))
        await asyncio.sleep(0)
    finally:
        release.set()
    with pytest.raises(OSError, match="变化"):
        await publish
    assert await _chunk_texts(store, key) == ["original"]
    assert not await query and not await store.search_chunks_fts("original")
    assert (await store.get_file(key))["stale"]


@pytest.mark.parametrize("cancel", [False, True])
async def test_failed_file_replacement_preserves_previous_index(store, memory_dir, monkeypatch, cancel) -> None:
    path = memory_dir / "note.md"
    await index_single_file(store, Embedder(), path, "memory/note.md")
    old_file = await store.get_file("memory/note.md")
    old_chunks = await _chunk_texts(store, "memory/note.md")
    write_chunks = store._files._write_chunks

    async def fail_after_write(*args):
        await write_chunks(*args)
        raise asyncio.CancelledError() if cancel else RuntimeError("write interrupted")

    monkeypatch.setattr(store._files, "_write_chunks", fail_after_write)
    path.write_text("更新后的内容", encoding="utf-8")
    with pytest.raises(asyncio.CancelledError if cancel else RuntimeError):
        await index_single_file(store, Embedder(), path, "memory/note.md")
    assert await store.get_file("memory/note.md") == old_file
    assert await _chunk_texts(store, "memory/note.md") == old_chunks
    assert await store.search_chunks_fts("记忆文件")
    assert not await store.search_chunks_fts("更新")


async def test_live_notes_validate_chunks_and_follow_only_current_section_evidence(tmp_path, monkeypatch):
    from agent.memory import notes, tools
    from agent.memory.memory_retriever import MemoryRetriever
    from agent.memory.memory_types import MemoryEntry, MemoryType, RetrievalPlan
    from agent.memory.note_navigation import resolve_note_links
    from agent.memory.recall_fast import search_local
    from agent.messages import build_entity_scope
    from core.config import ConfigManager
    from core.conversation_scope import bind_scope, reset_scope
    from services.memory import MemoryService

    root = tmp_path / "notes"
    store = MemoryStore(str(tmp_path / "live.sqlite3"), notes_root=root)
    monkeypatch.setattr(notes, "_memory_dir", root)
    pending = []
    monkeypatch.setattr(notes, "_schedule_file_resync", pending.append)
    embedder = Embedder()
    key = "memory/projects/guide.md"
    path = notes.resolve_memory_file(key)
    tools.memory_tools_port.set(tools.MemoryToolDeps(store, None))
    token = bind_scope("user_qq:42")
    try:
        async def fact(text, sensitivity="normal"):
            return await store.add(MemoryEntry(memory_type=MemoryType.SEMANTIC, content=text,
                                               tags=["user:qq:42"], metadata={"sensitivity": sensitivity}))

        current, old = await fact("window on Wednesday"), await fact("outdated schedule")
        private, retired = await fact("private home address", "private"), await fact("retired answer")
        await store.merge_into_keep(current, [old])
        await store.archive_memory(retired)
        session_id = await store.add(MemoryEntry(content="window detail", memory_type=MemoryType.SEMANTIC,
            tags=["user:qq:42#work"], metadata={"sensitivity": "private"}))
        note = (f"# Other\nDifferent topic mem:{retired}\n## Launch\nmercuryalias\n"
                + ("detail heading stays valid\n" * 110)
                + f"windows mem:{old} mem:{current} mem:{private} mem:{retired}\n"
                + "## Another\notherkey\n```text\nmem:99999\n```\n"
                + f"## Work\nmeetingalias mem:{session_id}\n")
        revision = notes.write_note_snapshot(key, note)
        await index_single_file(store, embedder, path, key)
        hits = await store.search_unified("mercuryalias")
        assert len(hits) == 1 and hits[0].provenance["note_heading"] == "## Launch"
        assert hits[0].provenance["chunk_end_line"] < note[:note.index("windows mem:")].count("\n") + 1
        assert not await store.search_unified("mercuryalias", require_tags=["type:fact"])
        assert [r.id for r in await resolve_note_links(store, hits, "group_qq:42")] == [f"mem:{current}"]
        allowed = await resolve_note_links(store, hits, "user_qq:42")
        assert [r.id for r in allowed] == [f"mem:{current}", f"mem:{private}"]
        assert all(r.provenance["via_note"] == f"{key}:3" for r in allowed)
        other_hits = await store.search_unified("otherkey")
        assert other_hits and not await resolve_note_links(store, other_hits, "user_qq:42")
        session_hits = await store.search_unified("meetingalias")
        for kind, adapter, window, expected in (("user", "qq", "work", True), ("user", "qq", "home", False),
                                                ("group", "qq", "work", False), ("user", "telegram", "work", False)):
            linked = await resolve_note_links(store, session_hits, build_entity_scope(kind, adapter, "42", window))
            assert [item.id for item in linked] == ([f"mem:{session_id}"] if expected else [])
        retriever = MemoryRetriever(store, embedder)
        messages = await retriever.format_results(hits, scope="group_qq:42")
        assert "window on Wednesday" in str(messages) and "private home address" not in str(messages)
        dialogue = [{"role": "user", "content": text} for text in ("prior question", "mercuryalias")]
        monkeypatch.setattr(retriever, "plan_retrieval", AsyncMock(return_value=RetrievalPlan(queries=["otherkey"])))
        assert key in str(await retriever.recall(dialogue))
        ConfigManager.set("memory_recall_reference_dirs", ["memory/projects"])
        assert key not in str(await retriever.recall(dialogue))
        diagnostic = await retriever.diagnostic_recall("mercuryalias")
        assert all(hit.path != key for hit in diagnostic["results"])
        assert not await search_local(retriever, "mercuryalias")
        assert key not in notes.build_file_index_block()
        assert any(item["path"] == key for item in notes.list_all_memory_files())
        import json
        manual = json.loads(await tools.recall("mercuryalias"))
        section = next(item for item in manual["results"] if item.get("path") == key)
        assert section["provenance"]["note_section_line"] == 3
        assert "note_references" not in section["provenance"]
        assert [item["id"] for item in manual["related"] if item.get("hop") == "note"] == [r.id for r in allowed]
        assert notes.read_note_snapshot(key) == (note, revision)
        assert MemoryService.delete_memory_file(key, revision)
        assert pending[-1] == path and await store.get_file(key)
        assert not await store.search_unified("mercuryalias")
        assert not await retriever.format_results(hits, scope="user_qq:42")
        path.write_text("replacementkey", encoding="utf-8")
        assert not await store.search_unified("mercuryalias")
        await index_single_file(store, embedder, path, key)
        assert (await store.search_unified("replacementkey"))[0].path == key
    finally:
        reset_scope(token)
        tools.memory_tools_port.unbind()
        await store.close()


@pytest.mark.parametrize(("text", "line"), [
    ("# Checkout\n\n## Checkout\nmem:1 mem:4", 3),
    ("# Checkout\n## Checkout\n### Checkout\nmem:1 mem:4", 3),
    ("# Checkout\nI wrote down mem:2\n## Checkout\nmem:1 mem:4", None),
    ("# Index\n## Checkout\nmem:3\n## Checkout\nmem:1 mem:4", None),
])
def test_only_an_empty_same_title_parent_resolves_to_its_child(text, line):
    from agent.memory.note_navigation import note_passage
    from agent.memory.passages import PassageQuery
    _, anchor = note_passage(text, PassageQuery.from_text("checkout"), first_line=1)
    assert anchor == line


async def test_document_preparation_does_not_block_event_loop(store, memory_dir, monkeypatch) -> None:
    from agent.memory import memory_sync

    started, release = threading.Event(), threading.Event()
    read = memory_sync._read_indexable_content

    def wait_for_release(path):
        started.set()
        if not release.wait(2):
            raise TimeoutError("document preparation blocked the event loop")
        return read(path)

    monkeypatch.setattr(memory_sync, "_read_indexable_content", wait_for_release)
    task = asyncio.create_task(index_single_file(store, Embedder(), memory_dir / "note.md", "memory/note.md"))
    try:
        assert await asyncio.to_thread(started.wait, 1)
        assert not task.done()
    finally:
        release.set()
    assert await task > 0


async def test_deleted_note_resync_preserves_recreation_and_removes_orphan(store, memory_dir, monkeypatch):
    from types import SimpleNamespace

    from agent.memory import notes
    from agent.runtime import singleton

    path = memory_dir / "note.md"
    key = "memory/note.md"
    runtime = SimpleNamespace(memory_store=store, embedder=Embedder())
    monkeypatch.setattr(singleton, "require_runtime", lambda: runtime)
    monkeypatch.setattr(notes, "_memory_dir", memory_dir)
    notifications = []
    monkeypatch.setattr(notes, "_schedule_file_resync", notifications.append)
    await notes._resync_single_file(path)
    _, original_revision = notes.read_note_snapshot(key)
    with pytest.raises(notes.NoteConflict):
        notes.delete_memory_file(key, expected_revision="stale")
    assert await store.get_file(key) and not notifications
    assert notes.delete_memory_file(key, expected_revision=original_revision)
    notes.write_note_snapshot(key, "replacement")
    for changed in reversed(notifications):
        await notes._resync_single_file(changed)
    assert await _chunk_texts(store, key) == ["replacement"]
    assert notes.delete_memory_file(key)
    await notes._resync_single_file(notifications[-1])
    assert await store.get_file(key) is None and not await store.search_chunks_fts("replacement")


async def test_slow_snapshot_cannot_replace_newer_same_size_note(store, memory_dir, monkeypatch) -> None:
    path, key = memory_dir / "note.md", "memory/note.md"
    path.write_text("original", encoding="utf-8")
    from agent.memory import memory_sync

    paused, resume = threading.Event(), threading.Event()
    chunk_lines = memory_sync._chunk_lines

    def pause_first(*args):
        if not paused.is_set():
            paused.set()
            assert resume.wait(5)
        return chunk_lines(*args)

    monkeypatch.setattr(memory_sync, "_chunk_lines", pause_first)
    first = asyncio.create_task(index_single_file(store, Embedder(), path, key))
    try:
        assert await asyncio.to_thread(paused.wait, 5)
        from core.file_utils import atomic_write_text
        atomic_write_text(path, "modified")
        second = asyncio.create_task(index_single_file(store, Embedder(), path, key))
    finally:
        resume.set()
    with pytest.raises(OSError, match="变化"):
        await first
    assert await second == 1
    assert await _chunk_texts(store, key) == ["modified"]
    assert not await store.search_chunks_fts("original")


async def test_stale_scan_prunes_unsupported_file_and_preserves_recreated_note(store, memory_dir, uploads, monkeypatch):
    from agent.memory import memory_sync

    key, path = "memory/note.md", memory_dir / "note.md"
    await index_single_file(store, Embedder(), path, key)
    invalid = uploads / "elsewhere.txt"
    invalid.write_text("outside docs", encoding="utf-8")
    await index_single_file(store, Embedder(), invalid, "uploads/elsewhere.txt")
    monkeypatch.setattr(memory_sync, "list_indexable_files", lambda *_: [])
    result = await sync_files(store, Embedder(), memory_dir, uploads_dir=uploads)
    assert result["removed"] == 1 and await store.get_file(key)
    assert await store.get_file("uploads/elsewhere.txt") is None
    assert invalid.exists()
