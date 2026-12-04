"""记忆文件索引同步：扫描 memory/*.md + uploads/docs 文档，增量分块并生成 embedding 索引。

参考 OpenClaw 的 manager-sync-ops.ts / internal.ts 实现。
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, Optional
from weakref import WeakValueDictionary

from core.log import log

from .doc_extract import extract_document_text
from .embedding import Embedder
from .memory_store import MemoryStore
from .memory_utils import file_index_hash, hash_text, is_indexable_file, list_indexable_files, pack_embedding
from .note_references import note_citations
from .topic_conclusions import topic_path

# 分块参数（参考 OpenClaw 默认值）
DEFAULT_CHUNK_TOKENS = 400
DEFAULT_CHUNK_OVERLAP = 80
_CHARS_PER_TOKEN = 3

_tiktoken_encoder: Any = None
_tiktoken_failed = False


_index_locks: WeakValueDictionary[Path, asyncio.Lock] = WeakValueDictionary()


def file_index_lock(path: Path) -> asyncio.Lock:
    """索引快照、发布与清扫共享的路径锁，空闲路径不占常驻内存。"""
    return _index_locks.setdefault(path.resolve(), asyncio.Lock())


def _get_encoder() -> Any:
    """惰性加载 cl100k_base 编码器，不可用时返回 None 走字符估算。"""
    global _tiktoken_encoder, _tiktoken_failed
    if _tiktoken_encoder is not None or _tiktoken_failed:
        return _tiktoken_encoder
    try:
        import tiktoken
        _tiktoken_encoder = tiktoken.get_encoding("cl100k_base")
    except Exception as exc:
        log(f"tiktoken 不可用，降级为字符估算切块: {exc}", "WARNING", tag="思维")
        _tiktoken_failed = True
    return _tiktoken_encoder


def _line_units(lines: list[str]) -> list[int]:
    """逐行计算 token 数（含换行符 1 token）；无编码器时按字符估算。"""
    encoder = _get_encoder()
    if encoder is None:
        return [max(1, (len(line) + _CHARS_PER_TOKEN) // _CHARS_PER_TOKEN) for line in lines]
    return [len(encoder.encode(line)) + 1 for line in lines]


def chunk_markdown(
    content: str,
    *,
    chunk_tokens: int = DEFAULT_CHUNK_TOKENS,
    overlap_tokens: int = DEFAULT_CHUNK_OVERLAP,
) -> list[Dict[str, Any]]:
    """将 Markdown 内容按 token 限制分块，返回 [{start_line, end_line, text, hash}]。"""
    lines = content.split("\n")
    if not lines:
        return []

    max_tokens = max(32, chunk_tokens)
    overlap_tokens = min(max(0, overlap_tokens), max_tokens // 2)
    line_units = _line_units(lines)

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

    for i, line in enumerate(lines):
        line_no = i + 1
        line_size = line_units[i]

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


def _default_uploads_dir() -> Path:
    from core.path import ConfigPaths, project_root
    return Path(project_root()) / ConfigPaths.UPLOAD_DIR


def _read_indexable_content(file_path: Path) -> tuple[os.stat_result, str]:
    """读取文档快照；读取期间变化的文件交由下一次同步重试。"""
    stat = file_path.stat()
    content = (file_path.read_text(encoding="utf-8") if file_path.suffix.lower() in {".md", ".txt"}
               else extract_document_text(file_path))
    after = file_path.stat()
    if (stat.st_mtime_ns, stat.st_size) != (after.st_mtime_ns, after.st_size):
        raise OSError(f"文件读取期间发生变化: {file_path.name}")
    return stat, content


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
        try:
            stat, content = await asyncio.to_thread(_read_indexable_content, file_path)
        except FileNotFoundError:
            if not remove_missing:
                raise
            # 只清理已消失的原件。读取期间同名重建时，在同一索引锁内改为处理新文件。
            try:
                file_path.stat()
            except FileNotFoundError:
                await store.delete_file(rel_path)
                return 0
            stat, content = await asyncio.to_thread(_read_indexable_content, file_path)

        file_hash = file_index_hash(content)
        is_note = rel_path.startswith("memory/")
        if not force:
            existing = await store.get_file(rel_path)
            if existing and existing["hash"] == file_hash:
                if is_note and existing.get("link_revision") != file_hash:
                    await store.references.reindex_note(rel_path, file_hash, await asyncio.to_thread(
                        note_citations, content, topic=topic_path(rel_path)))
                return 0

        chunks = await asyncio.to_thread(chunk_markdown, content)

        chunk_dicts: list[Dict[str, Any]] = []
        now_ns = int(time.time() * 1e9)
        cached_embeddings = await store.get_cached_embeddings([ch["hash"] for ch in chunks])

        for ch in chunks:
            chunk_id = f"{rel_path}:{ch['start_line']}-{ch['end_line']}"
            embedding_blob: Optional[bytes] = None

            # 只命中缓存即落库；未命中的留 NULL，由后台 EmbeddingWorker 批量补全
            cached = cached_embeddings.get(ch["hash"])
            if cached:
                embedding_blob = pack_embedding(cached)

            chunk_dicts.append({
                "id": chunk_id,
                "path": rel_path,
                "start_line": ch["start_line"],
                "end_line": ch["end_line"],
                "hash": ch["hash"],
                "text": ch["text"],
                "embedding": embedding_blob,
                "updated_ns": now_ns,
            })

        current = file_path.stat()
        if (stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns) != (
                current.st_ino, current.st_size, current.st_mtime_ns, current.st_ctime_ns):
            raise OSError(f"索引准备期间文件发生变化: {file_path.name}")
        links = await asyncio.to_thread(note_citations, content, topic=topic_path(rel_path)) if is_note else None
        written = await store.replace_file_index(rel_path, file_hash, stat.st_mtime_ns, stat.st_size, chunk_dicts, links)
        log(f"📄 索引文件: {rel_path} → {written} chunks", tag="思维")
        return written


async def sync_files(
    store: MemoryStore,
    embedder: Embedder,
    memory_dir: Path,
    *,
    force: bool = False,
    uploads_dir: Optional[Path] = None,
) -> Dict[str, int]:
    """增量同步记忆文件与上传文档到索引。

    对比 files 表中的 hash，只处理新增/变化的文件。
    返回同步、未变化、失败、移除的文件数与写入块数；单文件失败不阻断其他文件。
    """
    if uploads_dir is None:
        uploads_dir = _default_uploads_dir()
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

    return stats
