"""单任务的日志游标。显式查询消费增量，等待只预览最近新增的片段。

模型可见：等待超时或进度提醒可附带输出字节数及脱敏末尾，查询仍可读到完整增量。
Token 影响：等待回执最多增加 320 字符摘录，没有新增输出时省略。
缓存影响：日志仅随动态工具结果返回，不改变稳定前缀。
"""

from __future__ import annotations

import asyncio
from typing import Any

from core.command_output import read_output
from core.sanitizer import sanitize_text


class TaskOutput:
    """单文件顺序读取。只有调用方收到结果时才推进游标，取消等待不丢输出。"""

    def __init__(self, path: str) -> None:
        self.path = path
        self._consumed = 0
        self._previewed = 0
        self._lock = asyncio.Lock()

    async def read(self, limit: int, *, complete: bool) -> dict[str, Any]:
        async with self._lock:
            part = await asyncio.to_thread(read_output, self.path, limit, offset=self._consumed, complete=complete)
            if part.size < self._previewed:
                self._previewed = 0
            self._consumed = part.offset
        return {
            "delta": part.text,
            "consumed_bytes": part.offset,
            "truncated": part.offset < part.size,
        }

    async def preview(self) -> dict[str, Any]:
        """等待不推进显式读取游标，也不在每次等待时反复发送同一段输出。"""
        async with self._lock:
            offset = max(self._consumed, self._previewed)
            part = await asyncio.to_thread(read_output, self.path, 320, offset=offset, tail=True)
            if part.size < self._consumed:
                self._consumed = 0
            self._previewed = part.offset
        preview = sanitize_text(part.text).strip()
        return {"output_bytes": part.size, **({"output_tail": preview} if preview else {})}
