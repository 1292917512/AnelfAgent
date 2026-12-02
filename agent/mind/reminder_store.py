"""持久化提醒的文件事务。锁与读改写在同一个工作线程内完成。"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from core.file_utils import atomic_write_text, file_write_lock

Reminder = dict[str, Any]


def load(path: Path) -> list[Reminder]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    rows = data.get("reminders") if isinstance(data, dict) else None
    if not isinstance(rows, list) or not all(
        isinstance(row, dict) and isinstance(row.get("id"), str)
        and isinstance(row.get("run_at_ts"), (float, int)) for row in rows
    ):
        raise ValueError("提醒文件格式无效")
    if len({row["id"] for row in rows}) != len(rows):
        raise ValueError("提醒文件含重复 ID")
    return rows


def _save(path: Path, rows: list[Reminder]) -> None:
    atomic_write_text(path, json.dumps({"reminders": rows}, ensure_ascii=False, indent=2))


def append(path: Path, reminder: Reminder) -> None:
    with file_write_lock(path):
        rows = load(path)
        if any(row["id"] == reminder["id"] for row in rows):
            raise ValueError("提醒 ID 已存在")
        rows.append(reminder)
        _save(path, rows)


def take(path: Path, matches: Callable[[Reminder], bool]) -> list[Reminder]:
    """原子移出匹配项，成功提交后才将这些提醒交给调用方。"""
    with file_write_lock(path):
        taken: list[Reminder] = []
        kept: list[Reminder] = []
        for row in load(path):
            (taken if matches(row) else kept).append(row)
        if taken:
            _save(path, kept)
        return taken
