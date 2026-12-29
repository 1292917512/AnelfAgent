"""后台任务注册表 — scope 级后台任务登记、完成路由与等待原语。

设计要点：
- 所有后台任务（子代理委托等）统一登记到本注册表，完成事件按 scope 归属路由。
- 完成事件有两条互斥的送达路径（恰好一次）：
  1. 轮内会合：think_loop 检测到等待意图时挂起，wait_any 将完成事件直接
     注入当前思考循环（AI 在同一轮内继续处理）；
  2. 轮外通知：无等待者时 complete() 返回未认领，由调用方触发新一轮
     REPLY（完成即新 turn），事件标记为已送达避免重复投递。
- 等待是协作式的：1 秒粒度轮询，可响应中断信号与新消息到达（由调用方
  通过 should_abort 传入），不阻塞事件循环。
- 进程内实现：后台任务本身是 asyncio.Task，进程退出即失效，无持久化需求。

模型可见：单任务回执用 ok 表示操作成功，task_success 表示执行成败，completion_ready 表示满足完成条件。
Token：状态摘要有界，完整结果按 ID 查询；等待不调用模型轮询。
缓存：后台状态仅在动态区和工具结果中更新，不修改稳定前缀。
"""
from __future__ import annotations

import asyncio
import inspect
import threading
import time
import uuid
from collections import OrderedDict
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Awaitable, Callable, Coroutine, Dict, Iterator, List, Optional, Sequence

from agent.mind.background.evidence import TaskEvidence
from agent.mind.background.output import TaskOutput
from agent.mind.background.receipts import await_tool_receipt
from core.activity import EVENT_BACKGROUND_TASK_UPDATED, activity_ancestors, current_activity_id
from core.async_helper import wait_for_event
from core.cancellation import (
    ExecutionSignal,
    ToolCancelled,
    current_tool_deadline,
    execution_signal,
    get_execution_signal,
)
from core.event_bus import event_bus
from core.log import log
from core.sanitizer import truncate_middle
from core.tags import tag_label
from core.tool_errors import ErrorCause, error_from_exception, tool_error
from core.tool_results import (
    extract_error_text,
    parse_tool_result_json,
    pending_task_ids,
    redact_tool_result,
    tool_result_status,
)

# 等待循环的轮询粒度（秒）：平衡事件响应延迟与空转开销
_POLL_INTERVAL = 1.0
# 每个 scope 保留的已完成记录上限（供 check 工具回看，超出丢弃最旧的）
_MAX_COMPLETED_PER_SCOPE = 20
_MAX_HISTORY = 1024
_HISTORY_TTL = 3600.0
current_background_task_id: ContextVar[str] = ContextVar("background_task_id", default="")


class CompletionNotification(str, Enum):
    """完成事实的 AI 通知策略；通知按会话归属路由。"""

    ALWAYS = "always"
    ON_RESULT = "on_result"
    ON_FAILURE = "on_failure"
    SILENT = "silent"

    def accepts(self, success: bool, has_output: bool) -> bool:
        return (self is self.ALWAYS or self is self.ON_RESULT and (not success or has_output)
                or self is self.ON_FAILURE and not success)


@dataclass
class BackgroundTaskInfo:
    """运行中的后台任务描述。"""

    task_id: str
    scope: str
    kind: str
    description: str
    started_at: float
    # 预期时长元数据（秒，0=未声明）；生产者按自身执行起点安排提醒，登记本身不启动计时器。
    expected_seconds: float = 0.0
    notification: CompletionNotification = CompletionNotification.ALWAYS
    joinable: bool = True
    turn_id: str = ""

    @property
    def elapsed(self) -> float:
        return time.time() - self.started_at


@dataclass
class TaskCompletion:
    """后台任务的完成结果。"""

    task_id: str
    kind: str
    description: str
    success: bool
    summary: str
    finished_at: float
    notification: CompletionNotification = CompletionNotification.ALWAYS
    completion_ready: bool = True

    @property
    def outcome_label(self) -> str:
        """成功执行的任务仍可能缺少验收证据。"""
        if not self.success:
            return "失败"
        return "成功" if self.completion_ready else "待核验，未满足完成条件"


@dataclass
class _TaskRecord:
    """注册表内部记录：任务描述 + 完成状态 + 送达标记。"""

    info: BackgroundTaskInfo
    ancestor_turns: tuple[str, ...] = ()
    done: bool = False
    success: bool = False
    completion_ready: bool = False
    summary: str = ""
    finished_at: float = 0.0
    # 已送达：完成事件已通过轮内注入或轮外通知送达 AI，wait_any 不再重复返回
    delivered: bool = False
    notifying: bool = False
    output: TaskOutput | None = None
    # 终止句柄（可选）：AI 经 terminate_background_task 决策终止时调用，
    # 返回是否受理；终态仍由生产者的完成路径登记（终态通知照常送达）
    killer: Optional[Callable[[], bool]] = None
    progress_reader: Callable[[], Dict[str, Any]] | None = None
    progress: Dict[str, Any] = field(default_factory=dict)
    evidence: TaskEvidence = field(default_factory=TaskEvidence)
    stall_timer: asyncio.TimerHandle | None = None
    alerted_progress_at: float | None = None
    alert: str = ""
    alert_revision: int = 0

    def to_completion(self) -> TaskCompletion:
        return TaskCompletion(
            task_id=self.info.task_id,
            kind=self.info.kind,
            description=self.info.description,
            success=self.success,
            summary=self.summary,
            finished_at=self.finished_at,
            notification=self.info.notification,
            completion_ready=self.completion_ready,
        )


@dataclass
class WaitResult:
    """wait_any 的等待结果。

    reason: completed（有任务完成）/ timeout（等待到期）/ interrupted（外部信号）/ alert（进度提醒）
    """

    reason: str
    completions: List[TaskCompletion] = field(default_factory=list)


class BackgroundTaskRegistry:
    """scope 级后台任务注册表（进程内，无持久化需求）。"""

    def __init__(self, *, loop: asyncio.AbstractEventLoop | None = None) -> None:
        self._records: Dict[str, _TaskRecord] = {}
        self._by_scope: dict[str, dict[str, _TaskRecord]] = {}
        self._history: OrderedDict[str, float] = OrderedDict()
        self._admission_lock = threading.RLock()
        self._waiters: dict[str, dict[asyncio.Event, bool]] = {}
        self._alert_revision = 0
        self._wait_targets: dict[str, dict[object, set[str]]] = {}
        self._submission: ContextVar[object | None] = ContextVar("submission_reservation", default=None)
        self._tasks: dict[asyncio.Task[Any], ExecutionSignal | None] = {}
        self._closing = False
        # 运行时注入主循环，工作线程完成任务时经 call_soon_threadsafe 回到循环。
        self._loop = loop
        # 运行时接入轮外完成回调；注册表不依赖思维宿主。
        self._on_unclaimed: Optional[Callable[[str, str, str, bool | None], Any]] = None
        # 超时提醒回调（任务超过预期时长仍在运行时触发，不改变任务状态）
        self._on_alert: Optional[Callable[[str, str, str, str], Any]] = None

    def set_unclaimed_callback(self, callback: Callable[[str, str, str, bool | None], Any]) -> None:
        """注册轮外完成回调（无等待者时触发新 REPLY 周期）。

        Args:
            callback: (scope, description, summary, success) -> None 或协程
                success 为 None 表示执行结束但仍需核验。
                （协程在主循环上 ensure_future；_finish 总在主循环执行）。
                非 conversation scope（_global / reflect:*）也回调，由接收方
                决定兜底去向（全局短期记忆桶）——完成事实不因 scope 静默丢弃。
        """
        self._on_unclaimed = callback

    def set_alert_callback(self, callback: Callable[[str, str, str, str], Any]) -> None:
        """注册超时提醒回调（任务超过预期时长仍在运行时触发）。

        Args:
            callback: (scope, description, detail, task_id) -> None 或协程。
                提醒不改变任务状态、不终止任务——以报告形式向 AI 呈现进度
                事实，真假超时与去留由 AI 自行判断。
        """
        self._on_alert = callback

    # ------------------------------------------------------------------
    # 登记与完成
    # ------------------------------------------------------------------

    def register(self, scope: str, kind: str, description: str,
                 expected_seconds: float = 0.0, *,
                 notification: CompletionNotification = CompletionNotification.ALWAYS,
                 joinable: bool = True) -> str:
        """登记一个后台任务，返回任务 ID。"""
        with self._admission_lock:
            signal = get_execution_signal()
            if signal is not None:
                signal.checkpoint()
            if self._closing:
                raise RuntimeError("后台任务服务正在关闭")
            scope = scope or "_global"
            task_id = uuid.uuid4().hex[:8]
            while task_id in self._records:
                task_id = uuid.uuid4().hex[:8]
            self._records[task_id] = _TaskRecord(
                ancestor_turns=activity_ancestors.get(),
                info=BackgroundTaskInfo(
                    task_id=task_id,
                    scope=scope,
                    kind=kind,
                    description=description,
                    started_at=time.time(),
                    expected_seconds=expected_seconds,
                    notification=notification,
                    joinable=joinable,
                    turn_id=current_activity_id.get() or (signal.run_id if signal else ""),
                ),
            )
            self._by_scope.setdefault(scope, {})[task_id] = self._records[task_id]
            owner = self._submission.get()
            if owner is not None and (targets := self._wait_targets.get(scope, {}).get(owner)) is not None:
                targets.add(task_id)
            self._purge_completed(scope)
            log(f"后台任务已登记: {task_id} [{kind}] {description[:60]}", tag="后台")
            self._publish(task_id)
            return task_id

    def _track(
        self, operation: Coroutine[Any, Any, Any], *, name: str, signal: ExecutionSignal | None = None,
    ) -> asyncio.Task[Any]:
        """持有后台协程，关停时统一等待或取消。"""
        task = asyncio.create_task(operation, name=name)
        self._tasks[task] = signal
        task.add_done_callback(self._tasks.pop)
        return task

    def _stop_task(self, task: asyncio.Task[Any]) -> None:
        """先通知操作内的同步工具收束，再取消协程。不会停止发起操作的主思维。"""
        if task.done() or task.cancelling():
            return
        if signal := self._tasks.get(task):
            signal.request("后台任务已停止")
        task.cancel()

    def submit(self, scope: str, kind: str, description: str,
               operation: Callable[[], Awaitable[str]]) -> str:
        """托管单个工具操作。保留轮次归属，停止信号和运行时限独立于提交调用。"""
        if self._closing:
            raise RuntimeError("后台任务服务正在关闭")
        scope = scope or "_global"
        task_id = self.register(scope, kind, description)
        signal = ExecutionSignal(scope, self._records[task_id].info.turn_id)

        async def run() -> None:
            token = current_background_task_id.set(task_id)
            deadline = current_tool_deadline.set(None)
            try:
                with execution_signal(signal), self.capture_submissions(scope) as children:
                    result = await operation()
                    payload = parse_tool_result_json(result)
                    ids = pending_task_ids(payload)
                    # 只会合本次操作新建的依赖，不能通过返回任意编号等待父任务。
                    if ids and isinstance(payload, dict) and children.issuperset(ids):
                        result = await await_tool_receipt(self, scope, ids, payload)
                        payload = parse_tool_result_json(result)
                status = tool_result_status(payload)
                success = status not in {"error", "unknown"} and not extract_error_text(payload)
                self.complete(task_id, success, redact_tool_result(result), completion_ready=status == "ok")
            except ToolCancelled as exc:
                self.complete(task_id, False, redact_tool_result(exc.result))
                raise
            except Exception as exc:
                self.complete(task_id, False, error_from_exception(exc, action=description))
            finally:
                current_tool_deadline.reset(deadline)
                current_background_task_id.reset(token)

        task = self._track(run(), name=f"background.{kind}.{task_id}", signal=signal)

        def finish_cancelled(done: asyncio.Task[Any]) -> None:
            if done.cancelled():
                self.complete(task_id, False, tool_error(
                    "后台任务已取消，请核验已发生的操作", cause=ErrorCause.STATE, retryable=False,
                    cancelled=True, outcome="unknown",
                ))

        task.add_done_callback(finish_cancelled)
        loop = asyncio.get_running_loop()

        def cancel() -> bool:
            if task.done():
                return False
            loop.call_soon_threadsafe(self._stop_task, task)
            return True

        self.attach_killer(task_id, cancel)
        return task_id

    def _post_to_owner(self, callback: Callable[..., Any], *args: Any) -> bool:
        """仅在调用方不属于注册表事件循环时投递。宿主可位于任意线程。"""
        loop = self._loop
        if loop is None or not loop.is_running():
            return False
        try:
            caller = asyncio.get_running_loop()
        except RuntimeError:
            caller = None
        if caller is loop:
            return False
        try:
            loop.call_soon_threadsafe(callback, *args)
        except RuntimeError:
            if not loop.is_closed():
                raise
            log("任务所属事件循环已关闭，跳过迟到事件", "DEBUG", tag="后台")
        return True

    def _publish(self, task_id: str) -> None:
        """直接发布或交给所属事件循环发布一次。"""
        if not self._post_to_owner(self._publish_on_loop, task_id):
            self._publish_on_loop(task_id)

    def _publish_on_loop(self, task_id: str) -> None:
        rec = self._records.get(task_id)
        if rec is None or not rec.info.turn_id or self._closing:
            return
        payload = {"turn_id": rec.info.turn_id, "task_id": task_id, "scope": rec.info.scope,
                   "kind": rec.info.kind, "description": rec.info.description,
                   "status": ("done" if rec.success else "error") if rec.done else "running",
                   "started_at": rec.info.started_at, "finished_at": rec.finished_at,
                   "result": rec.summary, "notification": rec.info.notification.value}
        self._track(event_bus.emit(EVENT_BACKGROUND_TASK_UPDATED, payload), name="background.publish")

    async def close(self) -> None:
        """停止接收任务并回收本注册表托管的协程和提醒计时器。"""
        with self._admission_lock:
            self._closing = True
        self._on_unclaimed = None
        self._on_alert = None
        for rec in self._snapshot_records():
            if rec.stall_timer is not None:
                rec.stall_timer.cancel()
        for task in list(self._tasks):
            self._stop_task(task)
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

    def attach_killer(self, task_id: str, killer: Callable[[], bool]) -> None:
        """为任务关联终止句柄（terminate 用；shell 进程组击杀 / 委托取消）。"""
        rec = self._records.get(task_id)
        if rec is not None and callable(killer):
            rec.killer = killer

    def attach_progress(self, task_id: str, reader: Callable[[], Dict[str, Any]]) -> None:
        """关联内存进度快照；完成后冻结数据并释放执行体引用。"""
        rec = self._records.get(task_id)
        if rec is not None and not rec.done:
            rec.progress_reader = reader

    def progress(self, task_id: str) -> Dict[str, Any]:
        """读取生产者提供的阶段事实，不消费输出或完成通知。"""
        rec = self._records.get(task_id)
        if rec is None:
            return {}
        return dict(rec.progress_reader() if rec.progress_reader else rec.progress)

    def record_evidence(self, task_id: str, kind: str, **facts: Any) -> None:
        """保留生产者的操作证据，任务完成后拒绝迟到事件。"""
        rec = self._records.get(task_id)
        if rec is not None and not rec.done:
            rec.evidence.append(kind, **facts)

    def watch_stall(self, task_id: str, seconds: float) -> None:
        """无进展达到阈值时提醒一次；有新进展后重新计时，不终止任务。"""
        rec = self._records.get(task_id)
        if rec is None or rec.done:
            return
        if rec.stall_timer is not None:
            rec.stall_timer.cancel()
            rec.stall_timer = None
        if seconds <= 0:
            return
        loop = asyncio.get_running_loop()

        def check() -> None:
            rec.stall_timer = None
            if rec.done:
                return
            progress = self.progress(task_id)
            updated_at = float(progress.get("updated_at", rec.info.started_at))
            idle = max(0.0, time.time() - updated_at)
            if idle >= seconds and rec.alerted_progress_at != updated_at:
                rec.alerted_progress_at = updated_at
                self.alert_timeout(task_id, f"连续 {int(idle)} 秒无新进展；阶段={progress.get('phase', 'running')}，"
                                   f"操作={progress.get('operation', '')}。耗时不代表失败，请查询证据后判断是否继续。")
            rec.stall_timer = loop.call_later(max(1.0, seconds - idle) if idle < seconds else seconds, check)

        rec.stall_timer = loop.call_later(seconds, check)

    # ------------------------------------------------------------------
    # 增量输出读取（单游标消费型：每次只返回上次读取之后的新增输出）
    # ------------------------------------------------------------------

    def attach_output_file(self, task_id: str, output_file: str) -> None:
        """为任务关联输出文件（启动方调用，read_task_output 的数据源）。"""
        rec = self._records.get(task_id)
        if rec is not None and output_file and (rec.output is None or rec.output.path != output_file):
            rec.output = TaskOutput(output_file)

    async def wait_progress(self, scope: str, task_id: str) -> dict[str, Any]:
        """只在本次等待未得到终态时提供观测值。日志不可读不改变等待结论。"""
        rec = self._records.get(task_id)
        if rec is None or rec.info.scope != (scope or "_global") or rec.done:
            return {}
        facts: dict[str, Any] = {"elapsed_seconds": max(0, int(rec.info.elapsed))}
        progress = self.progress(task_id)
        if phase := progress.get("phase"):
            facts["phase"] = str(phase)[:80]
        if rec.output is not None:
            try:
                async with asyncio.timeout(0.25):
                    facts.update(await rec.output.preview())
            except (OSError, TimeoutError) as exc:
                log(f"后台任务 {task_id} 暂无输出预览: {exc}", "DEBUG", tag="后台")
        return facts

    async def read_task_output(
        self, scope: str, task_id: str, max_chars: int = 8000, *, after_sequence: int = 0,
    ) -> dict[str, Any]:
        """消费任务自上次读取以来的增量输出（单游标，读后即推进）。

        Returns:
            {"ok": True, "task_id", "delta", "consumed_bytes", "truncated", "done"} 或
            {"ok": False, "error"}（任务不存在 / 跨会话 / 读取失败）。
            delta 为空串表示暂无新输出（轮询正常态）。
        """
        rec = self._records.get(task_id)
        if rec is None:
            return {"ok": False, "error": f"任务不存在: {task_id}"}
        if rec.info.scope != (scope or "_global"):
            return {"ok": False, "error": f"任务 {task_id} 不属于当前会话"}
        facts = {"task_success": rec.success if rec.done else None, "completion_ready": rec.completion_ready,
                 "notification": rec.info.notification.value,
                 "evidence": rec.evidence.read(after_sequence),
                 "elapsed_seconds": max(0, int((rec.finished_at or time.time()) - rec.info.started_at)),
                 "progress": self.progress(task_id), "summary": rec.summary, "alert": rec.alert}
        if rec.output is None:
            return {"ok": True, "task_id": task_id, "done": rec.done, **facts,
                    "hint": "evidence 为有界操作证据；传 after_sequence=next_sequence 获取后续记录。耗时或暂无进展不代表失败。通知遵循 notification 策略。"}
        done = rec.done
        try:
            output = await rec.output.read(max_chars, complete=done)
        except (OSError, ValueError) as exc:
            return {"ok": False, "error": f"读取任务输出失败: {exc}"}
        return {
            "ok": True, "task_id": task_id, "done": done, **facts, **output,
            "hint": "delta 为新增输出，truncated=true 表示仍有未读字节。" if output["delta"] or done
                    else "暂无新输出，可稍后再查或等待完成通知。",
        }

    def complete(
            self, task_id: str, success: bool, summary: str,
            *, claimed: Optional[bool] = None, has_output: bool = True, completion_ready: bool = True,
    ) -> bool:
        """标记任务完成并唤醒等待者（线程安全）。

        主循环线程内直接完成；工作线程（如后台 shell 等待线程）经
        call_soon_threadsafe 回到主循环完成，此时返回值无意义（恒 True）。
        claimed 非 None 时覆盖"是否存在等待者"的判定：调用方声明结果已被
        自身消费（如前台委托的工具结果即通知本体）时传 True，跳过轮外
        完成回调，避免同一完成事件双投递。

        Returns:
            True 表示该 scope 存在轮内等待者（完成事件由 wait_any 送达）；
            False 表示无等待者，调用方应走轮外通知（事件已标记为已送达，
            避免后续 wait_any 重复投递）。
        """
        if self._post_to_owner(self._finish, task_id, success, summary, claimed, has_output, completion_ready):
            return True
        return self._finish(task_id, success, summary, claimed, has_output, completion_ready)

    def _finish(
            self, task_id: str, success: bool, summary: str,
            claimed_override: Optional[bool] = None,
            has_output: bool = True, completion_ready: bool = True,
    ) -> bool:
        """完成处理的实际实现（须运行在主循环线程）。"""
        rec = self._records.get(task_id)
        if rec is None or rec.done:
            return True
        rec.done = True
        rec.success = success
        rec.completion_ready = success and completion_ready
        rec.summary = summary
        rec.finished_at = time.time()
        rec.progress = self.progress(task_id)
        rec.progress_reader = None
        rec.killer = None
        if rec.stall_timer is not None:
            rec.stall_timer.cancel()
            rec.stall_timer = None
        if not rec.info.notification.accepts(success, has_output):
            claimed_override = True

        claimed = self._reserved(rec) if claimed_override is None else claimed_override
        if claimed_override is True:
            self._delivered(rec)
        self._wake_scope(rec.info.scope)
        status = rec.to_completion().outcome_label
        log(
            f"后台任务完成: {task_id} ({status}) "
            f"{'轮内会合' if claimed else '轮外通知'}",
            tag="后台",
        )
        self._publish(task_id)
        # 轮外完成（无等待者）：触发回调（由运行时接入，写对话历史并排入
        # 回复队列触发新 REPLY；非 conversation scope 由回调侧全局桶兜底）。
        if not claimed:
            self._notify(rec)
        return claimed

    def _notify(self, rec: _TaskRecord) -> None:
        """通知在途与交接完成分开。失败时保留查询和再次领取的机会。"""
        if rec.notifying or rec.delivered:
            return
        if self._on_unclaimed is None or self._closing:
            self._delivered(rec)
            return
        rec.notifying = True
        try:
            result = self._on_unclaimed(
                rec.info.scope, rec.info.description,
                tag_label("task_id", rec.info.task_id) + " " + truncate_middle(rec.summary, 1500),
                None if rec.success and not rec.completion_ready else rec.success,
            )
        except Exception as exc:
            rec.notifying = False
            log(f"后台任务完成通知失败: {rec.info.task_id}: {exc}", "ERROR", tag="后台")
            return
        if not inspect.isawaitable(result):
            rec.notifying = False
            self._delivered(rec)
            return

        self._track_notice(rec, result, completion=True)

    def _track_notice(self, rec: _TaskRecord, result: Awaitable[Any], *, completion: bool) -> None:
        """直接托管回调协程，关停时即使尚未开始运行也能安全取消。"""
        async def wait() -> None:
            await result

        def settled(task: asyncio.Future[Any]) -> None:
            if completion:
                rec.notifying = False
            if task.cancelled():
                return
            if error := task.exception():
                log(f"后台通知失败: {rec.info.task_id}: {error}", "ERROR", tag="后台")
            elif completion:
                self._delivered(rec)

        job = result if inspect.iscoroutine(result) else wait()
        task = self._track(job, name="background.notify" if completion else "background.alert")
        task.add_done_callback(settled)

    def alert_timeout(self, task_id: str, detail: str) -> None:
        """任务超过预期时长仍在运行：向 AI 发送提醒（不改变任务状态，线程安全）。

        超时是提醒不是击杀——长下载等慢任务由 AI 拿着进度自行决策去留，
        终止走 ``terminate``。
        """
        if not self._post_to_owner(self._alert, task_id, detail):
            self._alert(task_id, detail)

    def _alert(self, task_id: str, detail: str) -> None:
        """超时提醒的实际实现（须运行在主循环线程；任务已结束时丢弃）。"""
        rec = self._records.get(task_id)
        if rec is None or rec.done or self._closing:
            return
        rec.alert = detail
        rec.alerted_progress_at = float(self.progress(task_id).get("updated_at", rec.info.started_at))
        self._alert_revision += 1
        rec.alert_revision = self._alert_revision
        self._wake_scope(rec.info.scope)
        if self._on_alert is None:
            return
        try:
            result = self._on_alert(rec.info.scope, rec.info.description, detail, task_id)
        except Exception as exc:
            log(f"后台进度提醒失败: {task_id}: {exc}", "ERROR", tag="后台")
            return
        if inspect.isawaitable(result):
            self._track_notice(rec, result, completion=False)

    def terminate(self, scope: str, task_id: str) -> Dict[str, Any]:
        """终止一个运行中的后台任务（AI 决策调用；killer 阻塞时调用方应放线程池）。

        Returns:
            {"ok": True, "terminated": bool, ...} 或 {"ok": False, "error"}。
            终止只发信号：终态仍由生产者的完成路径登记，完成通知照常送达。
        """
        rec = self._records.get(task_id)
        if rec is None:
            return {"ok": False, "error": f"任务不存在: {task_id}"}
        if rec.info.scope != (scope or "_global"):
            return {"ok": False, "error": f"任务 {task_id} 不属于当前会话"}
        if rec.done:
            return {
                "ok": True, "terminated": False, "already_finished": True,
                "task_success": rec.success, "completion_ready": rec.completion_ready, "summary": truncate_middle(rec.summary, 200),
            }
        if rec.killer is None:
            return {"ok": False, "error": f"任务 {task_id} 不支持终止（无终止句柄）"}
        try:
            terminated = bool(rec.killer())
        except Exception as exc:
            return {"ok": False, "error": f"终止失败: {exc}"}
        return {
            "ok": terminated, "terminated": terminated,
            "notification": rec.info.notification.value,
            "hint": "终止信号已受理；最终状态由任务确认，可继续查询。完成通知遵循 notification 策略。" if terminated else "终止信号未受理，请查询当前状态。",
        }

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------

    def running(self, scope: str, *, joinable_only: bool = False) -> List[BackgroundTaskInfo]:
        """当前会话运行中的任务；会合查询排除不应阻塞主回复的内部维护。"""
        return [
            rec.info for rec in self._snapshot_records(scope)
            if not rec.done
            and (not joinable_only or rec.info.joinable)
        ]

    def running_for_turn(self, turn_id: str) -> list[BackgroundTaskInfo]:
        """按创建轮次和嵌套执行归属定位任务，通知的目标会话可以不同。"""
        return [rec.info for rec in self._snapshot_records() if turn_id and not rec.done
                and (rec.info.turn_id == turn_id or turn_id in rec.ancestor_turns)]

    async def cancel_tasks(
        self, tasks: Sequence[BackgroundTaskInfo], *, accepted: frozenset[str] = frozenset(),
    ) -> list[Dict[str, Any]]:
        """停止选定任务并静默取消通知；上游已经受理停止的任务只需登记回执。"""
        for task in tasks:
            task.notification = CompletionNotification.SILENT
            task.expected_seconds = 0
            self.watch_stall(task.task_id, 0)

        async def stop(task: BackgroundTaskInfo) -> Dict[str, Any]:
            if task.task_id in accepted:
                return {"ok": True, "terminated": True, "notification": CompletionNotification.SILENT.value}
            return await asyncio.to_thread(self.terminate, task.scope, task.task_id)

        return await asyncio.gather(*(stop(task) for task in tasks))

    async def cancel_scope(self, scope: str) -> list[Dict[str, Any]]:
        """请求停止整个会话，包括较早轮次和无轮次的后台任务。"""
        return await self.cancel_tasks(self.running(scope))

    def completed(self, scope: str) -> List[TaskCompletion]:
        """该 scope 下已完成的任务结果（含已送达，供主动查询回看）。"""
        return [
            rec.to_completion() for rec in self._snapshot_records(scope) if rec.done
        ]

    def snapshot(self, scope: str) -> Dict:
        """运行中 + 已完成的完整状态快照（check_background_tasks 工具用）。"""
        return {
            "running": [
                {
                    "task_id": t.task_id,
                    "kind": t.kind,
                    "description": t.description,
                    "elapsed_seconds": int(t.elapsed),
                    # 预期时长（0=未声明）：超出即已/将收到超时提醒
                    "expected_seconds": int(self.progress(t.task_id).get("expected_seconds", t.expected_seconds)),
                    "progress": self.progress(t.task_id),
                    "alert": self._records[t.task_id].alert,
                    "notification": t.notification.value,
                    "joinable": t.joinable,
                }
                for t in self.running(scope)
            ],
            "completed": [
                {
                    "task_id": c.task_id,
                    "kind": c.kind,
                    "description": c.description,
                    "success": c.success,
                    "completion_ready": c.completion_ready,
                    "summary": truncate_middle(c.summary, 500),
                    "finished_at": c.finished_at,
                    "notification": c.notification.value,
                }
                for c in self.completed(scope)
            ],
        }

    # ------------------------------------------------------------------
    # 等待原语
    # ------------------------------------------------------------------

    def _wake_scope(self, scope: str) -> None:
        for event in self._waiters.get(scope, {}):
            event.set()

    def wake_input_waiters(self) -> None:
        """跨频道来信唤醒可中断的等待。是否退出仍由各等待点按消息水位判断。"""
        for listeners in self._waiters.values():
            for event, interruptible in listeners.items():
                if interruptible:
                    event.set()

    @contextmanager
    def _listen(self, scope: str, *, interruptible: bool) -> Iterator[asyncio.Event]:
        """各自消费唤醒信号，取消或超时后立即解绑，即使任务仍在运行。"""
        event = asyncio.Event()
        listeners = self._waiters.setdefault(scope, {})
        listeners[event] = interruptible
        try:
            yield event
        finally:
            listeners.pop(event)
            if not listeners:
                self._waiters.pop(scope)

    @contextmanager
    def reserve_results(self, scope: str, task_ids: Sequence[str]) -> Iterator[None]:
        """有界等待期间保留指定结果；退出时未领取的完成事实恢复正常通知。"""
        for task_id in task_ids:
            rec = self._records.get(task_id)
            if rec is None or rec.info.scope != scope:
                raise ValueError("任务不存在或不属于当前会话")
        with self._reserve_targets(scope, task_ids):
            yield

    def capture_submissions(self, scope: str) -> AbstractContextManager[set[str]]:
        """从子任务登记到接收提交回执之间保留结果，退出时交还未认领的通知。"""
        return self._reserve_targets(scope or "_global", (), capture=True)

    def _reserved(self, rec: _TaskRecord) -> bool:
        with self._admission_lock:
            return any(rec.info.task_id in ids or (rec.info.joinable and "" in ids)
                       for ids in self._wait_targets.get(rec.info.scope, {}).values())

    @contextmanager
    def _reserve_targets(self, scope: str, task_ids: Sequence[str], *, capture: bool = False) -> Iterator[set[str]]:
        """各次等待独立持有自己的编号。空编号匹配任意可会合任务。"""
        owner, ids = object(), set(task_ids)
        with self._admission_lock:
            self._wait_targets.setdefault(scope, {})[owner] = ids
        token = self._submission.set(owner) if capture else None
        try:
            yield ids
        finally:
            if token is not None:
                self._submission.reset(token)
            with self._admission_lock:
                targets = self._wait_targets[scope]
                del targets[owner]
                if not targets:
                    del self._wait_targets[scope]
            for rec in self._collect_undelivered(scope):
                if (rec.info.task_id in ids or (rec.info.joinable and "" in ids)) and not self._reserved(rec):
                    self._notify(rec)

    def claim_completed(self, scope: str, task_ids: Sequence[str]) -> list[TaskCompletion]:
        """领取指定任务的完成事实；不读取日志游标，也不领取其他任务。"""
        results = []
        for task_id in task_ids:
            rec = self._records.get(task_id)
            if rec is not None and rec.info.scope == scope and rec.done:
                self._delivered(rec)
                results.append(rec.to_completion())
        return results

    async def wait_for_results(self, scope: str, task_ids: Sequence[str]) -> list[TaskCompletion]:
        """等待指定任务的终态；进度提醒与会话通知不会结束工作流的依赖等待。"""
        if current_background_task_id.get() in task_ids:
            raise ValueError("后台任务不能等待自身")
        with self.reserve_results(scope, task_ids):
            results = []
            for task_id in task_ids:
                while True:
                    waited = await self.wait_any(scope, float("inf"), task_id=task_id)
                    if waited.completions:
                        results.extend(waited.completions)
                        break
            return results

    async def wait_any(
            self,
            scope: str,
            timeout: float,
            should_abort: Optional[Callable[[], Awaitable[bool]]] = None,
            *, task_id: str = "",
    ) -> WaitResult:
        """挂起等待该 scope 任一后台任务或指定任务完成。

        完成、提醒与定向来信直接唤醒。仅有中断判定时保留定期检查，
        以覆盖未经过输入队列的消息与中断信号。

        Args:
            scope: 对话 scope
            timeout: 等待上限（秒）
            should_abort: 可选的中止判定（返回 True 立即以 interrupted 结束）
            task_id: 指定时仅等待该任务，已完成的任务直接返回保留结果。
        """
        if task_id:
            rec = self._records.get(task_id)
            if rec is None or rec.info.scope != scope:
                raise ValueError("任务不存在或不属于当前会话")
            if rec.done:
                self._delivered(rec)
                return WaitResult(reason="completed", completions=[rec.to_completion()])
        alert_revision = self._alert_revision
        deadline = time.monotonic() + max(0.0, timeout)
        with (self._reserve_targets(scope, (task_id,)),
              self._listen(scope, interruptible=should_abort is not None) as event):
            while True:
                selected = self._records.get(task_id) if task_id else None
                fresh = ([selected] if selected and selected.done else []) if task_id else [
                    rec for rec in self._collect_undelivered(scope) if rec.info.joinable
                ]
                if fresh:
                    for rec in fresh:
                        self._delivered(rec)
                    return WaitResult(
                        reason="completed",
                        completions=[rec.to_completion() for rec in fresh],
                    )
                if selected is not None:
                    if selected.alert_revision > alert_revision:
                        return WaitResult(reason="alert")
                elif not task_id and any(rec.alert_revision > alert_revision for rec in self._snapshot_records(scope)):
                    return WaitResult(reason="alert")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return WaitResult(reason="timeout")
                event.clear()
                if should_abort is not None and await should_abort():
                    return WaitResult(reason="interrupted")
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    await wait_for_event(event, min(_POLL_INTERVAL, remaining) if should_abort is not None else remaining)

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------

    def _snapshot_records(self, scope: str | None = None) -> tuple[_TaskRecord, ...]:
        """按会话取快照，避免工作线程登记与状态遍历互相踩踏。"""
        with self._admission_lock:
            records = self._records if scope is None else self._by_scope.get(scope, {})
            return tuple(records.values())

    def _collect_undelivered(self, scope: str) -> List[_TaskRecord]:
        return [rec for rec in self._snapshot_records(scope)
                if rec.done and not rec.delivered and not rec.notifying]

    def _delivered(self, rec: _TaskRecord) -> None:
        """仅已交接的结果进入可回收历史，重复读取不刷新寿命。"""
        with self._admission_lock:
            if not rec.delivered:
                rec.delivered = True
                self._history[rec.info.task_id] = time.monotonic()
                if len(self._history) > _MAX_HISTORY:
                    self._purge_completed(rec.info.scope)

    def _purge_completed(self, scope: str) -> None:
        """登记时限制单会话历史和全局存量，未交接或在等待中的记录始终保留。"""
        def drop(task_id: str) -> None:
            record = self._records.pop(task_id)
            self._history.pop(task_id)
            scoped = self._by_scope[record.info.scope]
            scoped.pop(task_id)
            if not scoped:
                del self._by_scope[record.info.scope]

        records = self._by_scope[scope]
        if len(records) > _MAX_COMPLETED_PER_SCOPE:
            eligible = [key for key, rec in records.items()
                        if rec.delivered and not rec.notifying and not self._reserved(rec)]
            if len(eligible) > _MAX_COMPLETED_PER_SCOPE:
                eligible.sort(key=self._history.__getitem__)
                for key in eligible[:-_MAX_COMPLETED_PER_SCOPE]:
                    drop(key)

        cutoff = time.monotonic() - _HISTORY_TTL
        stale: list[str] = []
        for key, delivered_at in self._history.items():
            if delivered_at >= cutoff and len(self._history) - len(stale) <= _MAX_HISTORY:
                break
            rec = self._records[key]
            if not rec.notifying and not self._reserved(rec):
                stale.append(key)
        for key in stale:
            drop(key)
