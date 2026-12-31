"""Mind — 思维核心。

统一处理所有消息输入，通过 LLM 实现自主决策和多轮原生工具调用。

模型可见：聊天正文按会话历史传入，不解析为核心控制命令或话题禁令。
Token 影响：不从消息关键词派生额外纪律提示。
缓存影响：正文只追加到会话历史，不生成话题纪律前缀。
"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Set

from agent.mind.autonomous import MindPhase
from agent.mind.cycle import run_cycle
from agent.mind.driver import MindDriver
from agent.mind.execution.reflect import reflect_entry
from agent.mind.execution.reply import reply_entry
from agent.mind.interrupt import InterruptRegistry
from agent.mind.perception import optional_input_step, persist_inbound, should_enqueue_external_message
from agent.mind.reply_reasoning import ReplyReasoning
from core.event_bus import (
    EVENT_THINKING_PHASE_CHANGE,
    event_bus,
)
from core.log import log
from core.trace_session import thinking_session

if TYPE_CHECKING:
    from agent.channel.manager import ChannelManager
    from agent.config import MindConfig
    from agent.context.assembly import ContextAssembly
    from agent.context.compressor import ContextCompressor
    from agent.heartbeat.engine import HeartbeatEngine
    from agent.llm import ImageContent
    from agent.memory.embedding import Embedder
    from agent.memory.memory_retriever import MemoryRetriever
    from agent.memory.memory_store import MemoryStore
    from agent.messages import CharacterAgent, Everything
    from agent.mind.background.tasks import BackgroundTaskRegistry
    from agent.mind.llm_invoker import ModelInvoker
    from agent.mind.model_route import ModelRuntime
    from agent.mind.prefrontal_cortex import PrefrontalCortex
    from agent.mind.push import PushHub
    from agent.mind.recall.inputs import Recollection
    from agent.mind.tool_assembly import ToolAssembly
    from agent.storage.data_center import ConversationData


class Mind:
    """统一思维核心：自主决策、LLM 对话、工具编排。"""

    heartbeat_engine: HeartbeatEngine
    compressor: ContextCompressor
    push_hub: PushHub
    model_invoker: ModelInvoker

    def __init__(
            self,
            *,
            config: MindConfig,
            char: CharacterAgent,
            models: ModelRuntime,
            channel_manager: ChannelManager,
            conversation_data: ConversationData,
            pfc: PrefrontalCortex,
            tool_assembly: ToolAssembly,
            context: ContextAssembly,
            recollection: Recollection,
            background_tasks: BackgroundTaskRegistry,
            embedder: Embedder,
            retriever: Optional[MemoryRetriever],
            memory_store: Optional[MemoryStore] = None,
    ) -> None:
        self.config = config
        self.char = char
        self.models = models
        self.channel_manager = channel_manager
        self.conversation_data = conversation_data

        self.recollection = recollection
        self.background_tasks = background_tasks
        self.pfc = pfc
        self.reply_reasoning = ReplyReasoning(pfc)
        self.tool_assembly = tool_assembly
        self.context = context
        self.memory_store = memory_store
        self.embedder = embedder
        self.retriever = retriever

        self._active_scopes: set[str] = set()
        # scope → 本次回复的激活时刻（中断请求的新旧分界，见 InterruptRegistry.clear_before）
        self._reply_activated_at: Dict[str, float] = {}
        self._reply_idle_event = asyncio.Event()
        self._reply_idle_event.set()
        self.phase: MindPhase = MindPhase.IDLE
        # 最近一次真实思考活动时间戳（idle 空闲计数锚点，见 last_activity_ts）
        self._last_activity_ts: float = 0.0

        self._reflecting: bool = False
        # 进行中的 reflect 调用深度（并发子代理/任务/反思共用唯一入口，
        # phase 空闲判定的活跃事实源之一，asyncio 单线程计数无竞态）
        self._reflect_depth: int = 0
        # 自动续轮退避计数（周期内无实质进展时递增，防紧凑重试烧 token）
        self._auto_cycle_retry: int = 0

        # scope 级中断信号（think_loop 每轮检查，用户可刹车失控回复）
        self.interrupts = InterruptRegistry()
        self.driver = MindDriver(self)

    def set_phase(self, phase: MindPhase) -> None:
        prev = self.phase
        self.phase = phase
        if event_bus.has_listeners(EVENT_THINKING_PHASE_CHANGE):
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(event_bus.emit(EVENT_THINKING_PHASE_CHANGE, {"phase": phase.value, "prev_phase": prev.value}))
            except RuntimeError:
                pass

    def _reset_phase_if_idle(self, *, resuming_maintenance: bool = False) -> None:
        """无活跃思维工作时把阶段归零 IDLE（phase 的唯一复位点）。

        活跃事实源三元组：回复会话（_active_scopes）/ 进行中 reflect
        （_reflect_depth）/ 主 Driver 执行态。回复释放后若仍在反思，
        阶段切回反思。最后一项工作结束时由其完成边界调用本方法归零。
        """
        if self.phase is MindPhase.IDLE:
            return
        if self._active_scopes:
            return
        if self._reflect_depth > 0:
            # 回复已经释放，后台反思可以继续，但不再占用回复阶段。
            if self.phase is MindPhase.REPLYING:
                self.set_phase(MindPhase.INTROSPECTING)
            return
        if resuming_maintenance or not self.driver.is_running:
            self.set_phase(MindPhase.IDLE)

    # 消息感知入口

    async def accept_feel(self, anything: Everything, *following: Everything) -> None:
        """接收外部消息：到达即写入对话历史（保证时序）；仅在 trigger_mind 时加入 PFC 队列。"""
        try:
            # 思维工作运行中不覆盖当前阶段，避免 UI 阶段抖动
            if (not self._active_scopes and not self.driver.is_running
                    and self._reflect_depth == 0):
                self.set_phase(MindPhase.ACCEPTING)
            ready: list[Everything] = []
            try:
                for message in (anything, *following):
                    log(f"感知输入: {str(message)[:80]}", tag="思维")
                    if not await persist_inbound(self.conversation_data, message):
                        continue
                    with optional_input_step(message, "频道快照"):
                        self.pfc.observe_channel(message, window_minutes=self.config.cross_channel_window_minutes)
                    if should_enqueue_external_message(message, reflecting=self._reflecting):
                        ready.append(message)
            finally:
                # 后一行写入失败时，已提交的行仍须可处理。重投不会再生成这些行的唤醒。
                if ready:
                    self._auto_cycle_retry = 0
                    now = time.time_ns()
                    for message in ready:
                        message._queued_ns = now
                    await self.pfc.add_task(*ready, on_queued=self.driver.request_cycle)
                    if not self.driver.is_busy and self.pfc.peek_general_tasks():
                        self.driver.request_cycle()
        finally:
            # 感知处理完成边界：未入队/中断/异常路径不会有后续周期覆盖
            # ACCEPTING；已入队时周期未抢锁则先归零、周期启动再覆盖
            self._reset_phase_if_idle()

    def _schedule_next_cycle(self, reason: str, *, backoff: bool = False) -> None:
        """以指数退避调度下一轮自主循环（默认 0.5s 起、8s 封顶），避免紧凑重试。

        正常续轮有待回复消息时立即处理；异常或无进展续轮最多自动尝试 5 次，
        超限保留待办并停止续轮，等待新的外部输入或显式调度。
        """
        from core.config import get_config_float
        if backoff and self._auto_cycle_retry >= 5:
            log(f"{reason}：连续无进展续轮已达上限，保留待办并停止自动重试", "ERROR", tag="思维")
            return
        base = max(0.1, get_config_float("auto_cycle_base_delay", 0.5))
        if not backoff and (not self.pfc.pending_user.is_empty() or not self.pfc.pending_group.is_empty()):
            delay = 0.0
        else:
            # 基数至少 0.1s，指数到 7 已达到封顶，先限指数避免长期失败溢出。
            delay = min(base * (2.0 ** min(self._auto_cycle_retry, 7)), 8.0)
        self._auto_cycle_retry += 1
        log(f"{reason}，{delay:.1f}s 后自动触发新一轮 (第{self._auto_cycle_retry}次续轮)", tag="思维")
        self.driver.request_cycle(delay=delay)

    @property
    def is_reply(self) -> bool:
        return bool(self._active_scopes)

    @property
    def active_reply_scopes(self) -> frozenset[str]:
        """在途回复会话的 scope 集合（出站哨兵经 wiring 读取，单一事实源）。"""
        return frozenset(self._active_scopes)

    @property
    def is_reflecting(self) -> bool:
        return self._reflecting

    @property
    def last_activity_ts(self) -> float:
        """最近一次真实思考活动的时间戳（epoch 秒；0 = 进程启动后尚未思考）。

        由 note_activity 在 reply()/reflect() 入口刷新，供心跳引擎的 idle
        空闲计数消费；心跳元决策自身的 LLM 调用不经 reflect，不会刷新它。
        """
        return self._last_activity_ts

    def note_activity(self) -> None:
        """标记一次真实思考活动（回复/反思/任务执行/子代理均覆盖）。"""
        self._last_activity_ts = time.time()

    def interrupt(self, scope: str, reason: str = "") -> bool:
        """通过显式控制入口中断指定会话，唤醒在途等待并在检查点收束。

        Returns:
            是否成功登记（该 scope 无进行中会话时返回 False）。
        """
        if scope not in self._active_scopes and not self.interrupts.is_active(scope):
            return False
        self.interrupts.request(scope, reason=reason or "外部请求")
        return True

    async def execute_mind(self, *, is_heartbeat: bool = False) -> None:
        """提交一次主周期并等待已受理的即时工作全部排空。"""
        self.driver.request_cycle(is_heartbeat=is_heartbeat)
        await self.driver.when_idle()

    # 自主循环：态势收集 → 元决策 → 分发执行

    async def _autonomous_cycle(self, *, is_heartbeat: bool = False) -> None:
        """自主循环：收集态势 → AI 决策 → 分发执行 → 写入心跳日志。

        会话生命周期由 thinking_session 管理：退出（含异常）保证发射 SESSION_END，
        会话内所有链路事件经 ContextVar 归属本会话。
        """
        async with thinking_session({"is_heartbeat": is_heartbeat}) as session:
            await run_cycle(self, session.end, is_heartbeat=is_heartbeat)

    # 对话执行入口

    async def reply(
            self,
            anything: Everything,
            images: Optional[List[ImageContent]] = None,
            *,
            adapter_key: str = "",
    ) -> bool:
        """执行回复，失败写入原会话并返回 False，不自动投递错误回复。

        创建 completion 容器贯穿本次回复：think_loop 结束处写入完整消息链
        （base + tool_chain），complete_reply 据此在 EVENT_AFTER_REPLY 附带
        messages 快照，供 hooks_llm 钩子面以 transcript 档位消费。
        """
        self.note_activity()
        completion: Dict[str, Any] = {}
        try:
            return await reply_entry(
                self, anything, images, adapter_key=adapter_key, completion=completion,
            )
        finally:
            # 普通回复和主动联系由会话所有者在检查点清理后收尾，直接调用时在此复位。
            self._reset_phase_if_idle()

    async def reflect(
            self,
            messages: List[Dict],
            *,
            adapter_key: str = "",
            max_iterations: int = 0,
            options: Optional[dict] = None,
            tool_tags: Optional[List[str]] = None,
            snapshot_tools: tuple[str, ...] | None = None,
            allow_output_tools: bool = True,
            extra_blocked_tools: Optional[Set[str]] = None,
            completion: Optional[Dict] = None,
            require_output: bool = False,
            inherited_tools: Optional[List[Dict]] = None,
            preferred_tool_order: tuple[str, ...] = (),
            iteration_config_keys: tuple[str, ...] = (),
    ) -> str:
        """内部任务循环：正文仅内部可见，显式发送遵循任务的输出权限。

        completion 非 None 时，循环结束把结束原因写入 completion["reason"]：
        completed（正常收束）/ budget_exhausted（轮次预算用尽，产出可能只是
        中途状态）/ interrupted（协作中断）/ failed（执行失败）。
        completion["operation_review"] 只汇总本轮工具回执数量和未确认状态，
        供缺少正文时核验执行事实，不依赖压缩后的消息链。

        tool_tags 非空时按选择器加载工具集（替代默认的 "heartbeat" 标签）。
        选择器优先按 tag 匹配，同时兼容按 group 名匹配（如 mcp:web-fetch）。
        工具目录为精简常态集（always + 选择器），更多分组由模型经
        list_entity_methods / activate_tool_group 按需唤醒（自服务扩展）。
        snapshot_tools 指定快照反思的固定工具目录。仅使用给定消息与自身回执，不刷新实时感知，
        不继承其他工具。工具仍按注册状态和调用条件检查，空元组表示不提供工具。
        默认允许 output 类工具（send_message/send_file 等）；任务可显式禁用。
        extra_blocked_tools 可追加屏蔽特定工具（如子代理 leaf 角色屏蔽 delegate_task）。
        require_output 要求结束前提交总结：空结束只在剩余预算内补一个禁止操作的总结轮。
        inherited_tools 保留触发轮的工具顺序，缺少的选择器工具追加到尾部；
        相同目录有利于复用缓存，执行权限仍由 blocked_tools 与统一门控约束。
        preferred_tool_order 只在本任务已选工具中对齐共有前缀，不授予父轮工具。
        iteration_config_keys 声明显式轮次预算的配置来源，仅供执行观测，不进入模型上下文。

        Returns:
            LLM 产出的文本内容（所有轮次输出的合并）。
        """
        self.note_activity()
        # 进行中思考计数：phase 空闲判定的活跃事实源（并发 reflect 时仅最后
        # 一个收尾的调用触发归零），异常也必须复位
        self._reflect_depth += 1
        try:
            return await reflect_entry(
                self, messages, adapter_key=adapter_key, max_iterations=max_iterations,
                options=options, tool_tags=tool_tags, snapshot_tools=snapshot_tools, allow_output_tools=allow_output_tools,
                extra_blocked_tools=extra_blocked_tools, completion=completion,
                require_output=require_output, inherited_tools=inherited_tools, preferred_tool_order=preferred_tool_order,
                iteration_config_keys=iteration_config_keys,
            )
        finally:
            self._reflect_depth -= 1
            self._reset_phase_if_idle()
