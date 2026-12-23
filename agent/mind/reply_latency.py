"""从收到来信的累计时间点计算同一轮内的耗时，保留有限的数值样本。

模型可见：查询执行诊断时附带指定会话近期的阶段耗时及样本数。
Token 影响：仅诊断工具返回约数百 token，不触发模型调用。
缓存影响：诊断不写入模型前缀、召回内容或对话历史。
"""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Mapping
from typing import Any

MAX_TIMED_REPLIES = 100
_PHASES = (
    ("ingress", "", "queued"),
    ("queue", "queued", "started"),
    ("before_recall", "started", "recall"),
    ("recall", "recall", "recalled"),
    ("preparation", "recalled", "model"),
    ("first_output", "model", "first_output"),
    ("after_output", "first_output", "delivered"),
    ("delivery", "", "delivered"),
)


def _distribution(samples: list[int]) -> dict[str, int]:
    samples.sort()
    count = len(samples)
    middle = (samples[(count - 1) // 2] + samples[count // 2]) / 2
    result = {"count": count, "p50": round(middle), "max": samples[-1]}
    if count >= 20:
        result["p95"] = samples[count - 1 - count // 20]
    return result


class ReplyLatency:
    """只计入已有时间记录且结束的会话轮次，后台任务不能挤掉这些样本。"""

    def __init__(self) -> None:
        self._window: deque[tuple[str, dict[str, int]]] = deque(maxlen=MAX_TIMED_REPLIES)

    def clear(self) -> None:
        self._window.clear()

    def record(self, scope: str, offsets: Mapping[str, int]) -> None:
        if "started" not in offsets:
            return
        phases: dict[str, int] = {}
        for name, start, end in _PHASES:
            left = offsets.get(start) if start else 0
            right = offsets.get(end)
            if left is not None and right is not None and 0 <= left <= right:
                phases[name] = right - left
        self._window.append((scope, phases))

    def snapshot(self, scope: str) -> dict[str, Any] | None:
        """先按会话过滤再计算分位数，缺失的时间点不参与该阶段统计。"""
        values: dict[str, list[int]] = defaultdict(list)
        turns = 0
        for target, phases in self._window:
            if scope and target != scope:
                continue
            turns += 1
            for key, ms in phases.items():
                values[key].append(ms)
        if not turns:
            return None
        return {
            "capacity": MAX_TIMED_REPLIES, "turns": turns,
            "phases": {key: _distribution(values[key]) for key, _, _ in _PHASES if key in values},
        }
