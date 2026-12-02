"""主事件循环停顿取证。观察线程只检查回调能否执行，正常的长异步操作不会触发。"""

from __future__ import annotations

import asyncio
import faulthandler
import os
import sys
import threading


class LoopMonitor:
    """一次只投递一个探针，每次连续停顿只向进程标准错误输出一份全线程栈。"""

    def __init__(self, *, timeout: float = 30.0, interval: float = 2.0) -> None:
        self._timeout = timeout
        self._interval = interval
        self._stopping = threading.Event()
        self._ack = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is None:
            loop = asyncio.get_running_loop()
            self._stopping.clear()
            self._thread = threading.Thread(target=self._watch, args=(loop,), name="event-loop-monitor", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stopping.set()
        self._ack.set()
        if self._thread is not None:
            self._thread.join(timeout=0.25)
            if not self._thread.is_alive():
                self._thread = None

    def _watch(self, loop: asyncio.AbstractEventLoop) -> None:
        while not self._stopping.wait(self._interval):
            self._ack.clear()
            if self._stopping.is_set():
                return
            try:
                loop.call_soon_threadsafe(self._ack.set)
            except RuntimeError:
                return  # 循环已经关闭
            if not self._ack.wait(self._timeout) and not self._stopping.is_set():
                try:
                    message = f"Event loop unresponsive for {self._timeout:g}s. Thread stacks:\n"
                    os.write(sys.stderr.fileno(), message.encode("ascii"))
                    faulthandler.dump_traceback(all_threads=True)
                except (OSError, ValueError, RuntimeError):
                    pass  # 标准错误可能已在关停时关闭
                self._ack.wait()
