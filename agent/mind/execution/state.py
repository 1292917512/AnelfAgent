"""单次思维执行的模式、共享容器与轮次状态。"""


from __future__ import annotations

import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Dict, List, Optional

from agent.channel.delivery import DeliveryStatus
from agent.context.providers import ProviderDelivery
from agent.mind.execution.result_pipeline import ToolResultPipeline
from agent.mind.execution.tool_view import ToolView

if TYPE_CHECKING:
    from agent.llm import UsageInfo
    from agent.messages import Everything
    from agent.mind.background.tasks import (
        BackgroundTaskRegistry,
    )
    from agent.mind.execution.prepared import PreparedSummary
    from agent.mind.guardrails import GuardrailController
    from agent.mind.mind import Mind
    from agent.operation_results import OperationTracker
    from agent.skills.tag_context import SkillTagContext


class ThinkMode(str, Enum):
    """思维循环模式。"""

    REPLY = "reply"
    """对话模式：处理用户消息，通过工具发送回复。"""

    REFLECT = "reflect"
    """反思模式：正文作为内部产出，显式发送遵守任务权限。"""


class RoundOutcome(str, Enum):
    """阶段函数的处理结果，驱动主循环的后续动作。"""

    PROCEED = "proceed"
    """继续本轮的后续阶段。"""

    CONTINUE = "continue"
    """本轮已处理完，进入下一轮迭代。"""

    BREAK = "break"
    """结束整个思维循环。"""


@dataclass(slots=True)
class ReplyProgress:
    """当前会话投递状态。进度播报和审核跳过不能替代未确认的答复。"""

    eligible: bool = False
    blocked: bool = False
    sent: bool = False
    status: DeliveryStatus = "pending"
    _waiting_since: float | None = None

    def observe_arrivals(self, received_ns: Iterable[int]) -> None:
        """排队和执行使用同一等待起点，插话不覆盖更早尚无反馈的来信。"""
        if first := min(received_ns, default=0):
            start = time.monotonic() - max(0, time.time_ns() - first) / 1e9
            self._waiting_since = min(self._waiting_since, start) if self._waiting_since is not None else start

    @property
    def wait_seconds(self) -> int:
        return max(0, int(time.monotonic() - self._waiting_since)) if self._waiting_since is not None else 0

    @property
    def unresolved(self) -> bool:
        return self.status in {"failed", "unknown"}

    def observe(self, status: DeliveryStatus, *, interim: bool = False) -> None:
        if status == "skipped":
            if self.status == "pending":
                self.status = status
            return
        self.blocked = True
        if status == "sent":
            self._waiting_since = None
        self.sent |= status == "sent" and not interim
        if self.status == "unknown" and status != "sent":
            return
        if interim and self.unresolved and status == "sent":
            return
        self.status = status

    def new_input(self) -> None:
        self.eligible = True
        self.sent = False
        if not self.unresolved:
            self.status = "pending"
        self.resume_work()

    def resume_work(self) -> None:
        if self.status not in {"unknown", "accepted"}:
            self.blocked = False


@dataclass
class RoundState:
    """think_loop 的回合可变状态（计数器/水位/预算，每轮更新）。"""

    prepared: PreparedSummary | None = None
    iteration: int = 0
    # 本轮上下文准备完毕时固定，动态提示、流中提前执行和最终批次共用。
    available_tool_names: frozenset[str] = frozenset()
    tool_view: ToolView = field(default_factory=ToolView)
    message_revision: int | None = None
    checked_revision_id: int = 0
    input_revised: bool = False
    timeout_recovery_pending: bool = False
    consecutive_empty_calls: int = 0
    consecutive_tool_errors: int = 0
    consecutive_security_leaks: int = 0
    consecutive_overflow_compressions: int = 0
    pending_start: int | None = None  # 尚未获得模型响应的新增消息在工具链中的起点
    reflect_text_rounds: int = 0
    delivery: ReplyProgress = field(default_factory=ReplyProgress)
    provider_delivery: ProviderDelivery = field(default_factory=ProviderDelivery)
    pending_providers: list[dict] = field(default_factory=list, repr=False)
    max_output_recoveries: int = 0
    # 上轮真实输入占用（口径归一：prompt 含/不含缓存两种记账下均为真实占用；
    # 独占口径——原生 Anthropic——下原始 prompt_tokens 不含缓存读/写，
    # 以其为锚会低估占用、压缩触发偏晚）
    last_input_tokens: int = 0
    # 仅保存本次调用可观测的缓存统计，零命中与未报告分开表示。
    last_cache_usage: UsageInfo | None = None
    # 后台任务等待：本轮回复累计预算（秒）
    wait_budget: float = 0.0
    # 新消息并入基线水位（快照内最大 ts_ns）
    last_merged_ts: int = 0
    # 新消息并入 id 水位（同 ts_ns 并列的消息靠 id 精确决胜，0 表示无 id 水位回退 ts）
    last_merged_id: int = 0
    # 实体推送并入水位（快照后到达的推送才轮内注入，之前的已随短期记忆进 base）
    push_watermark: int = 0
    observed_cross_messages: dict[tuple[str, int], None] = field(default_factory=dict)
    observed_recollection: str = ""
    # 本次会话是否被协作式中断终止
    interrupted: bool = False
    # 中止时存在"已启动未完成"的工具调用（收束元消息提示可能已部分执行）
    partial_tool_abort: bool = False
    completion_reason: str = "completed"

    def record_usage(self, usage: UsageInfo | None) -> None:
        """压缩保留最近的真实输入锚点，缓存展示只使用当前请求的统计。"""
        self.last_cache_usage = None
        if usage is not None and usage.total_input_tokens > 0:
            self.last_input_tokens = usage.total_input_tokens
            if usage.cache_observable:
                self.last_cache_usage = usage


@dataclass
class ExecutionContext:
    """think_loop 的会话级上下文：循环期间共享的服务与消息容器。

    base_messages / tool_chain / active_tools 会在压缩、工具集重建、
    新消息并入时被整体替换，故以可变字段持有。
    """

    mind: "Mind"
    mode: ThinkMode
    anything: Optional["Everything"]
    adapter_key: str
    options: Optional[Dict]
    base_messages: List[Dict]
    tool_chain: List[Dict]
    execution_steps: List[str]
    collected_text: List[str]
    active_tools: List[Dict]
    current_scope: str
    interrupts: Any
    background: Optional["BackgroundTaskRegistry"]
    wait_per_round: float
    pure_tool_mode: bool
    mode_label: str
    guardrail: "GuardrailController"
    pipeline: ToolResultPipeline
    turn_id: str
    delta_emitter: Callable[[str, bool], Awaitable[None]]
    # scope 中断唤醒事件（在途 LLM 流/工具批与之中断竞争；无中断注册表时 None）
    abort_event: Any = None
    # 主回复工具日志（REPLY 模式逐调用落账，崩溃尾部账本；其余模式 None）
    journal: Any = None
    # 结束原因输出容器（调用方传入；None = 不收集）——置于全默认字段区
    completion: Optional[Dict] = None
    operations: OperationTracker | None = None
    # 模式级禁用工具（内部任务禁外发 / leaf 禁委托）：执行侧拦截返回合成错误，
    # 不从 tools 数组移除——可见性（schema 数组全量冻结、跨调用字节一致）
    # 与权限（执行时拦截）分离，保证工具数组前缀缓存跨模式共享
    blocked_tools: frozenset = frozenset()
    # REFLECT 模式的工具选择器（mind.reflect 传入）：工具集版本变化重建
    # active_tools 时按同批选择器还原精简目录；REPLY 模式不使用
    reflect_tool_selectors: tuple[str, ...] = ()
    snapshot_tools: tuple[str, ...] | None = None
    require_output: bool = False
    summary_only: bool = False
    skill_context: SkillTagContext | None = None
    attend_conversations: bool = False
    # 每个模型在本次执行中拒绝的图片引用；新图片和切换后的模型仍可使用视觉。
    rejected_image_inputs: dict[str, set[str]] = field(default_factory=dict)

    @property
    def snapshot_only(self) -> bool:
        """定界反思只消费传入快照和自身执行结果，空工具目录仍按快照运行。"""
        return self.mode is ThinkMode.REFLECT and self.snapshot_tools is not None
