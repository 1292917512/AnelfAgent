"""图谱输出失败的重试预算和恢复节奏。只影响投影消费者，不启动后台任务。"""

from __future__ import annotations

import time
from dataclasses import dataclass

from .errors import failure_class, issue_reason, retryable

_OUTPUT_REASONS = {"structure", "output_limit"}


def output_issue(message: str) -> bool:
    """包含旧队列中以 ValueError 保存的结构错误。"""
    return issue_reason(message) in _OUTPUT_REASONS


def output_attempt_limit(configured: int, *, multiple: bool) -> int:
    """单来源至多再试一次，多来源额外允许一轮缩组，均服从配置上限。"""
    return min(configured, 3 if multiple else 2)


def retry_budget(error: Exception | str, attempts: int, configured: int, *, multiple: bool) -> tuple[int, float]:
    """在线判定只读异常类型。截断的单来源在同一预算下不重发，多来源仍需隔离。"""
    if isinstance(error, Exception):
        cause = failure_class(error)
        if cause == "StructuredOutputError" or (multiple and cause == "OutputLimitError"):
            return output_attempt_limit(configured, multiple=multiple), min(300.0, 30.0 * (attempts + 1))
        if not retryable(error, multiple_sources=multiple):
            return 1, 0
    return configured, min(300.0, 2.0 ** min(attempts, 8))


def isolate_retry(attempts: int, error: str, configured: int) -> bool:
    """来源相关的最后一次发布必须独立确认，不让失败邻居耗尽整组预算。"""
    if not attempts:
        return False
    reason = issue_reason(error)
    if reason in _OUTPUT_REASONS:
        return attempts + 1 >= output_attempt_limit(configured, multiple=True)
    return reason in {"policy", "context"} and attempts + 1 >= configured


@dataclass(slots=True)
class OutputRecovery:
    """输出异常与模型限流在发布边界收敛。恢复先试一条，新模型只接管切换前的输出错误。"""

    previous: frozenset[tuple[str, int]] = frozenset()
    blocked_until: float = 0
    recovery_before_ns: int = 0
    confirmed: bool = False

    @property
    def remaining(self) -> float:
        return max(0.0, self.blocked_until - time.monotonic())

    @property
    def probing(self) -> bool:
        return bool(self.blocked_until)

    @property
    def needs_sample(self) -> bool:
        """一次失败后先用单来源确认，避免下一整批立即消耗同样的预算。"""
        return self.probing or bool(self.previous) or bool(self.recovery_before_ns and not self.confirmed)

    def changed(self) -> None:
        self.succeeded()
        self.recovery_before_ns = time.time_ns()
        self.confirmed = False

    def succeeded(self) -> None:
        self.previous = frozenset()
        self.blocked_until = 0
        self.confirmed = True

    def deferred(self, resume_at: float) -> None:
        """只有完整发布才能确认恢复，防止前几次请求成功、末尾受限的批次反复从头抽取。"""
        # 回滚、回收工作进程和复核旧快照的耗时也算在本次等待内。
        minimum = time.monotonic() + 300.0 if self.probing else 0.0
        self.blocked_until = max(minimum, resume_at)

    def failed(self, error: Exception, sources: frozenset[tuple[str, int]]) -> None:
        self.recovery_before_ns = 0
        if failure_class(error) not in {"StructuredOutputError", "OutputLimitError"}:
            return
        if self.probing or (self.previous and self.previous.isdisjoint(sources)):
            self.blocked_until = time.monotonic() + (1800 if self.probing else 300)
        self.previous = sources
