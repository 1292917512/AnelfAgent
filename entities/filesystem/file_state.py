"""按会话记录文件正文与已展示字符范围，提供完整读取和内容冲突检查。

同一正文的分页读取合并覆盖范围；内容变化后重新累计。写入者传入本次实际
读到的规范化正文进行比较，不依赖 mtime，也不把 Shell 操作视为读取凭据。
缓存只持有写入基线和现场恢复索引，不决定模型是否仍能看到旧工具结果。

模型在压缩后看到最近操作位置的当前片段，位置发生变化时看到重读提示。
Token 仅使用调用方分配的文件恢复预算，局部读取不扩展为整份文件的开头。
缓存只在工具链尾部恢复片段，不修改稳定前缀，也不把自动恢复计为主动阅读。
"""

from __future__ import annotations

import os
import threading
from collections import OrderedDict
from dataclasses import dataclass
from functools import cached_property

from entities._sdk import get_current_scope

from .edit_utils import first_change
from .text_reader import BinaryContent, encoding_argument, read_fragment

MAX_ENTRIES = 100
MAX_CACHE_BYTES = 25 * 1024 * 1024
READ_REQUIRED = "文件尚未读取过。请先用 read_file 完整读取；Shell 读取或创建不会建立读取基线。"


@dataclass(frozen=True)
class FileState:
    """规范化正文与零起点、右端不含的字符范围；相邻区间合并。"""

    content: str
    read_ranges: tuple[tuple[int, int], ...]
    encoding: str = "utf-8"
    focus: int = 0

    @property
    def is_complete(self) -> bool:
        return self.read_ranges == ((0, len(self.content)),)

    def preview_range(self, limit: int) -> tuple[int, int]:
        """选取最近位置所在的连续已读区间，靠近区间末尾时向前补齐。"""
        left, right = next(
            (span for span in self.read_ranges if span[0] <= self.focus <= span[1]),
            self.read_ranges[-1],
        )
        start = max(left, min(self.focus, right - limit))
        return start, min(right, start + limit)

    @cached_property
    def lines(self) -> int:
        return self.content.count("\n") + 1

    @cached_property
    def utf8_bytes(self) -> int:
        """缓存容量按 UTF-8 计费，避免为大文件额外分配一份完整字节串。"""
        if self.content.isascii():
            return len(self.content)
        block = 128 * 1024
        return sum(len(self.content[i:i + block].encode("utf-8")) for i in range(0, len(self.content), block))


class FileStateCache:
    """线程安全的 LRU 读取基线，键为规范化绝对路径。"""

    def __init__(self, max_entries: int = MAX_ENTRIES, max_bytes: int = MAX_CACHE_BYTES) -> None:
        self._max_entries = max_entries
        self._max_bytes = max_bytes
        self._items: OrderedDict[str, FileState] = OrderedDict()
        self._total_bytes = 0
        self._lock = threading.RLock()

    @staticmethod
    def _key(path: str) -> str:
        return os.path.normcase(os.path.normpath(path))

    def get(self, path: str) -> FileState | None:
        with self._lock:
            key = self._key(path)
            state = self._items.get(key)
            if state is not None:
                self._items.move_to_end(key)
            return state

    def set(self, path: str, state: FileState) -> None:
        with self._lock:
            key = self._key(path)
            old = self._items.pop(key, None)
            if old is not None and old.content is state.content:
                self._items[key] = state
                return
            if old is not None:
                self._total_bytes -= old.utf8_bytes
            if len(state.content) > self._max_bytes or state.utf8_bytes > self._max_bytes:
                return
            self._items[key] = state
            self._total_bytes += state.utf8_bytes
            while self._items and (
                len(self._items) > self._max_entries or self._total_bytes > self._max_bytes
            ):
                _, evicted = self._items.popitem(last=False)
                self._total_bytes -= evicted.utf8_bytes

    def record_read(
        self, path: str, content: str, read_ranges: tuple[tuple[int, int], ...], *, encoding: str = "utf-8",
    ) -> None:
        """原子合并同一正文的实际展示范围，内容变化时丢弃旧范围。"""
        if not read_ranges:
            return
        if any(not 0 <= start <= end <= len(content) for start, end in read_ranges):
            raise ValueError("读取范围超出文件正文")
        read_ranges = tuple((start, end) for start, end in read_ranges if start < end or not content)
        if not read_ranges:
            return
        with self._lock:
            previous = self.get(path)
            ranges: tuple[tuple[int, int], ...] = ()
            if previous is not None and previous.content == content:
                content = previous.content
                ranges = previous.read_ranges
            merged: list[tuple[int, int]] = []
            for start, end in sorted((*ranges, *read_ranges)):
                if merged and start <= merged[-1][1]:
                    merged[-1] = (merged[-1][0], max(merged[-1][1], end))
                else:
                    merged.append((start, end))
            focus = read_ranges[-1][0]
            if (tuple(merged) != ranges or previous is None
                    or previous.encoding != encoding or previous.focus != focus):
                self.set(path, FileState(content, tuple(merged), encoding, focus))

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self._total_bytes = 0

    def recent_entries(self, n: int) -> list[tuple[str, FileState]]:
        """最近使用的 n 条（新→旧），供压缩后现场恢复使用。"""
        with self._lock:
            return list(reversed(list(self._items.items())[-n:]))


_caches: dict[str, FileStateCache] = {}
_caches_lock = threading.Lock()


def get_cache(scope: str = "") -> FileStateCache:
    """获取指定（或当前）scope 的文件状态缓存。"""
    scope = scope or get_current_scope()
    with _caches_lock:
        cache = _caches.get(scope)
        if cache is None:
            cache = FileStateCache()
            _caches[scope] = cache
        return cache


def clear_scope(scope: str) -> None:
    """清除指定会话的读取基线。"""
    with _caches_lock:
        cache = _caches.pop(scope, None)
    if cache is not None:
        cache.clear()


def _existing_cache(scope: str) -> FileStateCache | None:
    scope = scope or get_current_scope()
    with _caches_lock:
        return _caches.get(scope)


def previous_read(path: str, scope: str = "") -> FileState | None:
    """读取已展示的正文基线，未展示的候选不创建新的缓存。"""
    cache = _existing_cache(scope)
    return cache.get(path) if cache is not None else None


def recent_previews(scope: str, *, max_files: int, max_chars: int) -> list[str]:
    """重读最近操作处。片段仅在原坐标仍能对上时恢复，完整小文件直接呈现当前版本。"""
    cache = _existing_cache(scope)
    if cache is None or max_files <= 0 or max_chars <= 0:
        return []
    blocks: list[str] = []
    for path, state in cache.recent_entries(max_files):
        if not state.read_ranges:
            continue
        whole = state.is_complete and len(state.content) <= max_chars
        start, stop = (0, max_chars + 1) if whole else state.preview_range(max_chars)
        encoding = encoding_argument(state.encoding)
        header = f"### {os.path.basename(path)} ({path})"
        try:
            current = read_fragment(path, state.encoding, start, stop)
        except OSError:
            continue
        except (UnicodeError, BinaryContent):
            blocks.append(f"{header}\n无法按上次的编码核实内容，请用 read_file 检查。")
            continue
        changed = current != state.content[start:stop]
        if not whole and changed:
            blocks.append(f'{header}\n上次片段已变化，请用 read_file(offset_unit="char", offset={start + 1}{encoding}) 核对。')
            continue
        header += encoding
        if not whole or len(current) > max_chars:
            current = current[:max_chars]
            header += f" 第 {start + 1}–{start + len(current)} 字符"
        if changed:
            header += "（文件已变化，编辑前需重读）"
        blocks.append(f"{header}\n```\n{current}\n```")
    return blocks


def record_read(
    path: str, content: str, *, read_ranges: tuple[tuple[int, int], ...], scope: str = "", encoding: str = "utf-8",
) -> None:
    """登记实际展示的字符范围，行窗口与字符窗口共用同一覆盖记录。"""
    get_cache(scope).record_read(path, content, read_ranges, encoding=encoding)


def record_write(path: str, content: str, scope: str = "", *, encoding: str = "utf-8") -> None:
    """写入成功后刷新完整基线，后续编辑无需重新读取。"""
    content = content.replace("\r\n", "\n")
    cache = get_cache(scope)
    previous = cache.get(path)
    focus = first_change(previous.content, content) if previous is not None else 0
    cache.set(path, FileState(content, ((0, len(content)),), encoding, focus))


def check_writable(path: str, content: str, scope: str = "") -> tuple[bool, str]:
    """校验写入者实际读到的正文与完整读取基线一致。"""
    state = previous_read(path, scope)
    if state is None:
        return False, READ_REQUIRED
    if state.content != content:
        return False, (
            "文件在读取后已被修改（包括通过 Shell 修改）。"
            "请用 read_file 重新完整读取当前内容，再根据最新内容修改。"
        )
    if not state.is_complete:
        next_char = 0
        gap_end = len(content)
        for start, end in state.read_ranges:
            if start > next_char:
                gap_end = start
                break
            next_char = end
        return False, (
            f'文件只被部分读取过。下一段缺读第 {next_char + 1}–{gap_end} 字符（共 {gap_end - next_char} 字符）。'
            f'从 read_file(offset_unit="char", offset={next_char + 1}{encoding_argument(state.encoding)}) '
            "接续；已展示范围会累计。"
            "可按缺口和本轮输出预算调大 limit，若回执被截断则缩小窗口。"
        )
    return True, ""
