"""每个订阅者独立缓冲。满载时先合并同轮增量，保留已经接收的回复和结束帧。"""

from __future__ import annotations

import asyncio
import json
from typing import Any

_CHUNK_CHARS = 4096
_TERMINALS = {"reply", "turn_end"}


def _coalesce(frames: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """只合并相邻、来源相同、思考状态相同的文字，工具帧和轮次边界不跨越。"""
    packed: list[dict[str, Any]] = []
    for item in frames:
        if item["type"] == "delta" and packed and packed[-1]["type"] == "delta":
            last = packed[-1]
            text = item.get("delta", "")
            if (len(last.get("delta", "")) + len(text) <= _CHUNK_CHARS
                    and all(last.get(k) == item.get(k) for k in ("scope", "turn_id", "reasoning"))):
                last["delta"] = last.get("delta", "") + text
                continue
        packed.append(item)
    return packed


class StreamSubscription:
    """单读者 SSE 订阅。写入路径不等待客户端，不改变其他订阅者的事件。"""

    def __init__(self, prefix: str, *, include_children: bool = True, maxsize: int = 256,
                 message_id: str = "") -> None:
        self.prefix = prefix
        self.message_id = message_id
        self.turn_id = ""
        self.submitted = False
        self.include_children = include_children and not message_id
        self.closed = False
        self.queue: asyncio.Queue[str] = asyncio.Queue(maxsize=maxsize)
        self._missing: set[str] = set()
        self._full_of_receipts = False

    def matches(self, scope: str, turn_id: str = "", message_id: str = "") -> bool:
        if self.message_id:
            if scope != self.prefix:
                return False
            if self.turn_id and turn_id:
                return self.turn_id == turn_id
            return self.message_id == message_id
        return scope == self.prefix or (self.include_children and scope.startswith(self.prefix + "#"))

    def push(self, data: str) -> bool:
        if self.closed:
            return False
        if not self.queue.full():
            self._full_of_receipts = False
            self.queue.put_nowait(data)
            return True
        incoming = json.loads(data)
        if self._full_of_receipts:
            # 没有读者腾出位置时，后续增量不能反复解码整队正文。
            self.closed = incoming["type"] in _TERMINALS
            self._record_gap(incoming)
            return False
        # 正常路径共享一次序列化的结果，仅慢订阅者在满载时压缩自己的副本。
        frames = [json.loads(self.queue.get_nowait()) for _ in range(self.queue.qsize())]
        frames.append(incoming)
        packed = _coalesce(frames)
        if len(packed) <= self.queue.maxsize:
            for item in packed:
                self.queue.put_nowait(json.dumps(item, ensure_ascii=False))
            return True

        # 无法无损压缩时一次淘汰中间进度，避免逐帧反复整理满队列。
        controls = self.queue.maxsize - sum(item["type"] in _TERMINALS for item in packed)
        self._full_of_receipts = controls == 0
        if controls < 0:
            # 所有位置已有回执，拒收新的终帧。其余回执仍应交给读者。
            self.closed = True
        for item in packed:
            kind = item["type"]
            keep = kind in _TERMINALS and not (item is incoming and self.closed)
            if kind == "turn_started" and controls > 0:
                controls -= 1
                keep = True
            if keep or (item is incoming and self.queue.empty()):
                self.queue.put_nowait(json.dumps(item, ensure_ascii=False))
            else:
                self._record_gap(item)
                if item is incoming:
                    return False
        return True

    def _record_gap(self, item: dict[str, Any]) -> None:
        kind = item["type"]
        self._missing.add("reasoning" if kind == "delta" and item.get("reasoning") else kind)

    async def receive(self) -> tuple[str, ...]:
        """读队列后再检查缺口，覆盖读者等待期间发生的满载。控制消息不挤占回执位。"""
        if self.closed and self.queue.empty():
            return ()
        data = await self.queue.get()
        if not data:
            return ()
        if not self._missing or (self.closed and not self.queue.empty()):
            return (data,)
        notice = json.dumps({"type": "resync", "scope": self.prefix, "include_children": self.include_children,
                             "reason": "stream_overflow", "reconnect": self.closed,
                             "missing": sorted(self._missing),
                             "history": "/api/sessions/history", "cursor": "after_id"})
        self._missing.clear()
        return (data, notice) if self.closed else (notice, data)

    def close(self) -> None:
        self.closed = True
        if self.queue.empty():
            self.queue.put_nowait("")
