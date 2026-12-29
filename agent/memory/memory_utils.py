"""记忆系统公共工具函数。

提取自 memory_store / memory_sync / embedder 中的共用逻辑，
消除模块间的私有函数依赖和重复实现。
"""

from __future__ import annotations

import hashlib
import os
import stat
import struct
from collections.abc import Iterable
from pathlib import Path
from typing import NamedTuple

import numpy as np


def pack_embedding(vec: list[float]) -> bytes:
    """将浮点向量打包为二进制 blob。"""
    return struct.pack(f"{len(vec)}f", *vec)


def unpack_embedding(blob: bytes) -> list[float]:
    """将二进制 blob 解包为浮点向量。"""
    n = len(blob) // 4
    return list(struct.unpack(f"{n}f", blob))


def cosine_similarity(a: list[float], b: list[float]) -> float:
    """计算余弦相似度；空、异维、零模或非有限向量返回 0.0。"""
    if not a or not b or len(a) != len(b):
        return 0.0
    left, right = np.asarray(a, dtype=np.float64), np.asarray(b, dtype=np.float64)
    with np.errstate(over="ignore", invalid="ignore", divide="ignore"):
        denominator = np.linalg.norm(left) * np.linalg.norm(right)
        score = np.dot(left, right) / denominator if denominator > 0 else 0.0
    return float(np.clip(score, -1.0, 1.0)) if np.isfinite(score) else 0.0


def rank_embedding_blobs(
    query_vec: list[float], blobs: list[bytes | None], *, limit: int, min_score: float,
) -> list[tuple[int, float]]:
    """批量精确评分，返回 (原位置, 分数) 前 limit 项，同分保留输入顺序。

    批内拼接的 BLOB 共用一个 float32 视图，用 float64 累加，无需扩展整页矩阵。
    损坏、异维或非有限向量不作为证据，零模向量得分为 0。
    调用方按页传入，内存随页大小而非库大小增长。
    """
    if not query_vec or limit <= 0:
        return []
    query = np.asarray(query_vec, dtype=np.float64)
    with np.errstate(over="ignore", invalid="ignore"):
        query_norm = np.linalg.norm(query)
    if not np.isfinite(query_norm):
        return []
    vectors = [(i, blob) for i, blob in enumerate(blobs)
               if blob is not None and len(blob) == len(query_vec) * 4]
    if not vectors:
        return []
    buffer = b"".join(blob for _, blob in vectors)
    matrix = np.frombuffer(buffer, dtype=np.float32).reshape(len(vectors), len(query_vec))
    # einsum 避免小批次触发多线程 BLAS，与其它召回线程争抢计算资源。
    with np.errstate(over="ignore", invalid="ignore", divide="ignore"):
        dots = np.einsum("ij,j->i", matrix, query, dtype=np.float64)
        norms = np.sqrt(np.einsum("ij,ij->i", matrix, matrix, dtype=np.float64)) * query_norm
        scores = np.divide(dots, norms, out=np.zeros(len(vectors)), where=norms > 0)
    valid = np.isfinite(dots) & np.isfinite(norms)
    np.clip(scores, -1.0, 1.0, out=scores)
    hits = np.flatnonzero(valid & (scores >= min_score))
    ranked = hits[np.argsort(-scores[hits], kind="stable")[:limit]]
    return [(vectors[int(i)][0], float(scores[i])) for i in ranked]


def hash_text(text: str) -> str:
    """对文本内容计算 SHA-256 哈希。"""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def file_index_hash(content: str | Iterable[str]) -> str:
    """文件分块与引用共同使用的版本化快照标识。"""
    digest = hashlib.sha256(b"v2:")
    for chunk in (content,) if isinstance(content, str) else content:
        digest.update(chunk.encode("utf-8"))
    return digest.hexdigest()


def default_uploads_dir() -> Path:
    from core.path import ConfigPaths, project_root
    return Path(project_root()) / ConfigPaths.UPLOAD_DIR


class FileSignature(NamedTuple):
    """同一原件在读取、发布、融合和交付各阶段的本地快照标识。"""

    device: int
    inode: int
    size: int
    mtime_ns: int
    ctime_ns: int

    @property
    def identity(self) -> str:
        """文件号在部分系统上超过 SQLite 整数范围，独立于可保留的修改时间与大小。"""
        return f"{self.device}:{self.inode}:{self.ctime_ns}"


def file_signature(st: os.stat_result) -> FileSignature:
    return FileSignature(st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def indexed_signatures(
    keys: Iterable[str], *, notes_root: Path | None = None, docs_root: Path | None = None,
) -> dict[str, FileSignature]:
    """仅核对本批命中的文件。根目录已经解析，父目录验证不跨批次复用。"""
    found: dict[str, FileSignature] = {}
    verified: dict[tuple[Path, str], Path] = {}
    for key in dict.fromkeys(keys):
        if docs_root is not None and key.startswith("uploads/docs/"):
            root, relative = docs_root, key.removeprefix("uploads/docs/")
        elif notes_root is not None and key.startswith("memory/"):
            root, relative = notes_root, key.removeprefix("memory/")
        else:
            continue
        folder, name = os.path.split(relative)
        if not name or name in {".", ".."} or os.path.splitdrive(name)[0]:
            continue
        try:
            parent = verified.get((root, folder))
            if parent is None:
                directory = Path(folder)
                if directory.anchor or ".." in directory.parts:
                    continue
                parent = root / directory
                if not parent.resolve(strict=True).is_relative_to(root):
                    continue
                verified[root, folder] = parent
            state = os.lstat(os.path.join(parent, name))
            if stat.S_ISREG(state.st_mode):
                found[key] = file_signature(state)
        except (OSError, RuntimeError, ValueError):
            continue
    return found


def is_indexable_file(path: Path, root: Path, *, document: bool = False) -> bool:
    """扫描与清扫共用路径边界和扩展名规则。"""
    if document:
        from .doc_extract import SUPPORTED_DOC_EXTS
        supported = path.suffix.lower() in SUPPORTED_DOC_EXTS
    else:
        supported = path.match("*.md")
    return supported and path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(root.resolve())


def list_memory_md_files(memory_dir: Path) -> list[Path]:
    """扫描记忆数据目录内的 Markdown 文件，排除越界符号链接。"""
    if not memory_dir.is_dir():
        return []
    return sorted(
        p for p in memory_dir.rglob("*.md")
        if is_indexable_file(p, memory_dir)
    )


def list_indexable_files(
    memory_dir: Path,
    uploads_dir: Path | None = None,
) -> list[tuple[Path, str]]:
    """枚举全部可索引文件，返回 (绝对路径, 索引 rel_key) 对。

    rel_key 命名空间：
    - memory/**/*.md → 记忆数据目录内的路径，统一使用 memory/ 索引前缀
    - uploads/docs/** → "uploads/docs/<相对路径>"（文档命名空间）
    """
    pairs: list[tuple[Path, str]] = [
        (p, f"memory/{p.relative_to(memory_dir).as_posix()}")
        for p in list_memory_md_files(memory_dir)
    ]
    if uploads_dir is not None:
        docs_dir = uploads_dir / "docs"
        if docs_dir.is_dir():
            for p in sorted(docs_dir.rglob("*")):
                if is_indexable_file(p, docs_dir, document=True):
                    rel = str(p.relative_to(uploads_dir)).replace("\\", "/")
                    pairs.append((p, f"uploads/{rel}"))
    return pairs
