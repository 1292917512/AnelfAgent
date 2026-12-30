"""记忆文件索引同步：扫描 memory/*.md + uploads/docs 文档，增量分块并生成 embedding 索引。

模型看到的文件摘录保留原件行号，超长行可定位到行内片段，无法解析的原件暂停召回。
Token 影响：按普通文本分词并限制单个分块，分词暂不可用时以字节数保守切块。
缓存影响：原文快照与切块参数分别校验，只重建失效索引，复用同内容向量。
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Optional
from weakref import WeakValueDictionary

from core.log import log
from core.text_tokens import get_encoding as _get_encoder

from .doc_extract import extract_document_text
from .embedding import Embedder
from .memory_store import MemoryStore
from .memory_utils import (
    FileSignature,
    file_index_hash,
    file_signature,
    hash_text,
    is_indexable_file,
    list_indexable_files,
)
from .note_references import note_citations
from .topic_conclusions import topic_path

if TYPE_CHECKING:
    from tiktoken import Encoding

DEFAULT_CHUNK_TOKENS = 400
DEFAULT_CHUNK_OVERLAP = 80


def _chunk_profile(name: str) -> str:
    return f"v1:{DEFAULT_CHUNK_TOKENS}:{DEFAULT_CHUNK_OVERLAP}:{name}"


_index_locks: WeakValueDictionary[Path, asyncio.Lock] = WeakValueDictionary()


def file_index_lock(path: Path) -> asyncio.Lock:
    """索引快照、发布与清扫共享的路径锁，空闲路径不占常驻内存。"""
    return _index_locks.setdefault(path.resolve(), asyncio.Lock())


def _split_line(line: str, number: int, encoder: Encoding | None, limit: int, overlap: int) -> list[dict[str, Any]]:
    """按完整字符边界分段，行内偏移区分重复文本，整行摘要供原件核对。"""
    parts = []
    offset = 0
    digest = hash_text(line)
    while offset < len(line):
        # 对无换行的长日志限制每次编码量，避免超长连续字符串反复整行分词。
        text = line[offset:offset + limit * 6]
        if encoder is None:
            text = text.encode()[:limit].decode(errors="ignore")
            step = len(text) - overlap
        else:
            tokens = encoder.encode_ordinary(text)
            if len(tokens) > limit:
                _, starts = encoder.decode_with_offsets(tokens)
                text = text[:starts[limit]]
                step = starts[limit - overlap]
                while len(encoder.encode_ordinary(text)) > limit:
                    text = text[:-1]
            else:
                step = len(text) - overlap
        parts.append({"start_line": number, "end_line": number, "text": text, "hash": hash_text(text),
                      "column": offset, "line_hash": digest})
        if offset + len(text) == len(line):
            break
        offset += max(1, len(text) // 2, min(step, len(text)))
    return parts


def chunk_markdown(
    content: str,
    *,
    chunk_tokens: int = DEFAULT_CHUNK_TOKENS,
    overlap_tokens: int = DEFAULT_CHUNK_OVERLAP,
) -> list[Dict[str, Any]]:
    """将 Markdown 内容按 token 限制分块，返回 [{start_line, end_line, text, hash}]。"""
    return _chunk_lines(content, _get_encoder(), chunk_tokens, overlap_tokens)


def _chunk_lines(content: str, encoder: Encoding | None, chunk_tokens: int, overlap_tokens: int) -> list[dict[str, Any]]:
    max_tokens = max(32, chunk_tokens)
    overlap_tokens = min(max(0, overlap_tokens), max_tokens // 2)

    chunks: list[Dict[str, Any]] = []
    current: list[tuple[str, int, int]] = []
    current_tokens = 0

    def flush() -> None:
        if not current:
            return
        text = "\n".join(line for line, _, _ in current)
        chunks.append({
            "start_line": current[0][1],
            "end_line": current[-1][1],
            "text": text,
            "hash": hash_text(text),
        })

    def carry_overlap() -> tuple[list[tuple[str, int, int]], int]:
        if overlap_tokens <= 0 or not current:
            return [], 0
        kept: list[tuple[str, int, int]] = []
        acc = 0
        for item in reversed(current):
            acc += item[2]
            kept.insert(0, item)
            if acc >= overlap_tokens:
                break
        return kept, sum(u for _, _, u in kept)

    for line_no, line in enumerate(content.split("\n"), 1):
        if len(line) > max_tokens * 16:
            size = max_tokens + 1
        else:
            size = len(encoder.encode_ordinary(line)) if encoder is not None else len(line.encode())
        if size > max_tokens:
            flush()
            current, current_tokens = [], 0
            chunks.extend(_split_line(line, line_no, encoder, max_tokens, overlap_tokens))
            continue
        line_size = size + 1

        if current_tokens + line_size > max_tokens and current:
            flush()
            current, current_tokens = carry_overlap()
            # 重叠行与入行放不下时放弃重叠，保证块不超限
            if current and current_tokens + line_size > max_tokens:
                current, current_tokens = [], 0

        current.append((line, line_no, line_size))
        current_tokens += line_size

    flush()
    return chunks


def _check_source(path: Path, original: os.stat_result) -> FileSignature:
    current = file_signature(path.stat())
    if file_signature(original) != current:
        raise OSError(f"索引期间文件发生变化: {path.name}")
    return current


def _read_indexable_content(file_path: Path) -> tuple[os.stat_result, str, str, Encoding | None]:
    """读取文档快照；读取期间变化的文件交由下一次同步重试。"""
    stat = file_path.stat()
    content = (file_path.read_text(encoding="utf-8") if file_path.suffix.lower() in {".md", ".txt"}
               else extract_document_text(file_path))
    _check_source(file_path, stat)
    return stat, content, file_index_hash(content), _get_encoder()


def _source_snapshot(
    path: Path, *, remove_missing: bool, is_note: bool,
) -> tuple[os.stat_result, str, str, Encoding | None] | None:
    """读取失败时区分已删除、同名重建和不可用的文档。空便签允许清除旧内容。"""
    try:
        snapshot = _read_indexable_content(path)
    except FileNotFoundError:
        if not remove_missing:
            raise
        try:
            path.stat()
        except FileNotFoundError:
            return None
        snapshot = _read_indexable_content(path)
    if not is_note and not snapshot[1].strip():
        raise ValueError(f"文档无可用文本: {path.name}")
    return snapshot


async def index_single_file(
    store: MemoryStore,
    embedder: Embedder,
    file_path: Path,
    rel_path: str,
    *,
    force: bool = False,
    remove_missing: bool = False,
) -> int:
    """更新单文件索引。变更通知可指定 remove_missing 清除已消失原件的分块。"""
    async with file_index_lock(file_path):
        is_note = rel_path.startswith("memory/")
        try:
            snapshot = await asyncio.to_thread(_source_snapshot, file_path, remove_missing=remove_missing, is_note=is_note)
        except Exception:
            await store.mark_file_stale(rel_path)
            raise
        if snapshot is None:
            await store.delete_file(rel_path)
            return 0

        stat, content, file_hash, encoder = snapshot
        profile = _chunk_profile(encoder.name if encoder else "bytes")
        existing = await store.get_file(rel_path)
        # 便签交付时逐块核实正文。上传文件不在检索时重做解析，已确认的正文变化须独立于发布事务。
        if existing and not is_note and existing["hash"] != file_hash and not existing["stale"]:
            await store.mark_file_stale(rel_path)

        # 分词资源短时消失不降级已有精确分块，恢复后补齐降级的文件。
        current_profiles = {profile} if encoder else {profile, _chunk_profile("cl100k_base")}
        if (existing and not force and existing["hash"] == file_hash
                and existing.get("chunk_profile") in current_profiles):
            if is_note and existing.get("link_revision") != file_hash:
                await store.references.reindex_note(rel_path, file_hash, await asyncio.to_thread(
                    note_citations, content, topic=topic_path(rel_path)))
            if (existing["stale"] or existing["source_identity"] != file_signature(stat).identity
                    or (existing["mtime_ns"], existing["size"]) != (stat.st_mtime_ns, stat.st_size)):
                source = await asyncio.to_thread(_check_source, file_path, stat)
                await store.refresh_file(rel_path, file_hash, source)
            return 0

        chunks = await asyncio.to_thread(_chunk_lines, content, encoder, DEFAULT_CHUNK_TOKENS, DEFAULT_CHUNK_OVERLAP)

        chunk_dicts: list[Dict[str, Any]] = []
        now_ns = time.time_ns()

        for ch in chunks:
            chunk_id = f"{rel_path}:{ch['start_line']}-{ch['end_line']}"
            if "column" in ch:
                chunk_id += f"@{ch['column']}"
            chunk_dicts.append({
                "id": chunk_id,
                "path": rel_path,
                "start_line": ch["start_line"],
                "end_line": ch["end_line"],
                "hash": ch["hash"],
                "text": ch["text"],
                "line_hash": ch.get("line_hash"),
                "updated_ns": now_ns,
            })

        _check_source(file_path, stat)
        links = await asyncio.to_thread(note_citations, content, topic=topic_path(rel_path)) if is_note else None
        written = await store.replace_file_index(
            rel_path, file_hash, stat.st_mtime_ns, stat.st_size, chunk_dicts, links, chunk_profile=profile,
            check_source=lambda: _check_source(file_path, stat),
        )
        log(f"📄 索引文件: {rel_path} → {written} chunks", tag="思维")
        return written


async def sync_files(
    store: MemoryStore,
    embedder: Embedder,
    memory_dir: Path | None = None,
    *,
    force: bool = False,
    uploads_dir: Optional[Path] = None,
) -> Dict[str, int]:
    """增量同步记忆文件与上传文档到索引。

    对比 files 表中的 hash，只处理新增/变化的文件。
    返回同步、未变化、失败、移除的文件数与写入块数；单文件失败不阻断其他文件。
    """
    if memory_dir is None:
        from .notes import get_memory_dir
        memory_dir = store.notes_root or get_memory_dir()
    if uploads_dir is None:
        uploads_dir = store.uploads_root
    files = await asyncio.to_thread(list_indexable_files, memory_dir, uploads_dir)
    stats = {"synced": 0, "unchanged": 0, "failed": 0, "removed": 0, "chunks": 0}

    try:
        await store.references.backfill()
    except sqlite3.Error as exc:
        log(f"记忆反向索引留待下次补齐：{type(exc).__name__}", "WARNING", tag="记忆")
    indexed_files = {f["path"]: f for f in await store.list_files()}
    current_paths: set[str] = set()

    for file_path, rel_path in files:
        current_paths.add(rel_path)
        try:
            written = await index_single_file(
                store, embedder, file_path, rel_path,
                force=force,
            )
        except Exception as exc:
            stats["failed"] += 1
            log(f"文件索引失败 [{rel_path}]: {exc}", "WARNING", tag="思维")
            continue
        if written:
            stats["synced"] += 1
            stats["chunks"] += written
        else:
            stats["unchanged"] += 1

    for old_path in indexed_files:
        if old_path not in current_paths:
            prefix, _, relative = old_path.partition("/")
            root = memory_dir if prefix == "memory" else uploads_dir
            disk = root / relative
            async with file_index_lock(disk):
                if ((prefix == "memory" and is_indexable_file(disk, memory_dir)) or
                        (prefix == "uploads" and is_indexable_file(disk, uploads_dir / "docs", document=True))):
                    continue
                await store.delete_file(old_path)
            stats["removed"] += 1
            log(f"🗑️ 移除索引: {old_path}", tag="思维")

    if stats["synced"] or stats["removed"] or stats["failed"]:
        log(
            f"📊 文件同步完成: 同步 {stats['synced']} 文件, "
            f"移除 {stats['removed']} 文件, 失败 {stats['failed']} 文件, 共 {stats['chunks']} chunks",
            tag="思维",
        )
        if stats["chunks"]:
            from .embedding import wake_embedding_worker
            wake_embedding_worker()

    # 已有库和上次未完成的归并也可随周期同步继续，无需再次修改原件。
    await store.merge_fts_segments()
    return stats
