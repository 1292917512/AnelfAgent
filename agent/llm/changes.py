"""模型配置或可用性变化通知。只发送失效信号，不包含模型列表、账号身份或配置值。"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager

_lock = threading.Lock()
_listeners: set[tuple[asyncio.AbstractEventLoop, Callable[[], None]]] = set()


@contextmanager
def watch_model_changes(callback: Callable[[], None]) -> Iterator[None]:
    """将同步工具线程的更新合并后交回订阅者事件循环。"""
    loop = asyncio.get_running_loop()
    timer: asyncio.TimerHandle | None = None
    closed = False

    def flush() -> None:
        nonlocal timer
        timer = None
        if not closed:
            callback()

    def schedule() -> None:
        nonlocal timer
        if not closed and timer is None:
            timer = loop.call_later(0.1, flush)

    entry = (loop, schedule)
    with _lock:
        _listeners.add(entry)
    try:
        yield
    finally:
        with _lock:
            _listeners.discard(entry)
        closed = True
        if timer:
            timer.cancel()


def models_changed() -> None:
    with _lock:
        listeners = tuple(_listeners)
    for loop, schedule in listeners:
        try:
            loop.call_soon_threadsafe(schedule)
        except RuntimeError:
            # 宿主事件循环可能已退出，不能影响配置写入和授权清理。
            continue
