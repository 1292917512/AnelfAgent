"""读取工作成果的可复核快照，仅在登记或打开原件时访问磁盘。

模型可见相对路径、大小、可用的内容摘要和短摘录。大文件不在召回时全文散列。
无模型调用，仅工具或动态召回结果携带快照，稳定前缀不变。
"""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path
from typing import BinaryIO, TypedDict


class FileSnapshot(TypedDict):
    size: int
    revision: str
    excerpt: str


_HASH_LIMIT = 8 * 1024 * 1024
_TEXT = {".md", ".txt", ".csv", ".json", ".yaml", ".yml", ".toml", ".py", ".ts", ".tsx", ".js", ".log"}


def version_state(expected: str, snapshot: FileSnapshot | None) -> str:
    if snapshot is None:
        return "unavailable"
    if not expected:
        return "current"
    if not snapshot["revision"]:
        return "unverified"
    return "matched" if expected == snapshot["revision"] else "changed"


def open_managed_file(root: Path, relative: str) -> BinaryIO:
    """打开属于受管目录的普通文件，以句柄核对身份，读取者负责关闭。"""
    root = root.resolve()
    path = root / relative
    if path.resolve(strict=True) != path or not path.is_relative_to(root):
        raise ValueError("文件不属于指定目录")
    first = path.stat()
    if not stat.S_ISREG(first.st_mode):
        raise ValueError("只支持普通文件")
    stream = path.open("rb")
    try:
        if path.resolve(strict=True) != path or not os.path.samestat(first, os.fstat(stream.fileno())):
            raise ValueError("文件在打开时发生变化")
    except BaseException:
        stream.close()
        raise
    return stream


def read_file_snapshot(root: Path, relative: str, *, preview: bool = False) -> FileSnapshot | None:
    """核对同一普通文件的打开句柄与路径。超过散列预算的文件保留大小与可选摘录。"""
    try:
        path = root.resolve() / relative
        with open_managed_file(root, relative) as stream:
            first = os.fstat(stream.fileno())
            digest = hashlib.sha256() if first.st_size <= _HASH_LIMIT else None
            head = stream.read(2048) if preview and path.suffix.lower() in _TEXT else b""
            if digest is not None:
                digest.update(head)
                remaining = first.st_size - len(head)
                while remaining > 0:
                    block = stream.read(min(65536, remaining))
                    if not block:
                        return None
                    digest.update(block)
                    remaining -= len(block)
            last = os.fstat(stream.fileno())
            if (not os.path.samestat(last, path.stat()) or first.st_size != last.st_size
                    or first.st_mtime_ns != last.st_mtime_ns or first.st_ctime_ns != last.st_ctime_ns
                    or path.resolve(strict=True) != path):
                return None
        return {"size": first.st_size, "revision": digest.hexdigest() if digest is not None else "",
                "excerpt": head.decode("utf-8", errors="replace")[:500] if b"\x00" not in head else ""}
    except (OSError, RuntimeError, ValueError):
        return None
