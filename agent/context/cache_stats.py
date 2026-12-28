"""供应商侧 prompt 缓存用量追踪器。

记录最近若干次 LLM 调用的真实缓存命中/写入 tokens（内存环形缓冲），
供上下文快照、状态 API 展示真实缓存命中率。

模型可见：仅供状态 API 和快照读取，不注入上下文。
Token 影响：零增量。
缓存影响：按请求变化分组核对加权读占比，不记录工具名、参数值或消息。
"""

from __future__ import annotations

import time
from collections import defaultdict, deque
from statistics import median
from typing import Any, Deque, Dict, Optional

from agent.llm.types import UsageInfo

_MAX_RECORDS = 100


def cache_usage_record(usage: UsageInfo, *, kind: str, model: str) -> Dict[str, Any]:
    """将一次响应的用量转换为统一观测口径，不查询其他调用。"""
    return {
        "ts": time.time(),
        "kind": kind,
        "model": model,
        "unobservable": not usage.cache_observable or usage.total_input_tokens <= 0,
        "prompt_tokens": usage.prompt_tokens,
        "total_input_tokens": usage.total_input_tokens,
        "cache_read_input_tokens": usage.cache_read_input_tokens,
        "cache_creation_input_tokens": usage.cache_creation_input_tokens,
        "cache_hit_rate": round(usage.cache_hit_rate, 4),
    }


class CacheUsageTracker:
    """最近 LLM 调用缓存用量的环形缓冲（全局单例）。

    按用途分桶（kind）：主对话（reply）与辅助调用（reflect 评审/心跳分析等）
    分开统计，支持同时核对短调用频次、长请求的未缓存输入量及首个输出耗时。
    """

    def __init__(self) -> None:
        self._records: Deque[Dict[str, Any]] = deque(maxlen=_MAX_RECORDS)
        self._replies: Deque[Dict[str, Any]] = deque(maxlen=_MAX_RECORDS)
        # 未返回 usage 的调用次数（区分"供应商不返 usage"与"返了但无缓存数据"）
        self.no_usage_count: int = 0

    def _append(self, sample: dict[str, Any]) -> None:
        """共享记录，独立淘汰，密集辅助调用不会挤掉对话窗口。"""
        self._records.append(sample)
        if sample["kind"] == "reply":
            self._replies.append(sample)

    def record(
        self, usage: UsageInfo, *, kind: str = "reply", model: str = "",
        protocol: str = "", phase: str = "", ttft_ms: float | None = None, request_change: str = "",
    ) -> None:
        """一次逻辑调用只记录最终响应，协议取实际发出的最后一次请求。"""
        sample = cache_usage_record(usage, kind=kind, model=model)
        sample.update(protocol=protocol, phase=phase, ttft_ms=ttft_ms, request_change=request_change)
        self._append(sample)

    def record_missing(
        self, *, kind: str = "reply", model: str = "", protocol: str = "", phase: str = "",
        ttft_ms: float | None = None, request_change: str = "",
    ) -> None:
        """缺用量计入窗口覆盖情况，不参与命中率计算。"""
        self.no_usage_count += 1
        self._append({
            "kind": kind, "model": model, "protocol": protocol, "phase": phase, "missing": True, "ttft_ms": ttft_ms,
            "request_change": request_change,
        })

    def last(self, *, kind: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """最近一次调用未返回用量时，不借用上一次数据。"""
        for record in reversed(self._replies if kind == "reply" else self._records):
            if kind is None or record["kind"] == kind:
                return None if record.get("missing") else record
        return None

    @staticmethod
    def _aggregate(records: list[dict[str, Any]]) -> dict[str, Any]:
        available = [r for r in records if not r.get("missing")]
        measured = [r for r in available if not r["unobservable"]]
        total_input = sum(r["total_input_tokens"] for r in measured)
        total_read = sum(r["cache_read_input_tokens"] for r in measured)
        timings = [r["ttft_ms"] for r in records if r["ttft_ms"] is not None]
        return {
            "sample_count": len(available),
            "observable_count": len(measured),
            "unobservable_count": len(available) - len(measured),
            "missing_usage_count": len(records) - len(available),
            "avg_cache_hit_rate": round(sum(r["cache_hit_rate"] for r in measured) / len(measured), 4) if measured else 0.0,
            "weighted_cache_hit_rate": round(total_read / total_input, 4) if total_input else None,
            "total_input_tokens": total_input,
            "uncached_input_tokens": total_input - total_read,
            "total_prompt_tokens": sum(r["prompt_tokens"] for r in measured),
            "total_cache_read_tokens": total_read,
            "total_cache_creation_tokens": sum(r["cache_creation_input_tokens"] for r in measured),
            "median_ttft_ms": round(median(timings), 1) if timings else None,
        }

    def summary(
        self, window: int = 20, *, kind: str | None = None, grouped: bool = False,
    ) -> dict[str, Any]:
        """按用途筛选后截取最近窗口。分组仅按需构建，避免在每个快照中重复。"""
        source = self._replies if kind == "reply" else self._records
        records = [r for r in source if kind is None or r["kind"] == kind]
        records = records[-window:] if window > 0 else []
        result = self._aggregate(records)
        result["no_usage_count"] = self.no_usage_count
        if grouped:
            keys = ("kind", "phase", "model", "protocol", "request_change")
            groups: dict[tuple[str, ...], list[dict[str, Any]]] = defaultdict(list)
            for record in records:
                groups[tuple(record[key] for key in keys)].append(record)
            result["groups"] = [
                {**dict(zip(keys, group, strict=True)), **self._aggregate(samples)}
                for group, samples in groups.items()
            ]
            if kind is None:
                result["reply"] = self.summary(window, kind="reply", grouped=True)
        return result


# 全局单例
cache_usage_tracker = CacheUsageTracker()
