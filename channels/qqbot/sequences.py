"""QQ 群聊和单聊被动回复的分段序号。每次提交只分配一次，失败时不回收已占用的编号。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

from channels._shared.state import channel_data_dir

PASSIVE_WINDOW = 3600
_WRITE_TIMEOUT = 5.0
_writer = threading.Lock()


def _digest(value: object) -> bytes:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).digest()


@contextmanager
def _reservation_transaction(path: Path) -> Iterator[sqlite3.Connection]:
    """同进程先排队再打开序号库，跨进程仍由 SQLite 仲裁。两次等锁共用一个时间预算。"""
    deadline = time.monotonic() + _WRITE_TIMEOUT
    if not _writer.acquire(timeout=_WRITE_TIMEOUT):
        raise sqlite3.OperationalError("QQ 消息序号库写入繁忙，未能及时预留序号")
    try:
        remaining = max(0.0, deadline - time.monotonic())
        with closing(sqlite3.connect(path, timeout=remaining)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db
    finally:
        _writer.release()


def reserve_sequences(app_id: str, address: str, anchor: str, submission_id: str,
                      parts: list[tuple[str, str, list[dict[str, Any]]]]) -> int:
    """工作线程中按账号、消息来源和投递标识原子预留一段序号，返回首号。"""
    source = _digest((app_id, address, anchor))
    fingerprint = _digest(parts)
    count = sum(len(bodies) for _, _, bodies in parts)
    if not count:
        raise ValueError("没有可发送的 QQ 消息段")
    path = Path(channel_data_dir("qqbot")) / "sequences.sqlite3"
    with _reservation_transaction(path) as db:
        db.execute("CREATE TABLE IF NOT EXISTS reservations ("
                   "source BLOB NOT NULL, submission TEXT NOT NULL, fingerprint BLOB NOT NULL, "
                   "last_seq INTEGER NOT NULL, expires INTEGER NOT NULL, "
                   "PRIMARY KEY(source, submission)) WITHOUT ROWID")
        db.execute("CREATE INDEX IF NOT EXISTS reservations_expiry ON reservations(expires)")
        now = int(time.time())
        db.execute("DELETE FROM reservations WHERE expires < ?", (now,))
        previous = db.execute("SELECT fingerprint, last_seq FROM reservations WHERE source=? AND submission=?",
                              (source, submission_id)).fetchone()
        if previous:
            if previous[0] != fingerprint:
                raise ValueError("同一投递标识的 QQ 消息或分段已改变，请核对原投递结果")
            return int(previous[1]) - count + 1
        last, = db.execute("SELECT COALESCE(MAX(last_seq), 0) FROM reservations WHERE source=?", (source,)).fetchone()
        db.execute("INSERT INTO reservations VALUES (?, ?, ?, ?, ?)",
                   (source, submission_id, fingerprint, last + count, now + PASSIVE_WINDOW))
        return int(last) + 1
