"""工作区步骤保留与流式正文投影，仅供展示，模型输入、token 和缓存前缀不变。"""

from __future__ import annotations

import time
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any

from core.activity import ACTIVITY_TEXT_LIMIT
from core.sanitizer import sanitize_text

MAX_ENTRIES = 120
MAX_RUN_TEXT = 256_000


def text_size(value: Any) -> int:
    """计算记录持有的文本量，不创建序列化副本。"""
    if isinstance(value, str):
        return len(value)
    if isinstance(value, dict):
        return sum(text_size(item) for item in value.values())
    if isinstance(value, list):
        return sum(text_size(item) for item in value)
    return 0


@dataclass(slots=True)
class _TextTail:
    """每轮仅暂存当前连续片段，原文不进入可发布的步骤字典。"""

    entry: dict[str, Any]
    raw: str = field(default="", repr=False)
    pending: bool = False
    allowance: int = 0
    published_prefix: list[dict[str, Any]] | None = field(default=None, repr=False)

    def extend(self, delta: str) -> None:
        # 多保留一个窗口作脱敏上下文，避免截断位置落在凭据中间。
        limit = 2 * ACTIVITY_TEXT_LIMIT
        self.raw = (self.raw + delta[-limit:])[-limit:]
        self.pending = True

    def render(self) -> None:
        if not self.pending:
            return
        self.entry["content"] = sanitize_text(self.raw)[-ACTIVITY_TEXT_LIMIT:]
        self.entry["truncated"] = len(self.raw) > ACTIVITY_TEXT_LIMIT
        self.pending = False


class ActivityEntries:
    """对外读取前合并当前片段，结构变化或文字越界时才重算整轮文本量。"""

    def __init__(self) -> None:
        self._tails: dict[str, _TextTail] = {}

    def discard(self, run_id: str) -> None:
        self._tails.pop(run_id, None)

    def finish(self, run_id: str) -> None:
        if tail := self._tails.pop(run_id, None):
            tail.render()

    def append(self, run: dict[str, Any], entry: dict[str, Any]) -> None:
        self.finish(run["id"])
        run["entry_count"] += 1
        entry.setdefault("id", f'{run["id"]}:{run["entry_count"]}')
        entry.setdefault("ts", time.time())
        entry.setdefault("generation", run["generation"])
        run["entries"].append(entry)

    def extend(self, run: dict[str, Any], kind: str, delta: str) -> None:
        tail = self._tails.get(run["id"])
        if tail is None or tail.entry["kind"] != kind:
            entry = {"kind": kind, "content": "", "truncated": False}
            self.append(run, entry)
            tail = _TextTail(entry)
            self._tails[run["id"]] = tail
            self._trim(run, tail)
        tail.extend(delta)

    def prepare(self, run: dict[str, Any], *, changed: bool = False) -> None:
        tail = self._tails.get(run["id"])
        if tail is not None:
            tail.render()
            if run["status"] != "running":
                self.discard(run["id"])
                tail = None
        if changed or (tail is not None and len(tail.entry["content"]) > tail.allowance):
            self._trim(run, tail)

    def frame(self, run: dict[str, Any]) -> dict[str, Any]:
        """广播订阅者只读。相邻正文帧共享已脱离运行态的历史，公开查询仍返回独立副本。"""
        self.prepare(run)
        tail = self._tails.get(run["id"])
        if tail is None:
            return deepcopy(run)
        if tail.published_prefix is None:
            tail.published_prefix = deepcopy(run["entries"][:-1])
        frame = deepcopy({key: value for key, value in run.items() if key != "entries"})
        frame["entries"] = [*tail.published_prefix, tail.entry.copy()]
        return frame

    def _trim(self, run: dict[str, Any], tail: _TextTail | None) -> None:
        entries = run["entries"]
        size = text_size(entries)
        while len(entries) > MAX_ENTRIES or (size > MAX_RUN_TEXT and len(entries) > 1):
            index = next((i for i, entry in enumerate(entries) if entry.get("status") not in {"running", "queued"}), 0)
            size -= text_size(entries.pop(index))
            run["truncated"] = True
        if tail is not None:
            if entries and entries[-1] is tail.entry:
                tail.allowance = MAX_RUN_TEXT - size + len(tail.entry["content"])
                tail.published_prefix = None
            else:
                self.discard(run["id"])
