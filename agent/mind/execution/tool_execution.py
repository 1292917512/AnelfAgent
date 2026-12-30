"""工具批次预检、并发执行、中断与结果落账。

模型看到：按调用顺序产生的工具结果，前序失败或投递未确认时立即返回回执，后续等待可在核对后单独发起。
Token 影响：流式顺序约束不新增消息，被拦截的调用增加一条有界回执。
缓存影响：按最终回执登记点名的方法，保留已有工具顺序和稳定前缀。
"""


from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, AbstractSet, Any, Dict, List, Optional, Set

from agent.context.media import tool_image_target
from agent.context.message_schema import preserve_reasoning_fields
from agent.mind.execution.background import deferred_wait
from agent.mind.execution.permission import check_tool_permission
from agent.mind.execution.responses import _strip_think_blocks
from agent.mind.execution.result_pipeline import ToolResultPipeline
from agent.mind.execution.vision import _append_multimodal_result, split_multimodal_result
from agent.mind.guardrails import canonical_tool_arguments
from agent.mind.tools.core import END_REPLY_TOOL_NAME
from agent.operation_results import OperationReceipt, OperationTracker, operation_receipt
from core.async_helper import finish_owned, wait_or_abort
from core.cancellation import ToolCancelled
from core.entity import EntityRegistry
from core.event_bus import (
    EVENT_THINKING_TOOL_END,
    EVENT_THINKING_TOOL_START,
    EVENT_TOOL_EXECUTED,
    event_bus,
)
from core.log import log
from core.observation import ExecutionObservation
from core.tool_errors import ErrorCause, error_from_exception, tool_error
from core.tool_results import extract_error_text, parse_tool_result_json, redact_tool_result

if TYPE_CHECKING:
    from agent.llm import ChatResult, ToolCall
    from agent.messages import Everything
    from agent.mind.execution.reply_journal import ReplyToolJournal
    from agent.mind.guardrails import GuardrailController
    from agent.mind.mind import Mind


_MAX_TOOL_CONCURRENCY = 10
DispatchGuard = Callable[["ToolCall"], Awaitable[str | None]]


def _same_call(first: ToolCall, other: ToolCall) -> bool:
    return first.name == other.name and (
        first.arguments == other.arguments
        or canonical_tool_arguments(first.arguments) == canonical_tool_arguments(other.arguments)
    )


@dataclass
class ToolCallBatch:
    """按首次出现顺序保留单个配对位置，标出同一模型批内身份冲突的调用。"""

    calls: list[ToolCall]
    conflicts: set[str]

    @classmethod
    def from_calls(cls, calls: list[ToolCall]) -> ToolCallBatch:
        first: dict[str, ToolCall] = {}
        conflicts: set[str] = set()
        for call in calls:
            previous = first.setdefault(call.id, call)
            if previous is not call and not _same_call(previous, call):
                conflicts.add(call.id)
        return cls(list(first.values()), conflicts)


def _concurrency_safe(name: str) -> bool:
    """注册表明确标记的工具才可并行，未注册或查询失败均按串行处理。"""
    try:
        entity = EntityRegistry.get(name)
        return bool(entity and entity.meta.get("concurrency_safe"))
    except Exception:
        return False


def _partition_tool_calls(tool_calls: List["ToolCall"]) -> list[tuple[bool, list["ToolCall"]]]:
    """按并发安全性把工具调用切分为连续批次。

    连续的并发安全调用组成并行批次，其余各自串行。
    安全判定 fail-closed：查询失败一律视为不安全。
    """
    partitions: list[tuple[bool, list[ToolCall]]] = []
    for tc in tool_calls:
        safe = _concurrency_safe(tc.name)
        if safe and partitions and partitions[-1][0]:
            partitions[-1][1].append(tc)
        else:
            partitions.append((safe, [tc]))
    return partitions


class _EarlyToolRunner:
    """流中提前执行只读工具调用：item 完成即分发，结果由工具轮按 id 回收。

    提前分发只对 concurrency_safe（只读）调用开放——写操作的顺序语义
    （投递次序、审批序）由工具批的串行路径保证。预检与工具批同源
    （模式禁用/守卫/参数泄露）；提前结果在工具批按 id 对账复用，参数
    漂移即弃用提前结果改为现场执行（协议回补片段的兜底）。
    """

    def __init__(
            self,
            mind: "Mind",
            anything: Optional["Everything"],
            iteration: int,
            *,
            available_tool_names: AbstractSet[str],
            blocked_tools: AbstractSet[str] = frozenset(),
            guardrail: Optional["GuardrailController"] = None,
    ) -> None:
        self._mind = mind
        self._anything = anything
        self._iteration = iteration
        self._available_tool_names = available_tool_names
        self._blocked_tools = blocked_tools
        self._guardrail = guardrail
        self._semaphore = asyncio.Semaphore(_MAX_TOOL_CONCURRENCY)
        self._tasks: Dict[str, asyncio.Task] = {}
        self._calls: Dict[str, "ToolCall"] = {}
        self._started: Set[str] = set()
        self._closed = False

    def submit(self, tc: "ToolCall") -> None:
        """仅提前分发有序调用前缀中的只读操作，第一个串行调用封闭入口。"""
        if self._closed:
            return
        if tc.name == END_REPLY_TOOL_NAME or not _concurrency_safe(tc.name):
            self._closed = True
            return
        if tc.id in self._tasks:
            return
        if _precheck_tool_call(tc, self._available_tool_names, self._blocked_tools, self._guardrail) is not None:
            return
        # 参数复述会话令牌的调用不提前执行：泄露轮的整批丢弃语义保持在
        # 工具批层面统一裁决
        if tc.arguments:
            from agent.security.session_token import detect_leak
            if detect_leak(tc.arguments):
                return
        self._calls[tc.id] = tc
        self._tasks[tc.id] = asyncio.create_task(self._run(tc))

    async def _run(self, tc: "ToolCall") -> str:
        async with self._semaphore:
            self._started.add(tc.id)
            return await execute_one_tool(self._mind, tc, self._iteration, self._anything)

    async def collect(self, tc: "ToolCall") -> Any:
        """工具批回收提前结果；未提前/已放弃/参数漂移返回 _EARLY_MISS。

        返回值为原始输出（str）或异常实例——异常由工具批的归因映射统一
        处理，与现场执行同一路径。
        """
        task = self._tasks.get(tc.id)
        if task is None:
            return _EARLY_MISS
        early = self._calls[tc.id]
        if not _same_call(early, tc):
            return _EARLY_MISS
        if task.cancelled():
            return _EARLY_MISS
        try:
            return await task
        except asyncio.CancelledError:
            # 等待期间本协程被取消（批次中断）：照常向上传播
            raise
        except BaseException as e:
            return e

    def abandon(self, *, cancel: bool = False) -> None:
        """关闭提交入口，轮次退出时统一回收任务。"""
        self._closed = True
        if cancel:
            for task in self._tasks.values():
                if not task.done() and not task.cancelling():
                    task.cancel()

    async def close(self) -> None:
        """等待所有已启动的只读调用结束，包括被放弃的流式结果。"""
        self.abandon(cancel=True)
        if self._tasks:
            await asyncio.gather(*self._tasks.values(), return_exceptions=True)

    def executing_ids(self) -> Set[str]:
        """已开始执行的调用 id 集（含提前分发者，中断占位语义用）。"""
        return set(self._started)

_EARLY_MISS = object()


def _precheck_tool_call(
        tc: "ToolCall",
        available_tool_names: AbstractSet[str],
        blocked_tools: Optional[AbstractSet[str]],
        guardrail: Optional["GuardrailController"],
) -> Optional[str]:
    """检查模式限制、本轮工具目录与守卫，拦截时返回错误回执。

    工具批与流中提前分发共用，保证两条路径的拦截语义一致。
    """
    if blocked_tools and tc.name in blocked_tools:
        log(f"模式禁用工具拦截: {tc.name}", "DEBUG", tag="思维")
        return tool_error(
            f"工具 {tc.name} 在当前模式（内部任务/受限角色）下不可用",
            cause=ErrorCause.PERMISSION, retryable=False,
            hint="该工具仅被限制而非必需：请改用允许的工具完成任务，勿重复调用",
        )
    if tc.name not in available_tool_names:
        return tool_error(
            f"工具 {tc.name} 在当前会话的本轮工具目录中不可用，调用未执行。",
            cause=ErrorCause.STATE, retryable=False, code="TOOL_UNAVAILABLE",
            hint="请通过本轮提供的工具查询或激活所需分组；仍不可用时报告阻塞，勿用占位 shell 命令代替。",
        )
    if guardrail is not None:
        decision = guardrail.before_call(tc.name, tc.arguments or "")
        if decision.should_block:
            from agent.mind.guardrails import synthetic_block_result
            log(f"工具守卫拦截: {tc.name} ({decision.reason})", "WARNING", tag="思维")
            return synthetic_block_result(decision)
    return None


def _aborted_tool_result(tc: "ToolCall", started: AbstractSet[str]) -> str:
    """中断占位结果：区分"未执行"与"执行中被中止（可能已部分执行）"。"""
    if tc.id in started:
        return tool_error(
            "用户中断，该调用执行中被中止（可能已部分执行）",
            cause=ErrorCause.USER_CANCEL, retryable=False,
            hint="继续前请先核对实际状态，如需重做请在下轮重新发起",
        )
    return tool_error(
        "用户中断，该调用未执行",
        cause=ErrorCause.USER_CANCEL, retryable=False,
        hint="如需继续请在下轮重新发起该调用",
    )


async def execute_tool_calls(
        mind: Mind,
        tool_chain: List[Dict],
        result: ChatResult,
        tool_calls: List[ToolCall] | ToolCallBatch,
        iteration: int,
        anything: Optional[Everything] = None,
        *,
        guardrail: Optional["GuardrailController"] = None,
        pipeline: Optional["ToolResultPipeline"] = None,
        available_tool_names: AbstractSet[str],
        blocked_tools: Optional[AbstractSet[str]] = None,
        scope: str = "",
        abort_event: Optional[asyncio.Event] = None,
        early: Optional[_EarlyToolRunner] = None,
        journal: Optional["ReplyToolJournal"] = None,
        operations: OperationTracker | None = None,
        base_messages: Optional[List[Dict]] = None,
        message_revision: int | None = None,
        switch_pending: Callable[[], bool] | None = None,
        input_revised: Callable[[], Awaitable[bool]] | None = None,
        dispatch_guard: DispatchGuard | None = None,
) -> tuple[bool, list[ToolCall]]:
    """执行工具调用并将 assistant + tool 消息追加到 tool_chain。

    返回是否存在执行中被中止的调用，以及有成功回执的调用（按原始顺序）。
    控制信号与目录发现依据原始回执判定，不受展示层截断或脱敏影响。

    并发边界（concurrency_safe 的契约）：
    - 并发段仅为 execute_one_tool（审批闸 + 工具体 + 事件/hook）——连续的
      concurrency_safe 调用经信号量限流并行，结果加工/链拼装/多模态注入
      始终在父任务按调用序串行；流中提前分发（early）受同规格信号量约束，
      且仅限只读调用。
    - 框架层共享设施为并发安全：事件总线单线程交错、ContextVar 随任务
      拷贝隔离（工具内上下文变更不串入兄弟任务）、人工审批段经闸内锁
      串行呈现；用户 hook（tool_pre/post）会随并行调用并发拉起，hook
      脚本须自身容忍并发。
    - 标注责任：内置工具由作者声明（只读才可开）；MCP 工具由服务器
      readOnlyHint 声明自动映射，写操作保持串行（fail-closed）。

    中断语义：每个批次与 scope 中断事件竞争，中断到达即取消在批任务、
    剩余调用以占位结果落链（配对铁律不破）；已完成的真实结果保留。

    保留 content 和推理字段以维持多轮思维链连续性。
    实际发送内容由工具（如 send_message）的 _record_to_context 负责写入 DB。
    结果加工（脱敏/扫描/守卫/截断）由 ToolResultPipeline 统一处理。
    blocked_tools 为模式级禁用工具：执行侧拦截返回合成错误（可见性与权限分离）。
    available_tool_names 来自发起本轮模型调用时的本地工具目录和模式限制，空集拒绝全部调用。
    journal 非空时逐调用落账（REPLY 模式的崩溃尾部账本，见 reply_journal）。
    """
    if pipeline is None:
        pipeline = ToolResultPipeline(mind.model_invoker.get_context_length(), guardrail)
    pipeline.begin_turn()
    batch_spec = tool_calls if isinstance(tool_calls, ToolCallBatch) else ToolCallBatch.from_calls(tool_calls)
    tool_calls = batch_spec.calls
    sensitive_results: set[str] = set()
    require_effect: set[str] = set()
    for name in {tc.name for tc in tool_calls}:
        entity = EntityRegistry.get(name)
        if entity is None:
            continue
        if entity.meta.get("sensitive_result") is True:
            sensitive_results.add(name)
        if entity.meta.get("require_effect") is True:
            require_effect.add(name)

    # 配对铁律：assistant 与其全部 tool 响应必须原子落链
    assistant_msg: Dict[str, Any] = {
        "role": "assistant",
        "content": _strip_think_blocks(result.content or ""),
        "tool_calls": [tc.raw for tc in tool_calls],
    }
    # 回放必须保持原始调用与推理项配对，压缩和执行核对使用解包后的真实方法。
    resolved = {
        tc.id: {"name": tc.name, "arguments": tc.arguments} for tc in tool_calls
        if (wire_name := (tc.raw.get("function") or {}).get("name")) and wire_name != tc.name
    }
    if resolved:
        assistant_msg["_source"] = {"origin": "tool_dispatch", "resolved": resolved}
    preserve_reasoning_fields(assistant_msg, result, tools_present=True)

    # 守卫执行前检查：已知必败/无进展的调用直接返回合成结果，不执行真实工具
    # 模式级禁用工具（内部任务禁外发等）同样在此拦截：schema 保留在数组中
    # 保持前缀缓存一致，执行侧统一兜底（可见性与权限分离）
    blocked_results: Dict[str, str] = {}
    ended = False
    for tc in tool_calls:
        if tc.id in batch_spec.conflicts:
            blocked_results[tc.id] = tool_error(
                "同批调用 ID 对应了不同工具或参数，无法确认操作；请使用独立 ID 重新发起。",
                cause=ErrorCause.PARAM, retryable=False, code="CONFLICTING_TOOL_CALL_ID")
            continue
        if ended:
            blocked_results[tc.id] = tool_error("end_reply 之后的调用未执行", cause=ErrorCause.USER_CANCEL, retryable=False)
            continue
        blocked = _precheck_tool_call(tc, available_tool_names, blocked_tools, guardrail)
        ended = tc.name == END_REPLY_TOOL_NAME and tc.name in available_tool_names
        if blocked is not None:
            blocked_results[tc.id] = blocked

    early_prefix = early
    deferred_inputs: set[str] = set()
    partitions = _partition_tool_calls(tool_calls)
    writes = {tc.id for parallel, batch in partitions if not parallel for tc in batch if tc.name != END_REPLY_TOOL_NAME}
    tracked_writes = writes if journal is not None else set()
    dispatch_rows: dict[str, int] = {}
    unconfirmed: set[str] = set()

    def revision_notice(tc: ToolCall) -> str:
        deferred_inputs.add(tc.id)
        return tool_error(
            "本轮有新来信或原话变更，本次操作未执行。请结合新原话和已有回执再决定。",
            cause=ErrorCause.STATE, code="INPUT_REVISED", retryable=False,
        )

    async def before_dispatch(tc: ToolCall) -> str | None:
        if input_revised is not None and await input_revised():
            return revision_notice(tc)

        async def persist() -> None:
            assert journal is not None
            dispatch_rows[tc.id] = await journal.mark_dispatched(tc.name, tc.arguments or "")

        if tc.id in tracked_writes:
            # 取消若恰逢数据库提交，先取回行号供中断结算，再向上传播。
            await finish_owned(asyncio.create_task(persist()))
        if dispatch_guard is not None:
            denied = await dispatch_guard(tc)
            if denied is not None:
                return denied
        if tc.id in tracked_writes or dispatch_guard is not None:
            if input_revised is not None and await input_revised():
                return revision_notice(tc)
        if notice := wait_notice(tc):
            return notice
        started.add(tc.id)
        return None

    needs_attention = False

    def wait_notice(tc: ToolCall) -> str | None:
        """审批和派发落账也可能跨过新输入，按决策时看到的版本复核。"""
        if tc.name != "wait_background_tasks":
            return None
        new_input = message_revision is not None and mind.pfc.message_revision != message_revision
        return deferred_wait(tc.arguments, needs_attention=needs_attention, new_input=new_input,
                             switching=switch_pending is not None and switch_pending())

    async def _run_one(tc: ToolCall) -> str:
        if tc.name in unconfirmed and tc.id not in blocked_results:
            blocked_results[tc.id] = tool_error(
                "前一步效果未确认，本批后续同类动作未执行。先检查原回执和当前目标，再重新规划，禁止盲目重放。",
                cause=ErrorCause.STATE, code="EFFECT_UNCONFIRMED", retryable=False, input_outcome="not_started",
            )
        if tc.id not in blocked_results:
            if reason := wait_notice(tc):
                blocked_results[tc.id] = reason
        if tc.id in blocked_results:
            return blocked_results[tc.id]
        if early_prefix is not None:
            early_output = await early_prefix.collect(tc)
            if early_output is not _EARLY_MISS:
                return early_output
        if reconsider_batch:
            blocked_results[tc.id] = revision_notice(tc)
            return blocked_results[tc.id]
        if (dispatch_guard is not None or tc.id in tracked_writes or (input_revised is not None and tc.id in writes)
                or (tc.name == "wait_background_tasks" and message_revision is not None)):
            return await execute_one_tool(mind, tc, iteration, anything, before_dispatch=before_dispatch)
        return await execute_one_tool(mind, tc, iteration, anything)

    # 并发安全分级：连续只读调用并行（上限 10），写操作严格串行。
    # 无论哪条路径，tool 消息都按 tool_calls 原始顺序累积，保证配对完整。
    semaphore = asyncio.Semaphore(_MAX_TOOL_CONCURRENCY)
    started: Set[str] = set()
    finished: Dict[str, Any] = {}
    cancelled_calls: set[str] = set()

    async def _run_guarded(tc: ToolCall):
        async with semaphore:
            if tc.id not in tracked_writes:
                started.add(tc.id)
            try:
                output = await _run_one(tc)
            except asyncio.CancelledError as exc:
                if isinstance(exc, ToolCancelled):
                    finished[tc.id] = exc.result
                    cancelled_calls.add(tc.id)
                raise
            except BaseException as e:
                finished[tc.id] = e
                return e
            finished[tc.id] = output
            return output

    if early is not None:
        started |= early.executing_ids()

    # 局部累积本批次的工具结果与多模态注入消息：
    # tool 结果必须整体连续（Anthropic tool_result 邻接、Responses 端点要求
    # output 紧邻 function_call），多模态 user 消息只落在全部结果之后的尾部
    batch_msgs: List[Dict] = []
    multimodal_msgs: List[Dict] = []
    successful_calls: list[ToolCall] = []

    async def _emit(tc: ToolCall, output: Any) -> None:
        """单调用结果加工落链（真实输出/异常统一归因映射）+ 多模态展开 + 落账。"""
        nonlocal needs_attention
        was_exception = isinstance(output, BaseException)
        if was_exception:
            # 统一走归因映射（超时/网络/权限…），不裸抛 str(exc)
            output = error_from_exception(output, action=f"工具 {tc.name} 执行")
        output_str = output if isinstance(output, str) else str(output)
        output_str, images = split_multimodal_result(output_str)
        payload = parse_tool_result_json(output_str)
        receipt = operation_receipt(tc.name, payload)
        outcome, result_error = receipt
        reconsider = tc.id in deferred_inputs
        succeeded = (outcome in {"ok", "accepted"} and tc.id not in blocked_results and tc.id not in cancelled_calls
                     and not was_exception and not result_error)
        sensitive_result = tc.name in sensitive_results and succeeded
        process_failed = False
        message: dict[str, Any] = {"role": "tool", "tool_call_id": tc.id}
        try:
            final_output = pipeline.process(
                tc.name, tc.arguments or "", output_str, message=message,
                skip_guardrail=tc.id in blocked_results or reconsider,
                sensitive_result=sensitive_result,
            )
        except Exception as e:
            # 配对铁律：结果加工失败也要保证 tool 消息落链
            process_failed = True
            final_output = error_from_exception(e, action=f"工具 {tc.name} 结果加工")
        message["content"] = final_output
        batch_msgs.append(message)
        if sensitive_result and not process_failed:
            batch_msgs[-1]["_sensitive_result"] = True
        if tc.id in blocked_results or process_failed:
            deferred = reconsider or (not process_failed and tc.name == "wait_background_tasks"
                        and isinstance(payload, dict) and payload.get("code") == "WAIT_DEFERRED")
            await event_bus.emit(EVENT_THINKING_TOOL_END, {
                "tool_id": tc.id, "tool_name": tc.name, "arguments": tc.arguments or "", "iteration": iteration,
                "result": final_output, "success": False, "duration_ms": 0,
                "outcome": "deferred" if deferred else "error",
            })
        # 多模态工具结果：候选图片注入上下文，让视觉模型直接看到
        try:
            if images and not process_failed and tc.id not in blocked_results and tc.id not in cancelled_calls:
                await wait_or_abort(_append_multimodal_result(
                    mind, multimodal_msgs, images,
                    existing_messages=[*(base_messages or []), *tool_chain],
                    tool_name=tc.name, position=len(batch_msgs), sensitive_result=tc.name in sensitive_results,
                ), abort_event)
        except Exception as exc:
            process_failed = True
            final_output += "\n" + error_from_exception(exc, action=f"工具 {tc.name} 图片加载")
            batch_msgs[-1]["content"] = final_output
            log(f"多模态工具结果展开失败: {exc}", "ERROR", tag="思维")
        if tc.name in require_effect and (not succeeded or process_failed or not isinstance(payload, dict)
                                          or payload.get("effect") != "confirmed"):
            unconfirmed.add(tc.name)
        if operations is not None:
            if process_failed or tc.id in cancelled_calls:
                receipt = OperationReceipt("unknown")
            operations.record(tc.name, payload, receipt)
        if not succeeded or process_failed:
            needs_attention = True
        else:
            successful_calls.append(tc)
        if journal is not None:
            if tc.id in blocked_results and not reconsider:
                status = "blocked"
            elif reconsider or (tc.id in tracked_writes and tc.id not in started):
                status = "not_started"
            elif tc.id in cancelled_calls or process_failed:
                status = "unknown"
            else:
                status = outcome
            await journal.record(tc.name, tc.arguments or "", final_output, status=status,
                                 sensitive_result=sensitive_result, row_id=dispatch_rows.get(tc.id))

    async def record_interruption(tc: ToolCall) -> None:
        result = _aborted_tool_result(tc, started)
        if operations is not None:
            operations.record(tc.name, None, OperationReceipt("unknown"))
        batch_msgs.append({"role": "tool", "tool_call_id": tc.id, "content": result})
        if journal is not None:
            await journal.record(tc.name, tc.arguments or "", result,
                                 status="unknown" if tc.id in started else "not_started",
                                 row_id=dispatch_rows.get(tc.id))

    aborted = False
    for is_parallel, batch in partitions:
        if not is_parallel:
            early_prefix = None
        if aborted or (abort_event is not None and abort_event.is_set()):
            aborted = True
            for tc in batch:
                await record_interruption(tc)
            continue
        reconsider_batch = input_revised is not None and await input_revised()
        if is_parallel and len(batch) > 1:
            outputs, _ = await wait_or_abort(
                asyncio.gather(*[_run_guarded(tc) for tc in batch]), abort_event,
            )
            if outputs is None:
                aborted = True
                for tc in batch:
                    if tc.id in finished:
                        await _emit(tc, finished[tc.id])
                    else:
                        await record_interruption(tc)
                continue
            for tc, output in zip(batch, outputs, strict=False):
                await _emit(tc, output)
        else:
            # 串行批逐个执行（写操作的顺序语义），逐调用与中断竞争
            for tc in batch:
                if aborted:
                    await record_interruption(tc)
                    continue
                output, hit = await wait_or_abort(_run_guarded(tc), abort_event)
                if hit:
                    aborted = True
                    if tc.id in finished:
                        await _emit(tc, finished[tc.id])
                    else:
                        await record_interruption(tc)
                    continue
                await _emit(tc, output)

    if aborted and early is not None:
        early.abandon(cancel=True)

    # 原子落链
    pipeline.finish_batch()
    lookups = {tc.id for tc in successful_calls if tc.name == "list_entity_methods"}
    for message in batch_msgs:
        if message["tool_call_id"] in lookups:
            mind.tool_assembly.record_method_lookup(message["content"], available_tool_names, scope=scope)
    tool_chain.append(assistant_msg)
    tool_chain.extend(batch_msgs)
    tool_chain.extend(multimodal_msgs)
    log_tool_round(iteration, tool_calls)
    # 存在"已启动但未完成"的调用 = 中断中止了在途执行（可能部分执行）
    partial_abort = aborted and any(
        tc.id in cancelled_calls or (tc.id in started and tc.id not in finished) for tc in tool_calls
    )
    return partial_abort, successful_calls


def _record_tool_result_failure(mind: Mind, tc: ToolCall, result: str) -> None:
    """工具"礼貌失败"（正常返回 tool_error JSON）的选择性落库。

    只把工具/环境侧真实故障（permission/config/network/timeout/state/internal）
    记入错误台账供反思；AI 自身试错（param/not_found/user_cancel）不入表，
    保持 recall_tool_errors 的信噪比。fire-and-forget：落库失败不影响结果。
    """
    store = mind.memory_store
    if store is None or not result:
        return
    text = result.strip()
    if not text.startswith("{"):
        return
    try:
        payload = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return
    if not isinstance(payload, dict) or "error" not in payload:
        return
    cause = str(payload.get("cause", "") or "").strip().lower()
    _TRACKED_FAILURE_CAUSES = {
        "permission", "config", "network", "timeout", "state", "internal",
    }
    if cause not in _TRACKED_FAILURE_CAUSES:
        return

    async def _record() -> None:
        try:
            await store.record_tool_error(
                tool_name=tc.name,
                error_type=cause,
                error_msg=str(payload.get("error", ""))[:300],
                args_json=(tc.arguments or "")[:500],
            )
        except Exception:
            pass

    from core.async_helper import spawn
    spawn(_record(), name=f"tool_error.{tc.name}")


async def execute_one_tool(
        mind: Mind,
        tc: ToolCall,
        iteration: int,
        anything: Optional[Everything] = None,
        *, before_dispatch: DispatchGuard | None = None,
) -> str:
    """执行单个工具调用。"""
    from agent.mind.autonomous import MindPhase
    from core.activity import ACTIVITY_TEXT_LIMIT
    from core.log import current_log_actor
    from core.tool_context import request_trace

    mind.set_phase(MindPhase.TOOL_EXECUTING)
    tool_scope = getattr(anything, "entity_scope", "") if anything is not None else ""
    identity = {"actor": current_log_actor(), "request": request_trace(),
                "scope": tool_scope, "tool_name": tc.name, "tool_id": tc.id, "iteration": iteration}
    entity = EntityRegistry.get(tc.name)
    sensitive_result = entity is not None and entity.meta.get("sensitive_result") is True
    await event_bus.emit(EVENT_TOOL_EXECUTED, {"tool": tc.name, "iteration": iteration})
    await event_bus.emit(EVENT_THINKING_TOOL_START, {
        **identity,
        "arguments_preview": tc.arguments[:300] if tc.arguments else "",
        "arguments": (tc.arguments or "")[:ACTIVITY_TEXT_LIMIT],
        "arguments_truncated": len(tc.arguments or "") > ACTIVITY_TEXT_LIMIT,
    })
    log(f"执行工具: {tc.name}", tag="思维")

    observation = ExecutionObservation()
    result = ""
    denied = None
    dispatched = False
    result_error = ""
    outcome = "error"
    try:
        with observation:
            denied = await check_tool_permission(tc, anything, tool_scope, mind)
            if denied is None and before_dispatch is not None:
                try:
                    denied = await before_dispatch(tc)
                except Exception as exc:
                    log(f"工具 {tc.name} 派发登记失败: {exc}", "ERROR", tag="思维")
                    denied = tool_error("派发记录无法保存，工具未执行", cause=ErrorCause.STATE, retryable=True)
            if denied is None:
                dispatched = True
                client = getattr(getattr(mind, "models", None), "llm", None)
                with tool_image_target(getattr(client, "config", None)):
                    result = await EntityRegistry.execute_tool_call(tc)
            else:
                result = denied
            payload = parse_tool_result_json(result)
            outcome, result_error = operation_receipt(tc.name, payload)
    except Exception as exc:
        result = error_from_exception(exc, action=f"工具 {tc.name} 执行")
    finally:
        error = observation.error
        if isinstance(error, ToolCancelled):
            result = error.result
        observed_result = redact_tool_result(result, sensitive_result=sensitive_result)
        details = ({"error": str(error), "result": observed_result, "success": False} if error is not None else {
            "result_preview": observed_result[:300], "result": observed_result[:ACTIVITY_TEXT_LIMIT],
            "result_truncated": len(result or "") > ACTIVITY_TEXT_LIMIT,
            "error": result_error, "outcome": outcome,
            "success": not result_error and outcome not in {"error", "unknown"},
        })
        if observation.cancelled:
            details.update(cancelled=True, error=("工具调用已取消，执行结果未确认" if dispatched
                                                  else "工具派发前已取消，工具未执行"))
            if isinstance(error, ToolCancelled):
                details.update(error=extract_error_text(observed_result), result=observed_result[:ACTIVITY_TEXT_LIMIT])
        await event_bus.emit(EVENT_THINKING_TOOL_END, {
            **identity, "duration_ms": round(observation.elapsed_ms), **details,
        })

    if observation.error is not None:
        failure = observation.error
        log(f"工具 {tc.name} 执行失败: {failure}", "WARNING", tag="思维")
        if mind.memory_store:
            try:
                await mind.memory_store.record_tool_error(
                    tool_name=tc.name,
                    error_type=type(failure).__name__,
                    error_msg=str(failure),
                    args_json=(tc.arguments or "")[:500],
                )
            except Exception:
                pass
    elif denied is None:
        from agent.hooks import hooks_active, run_event_hooks
        if hooks_active("tool_post"):
            try:
                await run_event_hooks(
                    "tool_post", tool_name=tc.name, arguments=(tc.arguments or "")[:500],
                    scope=tool_scope, result_preview=redact_tool_result(result, sensitive_result=sensitive_result)[:400],
                )
            except Exception:
                pass  # hook 失败不影响已产出的工具结果
        _record_tool_result_failure(mind, tc, result)
    return result


def log_tool_round(iteration: int, tool_calls: List[ToolCall]) -> None:
    log(
        f"第 {iteration + 1} 轮工具调用: "
        f"{', '.join(tc.name for tc in tool_calls)}",
        tag="思维",
    )
