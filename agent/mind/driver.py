"""主 Mind 单航班调度器：唯一 worker 串行推进消息周期、心跳与具名任务。

架构不变量：主 Mind 同一时刻至多一个顶层思维工作在执行——多频道多用户
共享同一个 PFC 态势与这一个 worker；并行只属于显式隔离执行体（子代理 /
LLM 钩子 / 工作流 ask / Minecraft 自主轮次），它们不经本调度器。
独立的记忆捕获不执行主思维，等待模型期间由原 worker 处理入队消息。

受理语义：request_cycle / submit_tick / submit_task 只登记并唤醒，忙碌
期间的唤醒被锁存、当前工作结束后继续 drain；延迟续轮由统一计时器管理，
被即时唤醒取代时不重复触发。任务在排队前即认领（queued 与 running 共用
任务在飞集合），未开始的认领在关停时释放。

模型可见：顶层回复和自主工作可感知外部待办，并选择在工具批次结束后处理指定会话再继续。
Token：感知复用动态通知；切换复用正常回复调用，恢复仅追加执行结果。
缓存：保留原执行的消息与工具链，通知和恢复事实不改稳定前缀。
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from time import monotonic
from typing import TYPE_CHECKING, List, Optional

from agent.heartbeat.maintenance import MaintenanceWindow
from agent.mind.attention import ConversationAttention
from core.log import log

if TYPE_CHECKING:
    from agent.mind.mind import Mind


@dataclass
class _TaskRequest:
    """一条已认领的具名任务：名字、触发源与终态回执。"""

    name: str
    trigger: str
    future: "asyncio.Future[Optional[str]]"
    submitted_at: float


class MindDriver:
    """以常驻 worker 串行执行主 Mind 工作，唤醒请求合并且不丢失。"""

    def __init__(self, mind: "Mind") -> None:
        self._mind = mind
        self._worker: Optional[asyncio.Task[None]] = None
        self._wake = asyncio.Event()
        self._idle = asyncio.Event()
        self._idle.set()
        self._cycle_requested = asyncio.Event()
        self._maintenance = MaintenanceWindow(self._cycle_requested, self._maintenance_checkpoint)
        self._heartbeat_requested = False
        self._heartbeat_since = 0.0
        self._tick_since = 0.0
        self._task_requests: "deque[_TaskRequest]" = deque()
        self._tick_requested = False
        self._tick_waiters: List["asyncio.Future[List[str]]"] = []
        self._delayed_timer: Optional[asyncio.TimerHandle] = None
        self._delayed_due = 0.0
        self._running = False
        self._current_work = ""
        self._closed = False
        self._background_served = False
        self._interleaved_cycle = False
        self._last_autonomous_decision_at = monotonic()
        self.attention = ConversationAttention()

    # ------------------------------------------------------------------
    # 只读状态
    # ------------------------------------------------------------------

    @property
    def is_running(self) -> bool:
        """是否有主工作正在执行（不含排队与延迟唤醒）。"""
        return self._running

    @property
    def is_busy(self) -> bool:
        """是否有正在执行或已受理待执行的主工作。"""
        return self._running or self._has_admitted_work()

    def _has_admitted_work(self) -> bool:
        """是否已有已受理待执行的主工作（方法形态避免类型收窄误判）。"""
        return self._cycle_requested.is_set() or self._heartbeat_requested \
            or bool(self._task_requests) or self._tick_requested

    @property
    def current_work(self) -> str:
        """当前主工作标识（cycle / heartbeat / tick / task:<名>），空闲为空。"""
        return self._current_work

    @contextmanager
    def conversation_attention(self, scope: str) -> Iterator[bool]:
        """主 worker 开始一段工作，已交接的会话也能在批次结束后主动让路。"""
        if not scope or self._closed:
            yield False
            return
        root = asyncio.current_task() is self._worker and (
            not self._mind._active_scopes or self._mind._active_scopes == {scope}
        )
        with self.attention.enter(scope, allow_root=root) as enabled:
            yield enabled

    def request_session_attention(self, scope: str, *, origin: str) -> bool:
        """登记当前执行选择的会话。挂起中的会话在交接结束后自然恢复。"""
        return not self._closed and self.attention.request(scope, origin)

    def defer_session_attention(self, scope: str, *, origin: str) -> int:
        """只延后已展示的通知。保留原队列及等待时间，不延后同时到达的新消息。"""
        if self._closed or not self.attention.owns(origin):
            return 0
        signal = self._mind.pfc.get_pending_signal(scope)
        if signal is None or not (count := signal.defer_presented()):
            return 0
        self.attention.defer(scope)
        self.request_cycle()
        return count

    def has_session_attention(self, origin: str) -> bool:
        return not self._closed and self.attention.has_targets(origin)

    def offer_waiting_input(self, origin: str, pending: tuple[str, int, int]) -> bool:
        """自主工作已有一次决策机会。显式切换、稍后处理、已投递或撤回都优先于普通来信调度。"""
        if self._closed or self._mind._active_scopes or not self.attention.owns(origin):
            return False
        scope, key, ts = pending
        signal = self._mind.pfc.get_pending_signal(scope)
        item = signal.notice_item(key, ts) if signal else None
        if item is None or item.deferred or self.attention.has_targets(origin):
            return False
        return self.request_session_attention(scope, origin=origin)

    async def service_session_attention(self, origin: str) -> list[tuple[str, bool]]:
        """在安全边界重新核实输入，已送达、已撤回及正在执行的会话无需重复处理。"""
        if not self.has_session_attention(origin):
            return []
        return await self.attention.service(self._can_attend, self._attend)

    def _can_attend(self, scope: str) -> bool:
        return (not self._closed and scope not in self._mind._active_scopes
                and self._mind.pfc.has_pending_scope(scope))

    async def _attend(self, scope: str) -> bool:
        from agent.artifacts import suspend_task_files
        from agent.mind.autonomous import Decision, DecisionType
        from agent.mind.decisions import execute_reply
        from core.activity import activity_owner

        previous_work, previous_reflecting = self._current_work, self._mind._reflecting
        self._current_work = "cycle"
        self._mind._reflecting = False
        self._interleaved_cycle = True
        try:
            with (
                suspend_task_files(),
                activity_owner(kind="conversation", label=scope, scope=scope, trigger="session_switch"),
            ):
                return await execute_reply(self._mind, Decision(type=DecisionType.REPLY, target=scope))
        except Exception as exc:
            log(f"会话切换回复失败 ({scope}): {exc}", "WARNING", tag="思维")
            return False
        finally:
            self._current_work = previous_work
            self._mind._reflecting = previous_reflecting

    # ------------------------------------------------------------------
    # 受理入口（只登记与唤醒，不执行）
    # ------------------------------------------------------------------

    def request_cycle(self, *, is_heartbeat: bool = False, delay: float = 0.0) -> None:
        """请求一次主周期；重复请求合并，即时请求取代延迟续轮。"""
        if self._closed:
            return
        if is_heartbeat:
            if not self._heartbeat_requested:
                self._heartbeat_since = monotonic()
            self._heartbeat_requested = True
            self._request_wake()
            return
        if delay > 0 and not self._cycle_requested.is_set():
            self._schedule_delayed_cycle(delay)
            return
        self._cancel_delayed_cycle()
        self._cycle_requested.set()
        self._request_wake()

    def submit_tick(self) -> "asyncio.Future[List[str]]":
        """提交一次手动心跳；同一在途 tick 的全部等待者共享结果。"""
        future: "asyncio.Future[List[str]]" = asyncio.get_running_loop().create_future()
        if self._closed:
            future.cancel()
            return future
        if not self._tick_requested:
            self._tick_since = monotonic()
        self._tick_waiters.append(future)
        self._tick_requested = True
        self._request_wake()
        return future

    def submit_task(
        self, task_name: str, *, trigger: str = "manual",
    ) -> "tuple[bool, str, Optional[asyncio.Future[Optional[str]]]]":
        """认领并排入具名任务；返回受理状态、说明与终态回执。"""
        engine = self._mind.heartbeat_engine
        accepted, message = engine.claim_task(task_name)
        if not accepted:
            return False, message, None
        if self._closed:
            engine.release_task_claim(task_name)
            return False, "主思维调度已关闭", None
        future: "asyncio.Future[Optional[str]]" = asyncio.get_running_loop().create_future()
        self._task_requests.append(_TaskRequest(task_name, trigger, future, monotonic()))
        self._request_wake()
        return True, "任务已受理，正在后台执行", future

    async def when_idle(self) -> None:
        """等待当前与已受理的即时工作全部结束（延迟续轮不算活跃工作）。"""
        while self.is_busy:
            await self._idle.wait()
            worker = self._worker
            if worker is not None and worker.done() and not worker.cancelled():
                worker.result()

    def quiesce(self) -> None:
        """停止受理与续轮；在途会话走协作中断，其余等待可直接取消。"""
        if self._closed:
            return
        self._closed = True
        drain_worker = (not self._mind._reply_idle_event.is_set()
                        or self._mind.interrupts.owns_task(self._worker))
        self._mind.interrupts.quiesce()
        self._cancel_delayed_cycle()
        self._cycle_requested.clear()
        self._heartbeat_requested = False
        self._tick_requested = False
        for future in self._tick_waiters:
            if not future.done():
                future.cancel()
        self._tick_waiters.clear()
        while self._task_requests:
            request = self._task_requests.popleft()
            self._mind.heartbeat_engine.release_task_claim(request.name)
            if not request.future.done():
                request.future.cancel()
        self._wake.set()
        if self._worker is not None and not drain_worker:
            self._worker.cancel()

    async def close(self) -> None:
        """等待会话及检查点收尾后释放 worker；未开始的任务认领立即释放。"""
        self.quiesce()
        worker = self._worker
        if worker is not None and worker is not asyncio.current_task():
            await asyncio.gather(worker, return_exceptions=True)
        self._worker = None
        self._running = False
        self._current_work = ""
        self._idle.set()

    # ------------------------------------------------------------------
    # worker
    # ------------------------------------------------------------------

    def _request_wake(self) -> None:
        self._idle.clear()
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._run(), name="agent.mind.driver")
        self._wake.set()

    def _schedule_delayed_cycle(self, delay: float) -> None:
        loop = asyncio.get_running_loop()
        due = loop.time() + delay
        if self._delayed_timer is not None and self._delayed_due <= due:
            return  # 已有更早的延迟续轮在途，不重复排
        self._cancel_delayed_cycle()
        self._delayed_due = due
        self._delayed_timer = loop.call_later(delay, self._fire_delayed_cycle)

    def _cancel_delayed_cycle(self) -> None:
        if self._delayed_timer is not None:
            self._delayed_timer.cancel()
            self._delayed_timer = None
        self._delayed_due = 0.0

    def _fire_delayed_cycle(self) -> None:
        self._delayed_timer = None
        self._delayed_due = 0.0
        if self._closed:
            return
        self._cycle_requested.set()
        self._request_wake()

    async def _run(self) -> None:
        try:
            while not self._closed:
                if self.is_busy:
                    self._idle.clear()
                    try:
                        await self._run_next()
                    except asyncio.CancelledError:
                        worker = asyncio.current_task()
                        if self._closed or worker is None or worker.cancelling():
                            raise
                        log("主工作内部取消，继续处理已受理的工作", "DEBUG", tag="思维")
                    continue
                self._idle.set()
                self._wake.clear()
                if self._has_admitted_work():
                    continue  # 登记发生在清位与等待之间：不丢唤醒
                await self._wake.wait()
        except asyncio.CancelledError:
            pass
        finally:
            self._running = False
            self._current_work = ""
            self._idle.set()

    def _waiting_work(self) -> list[tuple[str, float]]:
        """返回已受理的各类工作及最早受理时刻，同龄时优先具名任务。"""
        waiting = []
        if self._task_requests:
            waiting.append(("task", self._task_requests[0].submitted_at))
        if self._tick_requested:
            waiting.append(("tick", self._tick_since))
        if self._heartbeat_requested:
            waiting.append(("heartbeat", self._heartbeat_since))
        return waiting

    def waiting_seconds(self) -> dict[str, int]:
        now = monotonic()
        return {kind: max(0, int(now - since)) for kind, since in self._waiting_work()}

    async def _run_next(self) -> None:
        """默认消息优先；后台工作等待超过一个忙碌宽限期后按受理顺序让出一次机会。"""
        request: Optional[_TaskRequest] = None
        waiting = self._waiting_work()
        overdue = ""
        if waiting:
            kind, since = min(waiting, key=lambda entry: entry[1])
            grace = max(5.0, self._mind.config.heartbeat_busy_defer_seconds)
            if monotonic() - since >= grace:
                overdue = kind
        # 有定向来信时，连续到期的后台任务每执行一项就归还一次消息周期。
        if self._cycle_requested.is_set() and (
            not overdue or (self._background_served and self._mind.pfc.has_pending_direct_input())
        ):
            self._cycle_requested.clear()
            work = "cycle"
        elif overdue == "task" or not overdue and self._task_requests:
            request = self._task_requests.popleft()
            work = f"task:{request.name}"
        elif overdue == "tick" or not overdue and self._tick_requested:
            work = "tick"
        else:
            self._heartbeat_requested = False
            work = "heartbeat"

        self._background_served = work != "cycle"
        self._running = True
        self._current_work = work
        try:
            if work == "cycle":
                await self._mind._autonomous_cycle(is_heartbeat=False)
            elif request is not None:
                await self._run_task(request)
            elif work == "heartbeat":
                self._interleaved_cycle = False
                await self._mind.heartbeat_engine.tick(maintenance=self._maintenance)
                if self._cycle_requested.is_set() or self._interleaved_cycle:
                    log("心跳任务已收束，先处理新消息；自主决策留待后续周期", "DEBUG", tag="思维")
                elif not self._closed and self._autonomous_decision_due():
                    await self._mind._autonomous_cycle(is_heartbeat=True)
            else:
                await self._run_tick()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log(f"主思维工作异常 [{work}]: {exc}", "WARNING", tag="思维")
            if work in ("cycle", "heartbeat") and self._mind.pfc.has_pending_tasks():
                self._mind._schedule_next_cycle("主周期异常后仍有待办", backoff=True)
        finally:
            self._running = False
            self._current_work = ""
            self._mind._reset_phase_if_idle()

    def _autonomous_decision_due(self) -> bool:
        """按单调时钟认领到期的定时自主决策，消息周期与维护不参与计时。"""
        now = monotonic()
        interval = max(60.0, self._mind.config.autonomous_decision_interval)
        if now - self._last_autonomous_decision_at < interval:
            return False
        self._last_autonomous_decision_at = now
        return True

    async def _run_tick(self) -> None:
        try:
            self._interleaved_cycle = False
            executed = await self._mind.heartbeat_engine.tick(maintenance=self._maintenance)
        except asyncio.CancelledError:
            for future in self._tick_waiters:
                if not future.done():
                    future.cancel()
            raise
        except Exception as exc:
            log(f"手动心跳执行异常: {exc}", "WARNING", tag="思维")
            for future in self._tick_waiters:
                if not future.done():
                    future.set_exception(exc)
        else:
            for future in self._tick_waiters:
                if not future.done():
                    future.set_result(executed)
        finally:
            # 直到终态才清批次，执行中提交的等待者也共享本次结果。
            self._tick_waiters.clear()
            self._tick_requested = False

    async def _run_task(self, request: "_TaskRequest") -> None:
        try:
            result = await self._mind.heartbeat_engine.run_claimed_task(
                request.name, trigger=request.trigger,
            )
        except asyncio.CancelledError:
            if not request.future.done():
                request.future.cancel()
            raise
        except Exception as exc:
            # 引擎内部已分级处理执行失败；此处属框架层异常，按无产出收口
            log(f"任务 [{request.name}] 执行异常: {exc}", "ERROR", tag="思维")
            result = None
        if not request.future.done():
            request.future.set_result(result)

    async def _maintenance_checkpoint(self) -> None:
        """由主 worker 串行处理一次新消息，随后从当前维护阶段继续。"""
        if self._closed:
            raise asyncio.CancelledError
        if not self._cycle_requested.is_set():
            return
        self._cycle_requested.clear()
        self._interleaved_cycle = True
        previous = self._current_work
        self._current_work = "cycle"
        try:
            await self._mind._autonomous_cycle(is_heartbeat=False)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log(f"维护让路期间用户周期异常: {exc}", "WARNING", tag="思维")
            if self._mind.pfc.has_pending_tasks():
                self._mind._schedule_next_cycle("用户周期异常后仍有待办", backoff=True)
        finally:
            self._current_work = previous
            self._mind._reset_phase_if_idle(resuming_maintenance=True)
        if self._closed:
            raise asyncio.CancelledError
