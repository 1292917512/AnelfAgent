"""工作区文件树与搜索共用的文件类型、可见目录和读取上限。"""

from __future__ import annotations

import heapq
import os
import stat
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MAX_READ_BYTES = 512 * 1024
SKIP_DIRS = {"__pycache__", ".git", "node_modules", ".venv", "venv", "dist", "build"}
_SEARCHABLE_EXTS = {
    ".py", ".js", ".ts", ".tsx", ".jsx", ".json", ".md", ".txt", ".yaml", ".yml",
    ".toml", ".cfg", ".ini", ".html", ".css", ".xml", ".sh", ".sql", ".csv",
}
_TEXT_EXTS = _SEARCHABLE_EXTS | {
    ".log", ".env", ".gitignore", ".dockerfile", ".conf", ".prompt",
}


def _visible_entries(folder: str) -> Iterator[tuple[bool, os.DirEntry[str]]]:
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                if entry.name.startswith("."):
                    continue
                try:
                    directory = entry.is_dir()
                    if directory and entry.name in SKIP_DIRS:
                        continue
                    if directory or entry.is_file():
                        yield directory, entry
                except OSError:
                    continue
    except OSError:
        return


@dataclass(slots=True)
class DirectoryTree:
    """每次请求独立计数。直接子级只受单层上限约束，预取子树共享剩余配额。"""

    remaining: int
    per_directory: int
    truncated: bool = False

    def read(self, folder: str, relative: str, depth: int, *, top_level: bool = True) -> list[dict[str, Any]]:
        entries = sorted(_visible_entries(folder), key=lambda e: (not e[0], e[1].name.lower(), e[1].name))
        prefix = f"{relative}/" if relative else ""
        nodes: list[dict[str, Any]] = []
        for directory, entry in entries:
            if len(nodes) >= self.per_directory or (not top_level and self.remaining <= 0):
                self.truncated = True
                break
            try:
                info = entry.stat()
            except OSError:
                continue
            if not top_level:
                self.remaining -= 1
            path = prefix + entry.name
            node: dict[str, Any] = {
                "name": entry.name, "path": path, "type": "dir" if directory else "file",
                "modified": int(info.st_mtime),
            }
            if not directory:
                node.update(size=info.st_size, binary=is_binary(entry.path))
            elif depth > 0 and self.remaining > 0:
                children = self.read(entry.path, path, depth - 1, top_level=False)
                node["has_children"] = bool(children)
                if children:
                    node["children"] = children
            else:
                node["has_children"] = next(_visible_entries(entry.path), None) is not None
                if depth > 0 and node["has_children"]:
                    self.truncated = True
            nodes.append(node)
        return nodes


def _files(base: str) -> Iterator[tuple[str, os.DirEntry[str]]]:
    """稳定遍历可检索文件，目录链接不递归，文件链接只读取根内目标。"""
    pending = [(base, "")]
    while pending:
        folder, prefix = pending.pop()
        entries = sorted(_visible_entries(folder), key=lambda e: e[1].name)
        children = []
        for directory, entry in entries:
            rel = prefix + entry.name
            try:
                if directory:
                    if entry.is_symlink():
                        continue
                    if sys.platform == "win32":
                        if entry.stat(follow_symlinks=False).st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT:
                            continue
                    children.append((entry.path, rel + "/"))
                elif not entry.is_symlink() or Path(entry.path).resolve().is_relative_to(Path(base).resolve()):
                    yield rel, entry
            except OSError:
                continue
        pending.extend(reversed(children))


def _name_hits(base: str, term: str) -> Iterator[tuple[int, int, str, str, str]]:
    needle = term.casefold()
    by_path = "/" in term
    for rel, entry in _files(base):
        target = rel if by_path else entry.name
        folded = target.casefold()
        if needle not in folded:
            continue
        if target == term:
            rank = 0
        elif folded == needle:
            rank = 1
        elif os.path.splitext(folded)[0] == needle:
            rank = 2
        elif folded.startswith(needle):
            rank = 3
        else:
            rank = 4
        yield rank, rel.count("/"), rel.casefold(), rel, entry.name


def search_files(base: str, query: str, limit: int) -> list[dict[str, str]]:
    """文件名和显式相对路径优先，只在名额不足时读取正文，不缓存工作区快照。"""
    term = query.replace("\\", "/").removeprefix("./")
    if not query.strip() or limit <= 0:
        return []
    names = heapq.nsmallest(limit, _name_hits(base, term)) if term else []
    hits = [{"path": rel, "name": name, "match": "name"} for _, _, _, rel, name in names]
    if len(hits) == limit:
        return hits

    matched = {hit["path"] for hit in hits}
    needle = query.lower()
    for rel, entry in _files(base):
        if rel in matched or os.path.splitext(entry.name)[1].lower() not in _SEARCHABLE_EXTS:
            continue
        try:
            if entry.stat().st_size > MAX_READ_BYTES:
                continue
            text = Path(entry.path).read_text("utf-8", errors="ignore")
        except OSError:
            continue
        index = text.lower().find(needle)
        if index >= 0:
            snippet = text[max(0, index - 40):index + len(query) + 60].replace("\n", " ")
            hits.append({"path": rel, "name": entry.name, "match": "content", "snippet": snippet})
            if len(hits) == limit:
                break
    return hits


def is_binary(path: str) -> bool:
    """通过扩展名与内容采样判断是否为二进制文件。"""
    ext = Path(path).suffix.lower()
    if ext in _TEXT_EXTS:
        return False
    try:
        with open(path, "rb") as f:
            chunk = f.read(1024)
        return b"\x00" in chunk
    except OSError:
        return True
