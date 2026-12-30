"""上下文提供者注册表 — 实体向 PFC volatile 层注入实时数据。

设计哲学：provider 是自治生产者，快照应优先读内存（整批共用 1s 等待预算）；
消费方（think_loop 每轮发送组装）经 collect() 取**当前最新**快照——缓存
超过新鲜度阈值即内联并发重收（成本有界），保证时间类实时信息逐轮新鲜。

实体开发者只需：
1. 用 @context_provider 装饰器注册（见 entities/_sdk.py），
   并以 group 声明所属工具分组、以 inject_key 声明注入开关
2. 实现 provide() 方法返回 ProviderSnapshot
3. 可选实现 on_start / on_tick / on_stop 生命周期

启停门控（两道，均热读取）：
1. 注入开关：provider 以 inject_key 声明配置键（约定 <组名>_context_inject），
   配置为 False 时停止采集与注入——任何上下文注入都必须有此开关，
   声明后配置中心/实体配置 tab 自动出现（_sdk 装饰器兜底注册）；
2. 实体启停：声明了 group 的 provider 随实体启停联动——分组内全部工具
   被禁用（实体目录中该分组同步消失）时停止采集与注入；重新启用自动恢复。
   未声明 group 的 provider 视为全局常驻。

Model Experience：
- 模型看到什么：volatile 尾部动态区的实体状态快照（每条快照一条 system 消息）；
  实体分组全禁用后对应快照消失，部分禁用（分组在目录中仍可见）不影响注入
- token 影响：按提供者自报或本地分词计量；预算不足时按保留优先级保留整条快照
- 缓存影响：注入块位于 volatile 层（对话历史之后），不触碰 stable/summary/
  conversation 前缀层，启停切换不击穿前缀缓存

预算与监督：
- 总预算由请求端传入。仅提供者能选择语义完整的精简文本，其余超额快照整体省略。
- 每次 provide() 的耗时、字节数、token 数记录到 ProviderMetric
- get_status() 供 Web API 展示预算占用、峰值、每个 provider 指标
"""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Dict, List, Optional, Tuple

from core.log import log
from core.provider_deadline import ProviderExecution
from core.text_tokens import estimate_text_tokens

# collect() 与 get_status() 共用的默认 token 预算
DEFAULT_COLLECT_BUDGET = 8000
# 同批 provider 共用的等待预算（秒），由运行中的事件循环执行。
_PROVIDE_TIMEOUT_SECONDS = 1.0
# 快照新鲜度阈值（秒）：collect 时缓存超过该时长即内联并发重收，
# 保证时间等实时信息逐轮新鲜；阈值内复用缓存避免单轮内重复收集
_COLLECT_FRESH_SECONDS = 2.0
# 字符串长度 -> token 数的粗估除数
_REFOCUS_RESERVE = 0.2
# 按 scope 统计状态（metrics/collect/peak/snippets）的容量上限，超出按 LRU 淘汰
_MAX_TRACKED_SCOPES = 200


# ======================================================================
# 数据模型
# ======================================================================

PresentationCallback = Callable[[frozenset[int]], None]
TextFitter = Callable[[int, Callable[[str], int]], str]


@dataclass
class ContextMedia:
    """上下文注入携带的媒体（core 层中立表达，组装点按 kind 分派注入形态）。

    kind 决定组装点的注入形态（视觉/对话协议的物理约束，不是偏好）：
    - image：视觉模型下以 image_url block 真实直注（user 角色多模态消息，
      转 agent.llm.types.ImageContent）；非视觉模型降级为媒体标签引用；
    - audio / video：对话协议层（litellm 转换层）不接受这两类 block
      （视频直发 HTTP 已有教训，见 llm_client.describe_video），一律降级为
      [media_type:kind][media_path:...] 标签引用，AI 经既有媒体工具处理。

    data 为本地路径 / http(s) URL / base64 数据三种形态（is_url 仅标识 URL）；
    audio/video 体积大，约定只传路径或 URL，不传 base64。
    """

    kind: str
    """媒体类别：image / audio / video。"""
    data: str
    mime_type: str = ""
    is_url: bool = False
    label: str = ""

    @classmethod
    def image(cls, data: str, mime_type: str = "image/jpeg", is_url: bool = False, *, label: str = "") -> "ContextMedia":
        return cls(kind="image", data=data, mime_type=mime_type, is_url=is_url, label=label)

    @classmethod
    def audio(cls, data: str, mime_type: str = "audio/wav", is_url: bool = False) -> "ContextMedia":
        return cls(kind="audio", data=data, mime_type=mime_type, is_url=is_url)

    @classmethod
    def video(cls, data: str, mime_type: str = "video/mp4", is_url: bool = False) -> "ContextMedia":
        return cls(kind="video", data=data, mime_type=mime_type, is_url=is_url)


@dataclass
class ProviderSnapshot:
    """实体提供给 PFC 的一次快照。

    Attributes:
        content: 注入文本。None 或空字符串表示本轮无文本注入（仍可携带 images）。
        media: 随快照注入的媒体附件（如桌面截图/环境音/录屏片段）；注入形态按
            ContextMedia.kind 分派（见该类 docstring）。文本是语义载体、媒体是
            附件——附件内容应以 content 文本加以说明，保证降级路径语义不丢。
        ready: False 表示实体尚未加载完成（可选注入占位文案）。
        tokens: 实体自报 token 数（用于预算计算）。
        bytes: 实际字节数（用于监控展示）。
        fetched_at: 快照生成时间戳（time.time()）。
        default_when_not_ready: ready=False 时的兜底文案（空则跳过）。
        on_presented: 模型调用成功时同步接收实际呈现的 media 下标集合。仅有文字时集合为空。
            只用于更新内存状态，不执行 I/O。采集、预览和预算淘汰均不触发。
        fit_text: 纯文本快照可按剩余 token 和当前计量器返回完整子集，不做 I/O 或修改源快照。
    """

    content: Optional[str] = None
    media: List[ContextMedia] = field(default_factory=list)
    ready: bool = True
    tokens: int = 0
    bytes: int = 0
    fetched_at: float = 0.0
    default_when_not_ready: str = ""
    on_presented: PresentationCallback | None = field(default=None, repr=False, compare=False)
    fit_text: TextFitter | None = field(default=None, repr=False, compare=False)


@dataclass
class VolatileClip:
    """collect() 产出的注入单元：一段文本 + 可选媒体附件 + 来源 provider。"""

    text: str
    media: List[ContextMedia] = field(default_factory=list)
    source: str = ""
    on_presented: PresentationCallback | None = field(default=None, repr=False, compare=False)


@dataclass
class ProviderMetric:
    """单次 provide() 的监督指标。"""

    name: str
    tokens: int = 0
    bytes: int = 0
    cost_ms: float = 0.0
    ready: bool = True
    fetched_at: float = 0.0
    last_error: str = ""
    call_count: int = 0


@dataclass
class ProviderMeta:
    """注册元数据。

    Attributes:
        name: 提供者唯一标识。
        priority: 注入位置（越小越靠前）。语义为
            变动率排序，与上下文管线 volatility 教义同构——快照越静态越小
            （注入越靠前），含时间/秒计数等逐轮变化内容的实时快照越大
            （越靠尾部动态区末尾，贴近注意力最强处）。段位约定：
            10-19 状态级（连接/解锁/在线清单，仅状态翻转时变化）、
            20-29 摘要级（低频刷新的计数/名单摘要）、30-39 会话操作态势
            （随本会话操作实时变化）、40+ 实时快照（含时间等逐轮变化内容）。
        max_tokens: 静态预估上限（Web 展示 + 预算告警参考）。
        retention_priority: 预算竞争优先级，越小越优先保留，与注入位置无关。
        scope_filter: 作用域过滤。None=全局；"webui:*"=前缀匹配；"webui:u123"=精确匹配。
        group: 所属工具分组（实体启停门控依据）。None=全局常驻，不随实体启停。
        inject_key: 注入开关配置键（约定 <组名>_context_inject）。声明后该配置
            为 False 时停止采集与注入；None 表示无开关（仅限永不注入的
            生命周期钩子型 provider）。
        instance: 实体实例（类模式，有生命周期）。
        provide_fn: 函数式 provide（函数模式，无生命周期）。
        description: 描述（Web 展示用）。
    """

    name: str
    priority: int = 50
    max_tokens: int = 500
    scope_filter: Optional[str] = None
    group: Optional[str] = None
    inject_key: Optional[str] = None
    instance: Any = None
    provide_fn: Optional[Callable] = None
    description: str = ""
    retention_priority: int = 50
    accepts_focus: bool = False
    """提供者显式声明接受第二个参数，即当前问题的文本。"""
    execution: ProviderExecution = field(default_factory=ProviderExecution, init=False, repr=False, compare=False)


@dataclass(slots=True)
class ProviderBatch:
    """单次模型输入的采集批次。问题改变时复用同一会话与同一注册实例的环境快照。"""

    scope: str
    has_focus: bool = False
    deadline: float | None = None
    snapshots: dict[str, tuple[ProviderMeta, tuple[ProviderSnapshot, float] | None]] = field(default_factory=dict)
    measure: Callable[[str], int] = estimate_text_tokens
    token_budget: int = DEFAULT_COLLECT_BUDGET

    def sampling_deadline(self, metas: list[ProviderMeta]) -> float:
        """给同轮问题变更预留第一次采集的部分时间，复采不延长总时限。"""
        self.has_focus = any(meta.accepts_focus for meta in metas)
        if self.deadline is None:
            self.deadline = asyncio.get_running_loop().time() + _PROVIDE_TIMEOUT_SECONDS
            if self.has_focus:
                return self.deadline - _PROVIDE_TIMEOUT_SECONDS * _REFOCUS_RESERVE
        return self.deadline


class ContextProviderRegistry:
    """全局上下文提供者注册表。

    所有方法均为 classmethod，无需实例化。
    """

    _providers: Dict[str, ProviderMeta] = {}
    _call_counts: Dict[str, int] = {}
    _last_errors: Dict[str, str] = {}
    # provider 名 -> 最近一次实际注入的内容（跨 scope 取最新，供 Web 面板查看正文诊断）
    _last_contents: Dict[str, Dict[str, Any]] = {}
    # 按 scope 的统计状态（LRU，容量上限 _MAX_TRACKED_SCOPES）
    _last_metrics: "OrderedDict[str, List[ProviderMetric]]" = OrderedDict()
    _last_collect: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
    _last_clips: "OrderedDict[str, List[VolatileClip]]" = OrderedDict()
    _peak: "OrderedDict[str, int]" = OrderedDict()
    # (scope, budget) -> 进行中的收集任务，相同请求合并。
    _inflight: Dict[Tuple[str, int], "asyncio.Task[Tuple[List[VolatileClip], List[ProviderMetric]]]"] = {}

    # ------------------------------------------------------------------
    # 注册 / 注销
    # ------------------------------------------------------------------

    @classmethod
    def register(cls, meta: ProviderMeta) -> None:
        """注册一个上下文提供者（同名覆盖）。"""
        from core.registration import record_mapping

        owner = type(meta.instance) if meta.instance is not None else meta.provide_fn
        origin = getattr(owner, "__module__", "")
        record_mapping(cls._providers, meta.name, owner=origin)
        record_mapping(cls._call_counts, meta.name, owner=origin)
        cls._providers[meta.name] = meta
        cls._call_counts.setdefault(meta.name, 0)
        log(f"上下文提供者已注册: {meta.name} (priority={meta.priority})", "DEBUG", tag="Provider")

    @classmethod
    def unregister(cls, name: str) -> None:
        """注销一个上下文提供者。"""
        cls._providers.pop(name, None)
        cls._call_counts.pop(name, None)
        cls._last_errors.pop(name, None)
        cls._last_contents.pop(name, None)
        cls._last_clips.clear()
        cls._last_metrics.clear()
        cls._last_collect.clear()

    @classmethod
    async def unregister_by_module(cls, module: str) -> None:
        """停止并移除模块声明的提供者，避免热拔除后继续采集。"""
        for meta in cls.get_all():
            owner = type(meta.instance) if meta.instance is not None else meta.provide_fn
            origin = getattr(owner, "__module__", "")
            if origin != module and not origin.startswith(module + "."):
                continue
            stop = getattr(meta.instance, "on_stop", None)
            if stop is not None:
                await asyncio.wait_for(stop(), timeout=30.0)
            cls.unregister(meta.name)

    @classmethod
    def get_all(cls) -> List[ProviderMeta]:
        """获取所有已注册的提供者（按 priority 排序）。"""
        return sorted(cls._providers.values(), key=lambda m: m.priority)

    # ------------------------------------------------------------------
    # PFC 拉取（核心路径）
    # ------------------------------------------------------------------

    @classmethod
    async def collect(
        cls,
        scope: str = "",
        budget: int = DEFAULT_COLLECT_BUDGET,
        *,
        fresh: bool = False,
        focus: str = "",
        exclude_groups: frozenset[str] = frozenset(),
        batch: ProviderBatch | None = None,
    ) -> Tuple[List[VolatileClip], List[ProviderMetric]]:
        """返回当前最新快照；缓存超过新鲜度阈值时内联并发重收。

        并发采集共享截止时刻，到期只接纳已取得的快照。同 scope 的普通
        请求经 inflight 去重，独立轮次保留自己的上下文变量。

        Args:
            scope: 当前对话 scope（用于过滤）。
            budget: 本轮的 token 预算上限，超额时仅采纳提供者给出的完整子集。
            fresh: 本次调用独立采集，避免复用其他轮次的上下文变量与快照。
            focus: 仅传给声明 accepts_focus 的提供者，按本次问题独立采集。
            batch: 仅在同轮用户补充输入时复用，仍按本次完整候选重新计算预算。

        Returns:
            (clips, metrics) — clips 是注入单元（文本+可选媒体附件）列表，metrics 是监督指标。
        """
        if batch is not None and batch.scope != scope:
            raise ValueError("上下文采集批次不属于当前会话")
        if fresh or focus or exclude_groups or batch is not None:
            clips, metrics = await cls._collect_background(scope, budget, focus, exclude_groups, batch)
            return list(clips), list(metrics)
        last = cls._last_collect.get(scope, {})
        stale = (
            time.time() - float(last.get("collected_at", 0))
            >= _COLLECT_FRESH_SECONDS
        ) or last.get("total_budget") != budget or last.get("focused", False)
        if stale:
            key = (scope, budget)
            task = cls._inflight.get(key)
            if task is None or task.done():
                task = asyncio.ensure_future(cls._collect_background(scope, budget))
                cls._inflight[key] = task

                def _cleanup(done: "asyncio.Task[Tuple[List[VolatileClip], List[ProviderMetric]]]",
                             key: Tuple[str, int] = key) -> None:
                    if cls._inflight.get(key) is done:
                        del cls._inflight[key]

                task.add_done_callback(_cleanup)
            clips, metrics = await asyncio.shield(task)
            return list(clips), list(metrics)
        clips = list(cls._last_clips.get(scope, []))
        metrics = list(cls._last_metrics.get(scope, []))
        return clips, metrics

    @classmethod
    def _bounded_put(cls, store: "OrderedDict[str, Any]", key: str, value: Any) -> None:
        """写入按 scope 统计的字典（LRU，超容量淘汰最久未用的条目）。"""
        store[key] = value
        store.move_to_end(key)
        while len(store) > _MAX_TRACKED_SCOPES:
            store.popitem(last=False)

    @classmethod
    async def _collect_background(cls, scope: str, budget: int, focus: str = "",
                                  exclude_groups: frozenset[str] = frozenset(),
                                  batch: ProviderBatch | None = None) -> Tuple[List[VolatileClip], List[ProviderMetric]]:
        """收集一轮所有匹配 scope 的 provider 快照并写入缓存。

        全部 provider 并发采集，慢项的取消与收尾不占用本轮等待预算。
        结果按注册优先级顺序拼装。
        """
        try:
            metas = [
                meta for meta in cls.get_all()
                if meta.group not in exclude_groups and cls.is_active(meta) and cls._match_scope(meta.scope_filter, scope)
            ]
            loop = asyncio.get_running_loop()
            deadline = batch.sampling_deadline(metas) if batch else loop.time() + _PROVIDE_TIMEOUT_SECONDS
            measure = batch.measure if batch else estimate_text_tokens

            async def sample(meta: ProviderMeta) -> tuple[ProviderSnapshot, float] | None:
                reuse = batch if not meta.accepts_focus else None
                if reuse:
                    previous = reuse.snapshots.get(meta.name)
                    if previous is not None and previous[0] is meta:
                        return previous[1]
                if loop.time() >= deadline:
                    return None
                result = await cls._safe_provide(meta, scope, focus, deadline, measure)
                if reuse:
                    reuse.snapshots[meta.name] = (meta, result)
                return result

            results = await asyncio.gather(*(sample(meta) for meta in metas))

            clips: List[VolatileClip] = []
            metrics: List[ProviderMetric] = []
            used_tokens = 0
            used_bytes = 0

            candidates = sorted(zip(metas, results, strict=True), key=lambda pair: (
                pair[0].retention_priority, pair[0].priority, pair[0].name,
            ))
            requested: dict[str, int] = {}
            omitted: List[str] = []
            for meta, result in candidates:
                if result is None or cls._providers.get(meta.name) is not meta:
                    continue
                snap, cost_ms = result

                # 未加载完：有兜底文案则注入占位，否则跳过
                if not snap.ready:
                    if snap.default_when_not_ready:
                        text = snap.default_when_not_ready
                        snap = ProviderSnapshot(content=text, tokens=measure(text),
                                                bytes=len(text.encode("utf-8")), ready=False)
                    else:
                        continue

                # 空快照跳过（文本与画面都没有 = 本轮无注入）
                if not snap.content and not snap.media:
                    continue

                requested[meta.name] = snap.tokens
                if used_tokens + snap.tokens > budget:
                    fitted = cls._fit_text(meta.name, snap, budget - used_tokens, measure)
                    if fitted is None:
                        omitted.append(meta.name)
                        continue
                    snap = fitted

                clips.append(VolatileClip(
                    text=snap.content or "", media=list(snap.media), source=meta.name,
                    on_presented=snap.on_presented,
                ))
                used_tokens += snap.tokens
                used_bytes += snap.bytes
                cls._last_contents[meta.name] = {
                    "content": snap.content,
                    "fetched_at": snap.fetched_at or time.time(),
                    "scope": scope,
                }

                metrics.append(ProviderMetric(
                    name=meta.name,
                    tokens=snap.tokens,
                    bytes=snap.bytes,
                    cost_ms=cost_ms,
                    ready=snap.ready,
                    fetched_at=snap.fetched_at,
                    last_error=cls._last_errors.get(meta.name, ""),
                    call_count=cls._call_counts.get(meta.name, 0),
                ))

            order = {meta.name: index for index, meta in enumerate(metas)}
            clips.sort(key=lambda clip: order[clip.source])
            metrics.sort(key=lambda metric: order[metric.name])
            # 记录本次收集结果（供下一轮 collect 与 Web API 读取）
            # 预览缓存跨请求复用，不能继承本次调用的回执或引用临时文件的生命周期。
            cached = [replace(clip, on_presented=None) if clip.on_presented else clip for clip in clips]
            cls._bounded_put(cls._last_clips, scope, cached)
            cls._bounded_put(cls._last_metrics, scope, metrics)
            if omitted and omitted != cls._last_collect.get(scope, {}).get("omitted_providers"):
                log(f"上下文预算 {budget} tokens，未装入: {', '.join(omitted)}", "WARNING", tag="Provider")
            cls._bounded_put(cls._last_collect, scope, {
                "used_tokens": used_tokens,
                "used_bytes": used_bytes,
                "total_budget": budget,
                "focused": bool(focus),
                "providers_count": len(metrics),
                "requested": requested,
                "omitted_providers": omitted,
                "collected_at": time.time(),
            })
            # 更新峰值
            if used_tokens > cls._peak.get(scope, 0):
                cls._bounded_put(cls._peak, scope, used_tokens)
            return clips, metrics
        except Exception as exc:
            log(f"上下文后台收集异常: scope={scope!r} - {exc}", "DEBUG", tag="Provider")
            return [], []

    @staticmethod
    def _fit_text(name: str, snap: ProviderSnapshot, remaining: int,
                  measure: Callable[[str], int]) -> ProviderSnapshot | None:
        """精简失败只省略本项。媒体与说明不可拆分，提供者返回的结果也须再次计量。"""
        if remaining <= 0 or snap.media or not snap.fit_text:
            return None
        try:
            text = snap.fit_text(remaining, measure)
            if text and (tokens := measure(text)) <= remaining:
                return replace(snap, content=text, tokens=tokens, bytes=len(text.encode("utf-8")))
        except Exception as exc:
            log(f"上下文精简失败 ({name}): {type(exc).__name__}", "DEBUG", tag="Provider")
        return None

    @classmethod
    async def _safe_provide(
        cls,
        meta: ProviderMeta,
        scope: str,
        focus: str,
        deadline: float,
        measure: Callable[[str], int],
    ) -> Optional[Tuple[ProviderSnapshot, float]]:
        """安全调用 provider 的 provide()，超时/异常静默跳过。

        Returns:
            (snapshot, cost_ms) 或 None。
        """
        start = time.perf_counter()
        if not meta.execution.available(scope):
            return None
        try:
            if meta.instance is not None:
                # 类模式：调用实例的 provide 方法
                provide = getattr(meta.instance, "provide", None)
                if provide is None:
                    return None
            elif meta.provide_fn is not None:
                # 函数模式
                provide = meta.provide_fn
            else:
                return None

            args = (scope, focus) if meta.accepts_focus else (scope,)
            result = await meta.execution.call(provide, scope, args, deadline, defer_repeated=not meta.accepts_focus)
            if cls._providers.get(meta.name) is not meta:
                return None
            cost_ms = (time.perf_counter() - start) * 1000
            cls._call_counts[meta.name] = cls._call_counts.get(meta.name, 0) + 1
            cls._last_errors.pop(meta.name, None)

            # 函数模式可能直接返回 str
            if isinstance(result, str):
                result = ProviderSnapshot(content=result or None)
            if not isinstance(result, ProviderSnapshot):
                return None
            text = result.content or ""
            return replace(
                result, bytes=result.bytes or len(text.encode("utf-8", errors="replace")),
                tokens=result.tokens if result.tokens > 0 else measure(text),
                fetched_at=result.fetched_at or time.time(),
            ), cost_ms

        except asyncio.TimeoutError:
            if cls._providers.get(meta.name) is not meta:
                return None
            cost_ms = (time.perf_counter() - start) * 1000
            cls._last_errors[meta.name] = f"timeout ({cost_ms:.0f}ms)"
            log(f"上下文提供者超时: {meta.name} ({cost_ms:.0f}ms)", "WARNING", tag="Provider")
            return None
        except Exception as exc:
            if cls._providers.get(meta.name) is meta:
                cls._last_errors[meta.name] = str(exc)
            log(f"上下文提供者异常: {meta.name} - {exc}", "DEBUG", tag="Provider")
            return None

    @classmethod
    def is_active(cls, meta: ProviderMeta) -> bool:
        """provider 是否处于注入活动状态。

        两道门控（均热读取，配置/启停变更即时生效）：
        1. 注入开关：声明 inject_key 且配置为 False → 停止采集与注入；
        2. 实体启停：声明 group 且分组内全部工具被禁用（实体目录中该分组
           同步消失）→ 停止采集与注入。启停事实的唯一权威是 EntityRegistry。
        """
        if meta.inject_key is not None:
            from core.config import get_config_bool
            if not get_config_bool(meta.inject_key, True):
                return False
        if meta.group is None:
            return True
        from core.entity import EntityRegistry
        return EntityRegistry.group_has_enabled_tools(meta.group)

    @classmethod
    def _match_scope(cls, scope_filter: Optional[str], scope: str) -> bool:
        """检查 scope 是否匹配 provider 的过滤规则。"""
        if scope_filter is None:
            return True
        if scope_filter.endswith("*"):
            return scope.startswith(scope_filter[:-1])
        return scope == scope_filter

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    @classmethod
    async def start_all(cls) -> None:
        """触发所有有 on_start 的 provider（bootstrap 末尾调用）。"""
        for meta in cls.get_all():
            if meta.instance is None:
                continue
            on_start = getattr(meta.instance, "on_start", None)
            if on_start is None:
                continue
            try:
                await on_start()
                log(f"上下文提供者已启动: {meta.name}", "DEBUG", tag="Provider")
            except Exception as exc:
                log(f"上下文提供者启动失败: {meta.name} - {exc}", "WARNING", tag="Provider")

    @classmethod
    async def stop_all(cls) -> None:
        """触发所有有 on_stop 的 provider（shutdown 时调用）。"""
        for meta in cls.get_all():
            if meta.instance is None:
                continue
            on_stop = getattr(meta.instance, "on_stop", None)
            if on_stop is None:
                continue
            try:
                await on_stop()
            except Exception as exc:
                log(f"上下文提供者停止失败: {meta.name} - {exc}", "DEBUG", tag="Provider")

    @classmethod
    async def tick_all(cls) -> None:
        """触发所有有 on_tick 的 provider（心跳 tick 时调用）。"""
        for meta in cls.get_all():
            if meta.instance is None:
                continue
            on_tick = getattr(meta.instance, "on_tick", None)
            if on_tick is None:
                continue
            try:
                await on_tick()
            except Exception as exc:
                log(f"上下文提供者 tick 失败: {meta.name} - {exc}", "DEBUG", tag="Provider")

    # ------------------------------------------------------------------
    # Web API 状态
    # ------------------------------------------------------------------

    @classmethod
    def get_status(cls, scope: str = "") -> Dict[str, Any]:
        """返回预算占用、峰值、每个 provider 的指标（供 Web API 使用）。

        收集按真实会话 scope 分桶（user_qq:xxx / reflect:xxx 等），Web 面板
        不带 scope：取全 scope 中时间最近的一次收集（读 "" 桶只会拿到
        陈旧/零值）；峰值取全 scope 历史最大。响应携带数据归属的 scope
        与收集时间，供面板标注。
        """
        # 静态预估：所有 provider 的 max_tokens 之和
        static_estimate = sum(m.max_tokens for m in cls._providers.values())

        if scope:
            effective_scope = scope
        else:
            # 全 scope 最近一次收集（无收集记录时回退 "" 桶）
            effective_scope = ""
            latest_ts = -1.0
            for s, info in cls._last_collect.items():
                ts = float(info.get("collected_at", 0))
                if ts >= latest_ts:
                    latest_ts, effective_scope = ts, s

        collect_info = cls._last_collect.get(effective_scope, {})
        current_used = collect_info.get("used_tokens", 0)
        requested = collect_info.get("requested", {})
        total_budget = collect_info.get("total_budget", DEFAULT_COLLECT_BUDGET)

        # 峰值：指定 scope 取其峰值；面板口径取全 scope 历史最大
        if scope:
            peak = cls._peak.get(scope, 0)
        else:
            peak = max(cls._peak.values(), default=0)

        # 每个 provider 的指标
        provider_metrics = []
        for meta in cls.get_all():
            last_content = cls._last_contents.get(meta.name)
            provider_metrics.append({
                "name": meta.name,
                "priority": meta.priority,
                "retention_priority": meta.retention_priority,
                "omitted_by_budget": meta.name in collect_info.get("omitted_providers", []),
                "requested_tokens": requested.get(meta.name, 0),
                "max_tokens": meta.max_tokens,
                "scope_filter": meta.scope_filter,
                "group": meta.group,
                "inject_key": meta.inject_key,
                "active": cls.is_active(meta),
                "description": meta.description,
                "tokens": 0,
                "bytes": 0,
                "cost_ms": 0.0,
                "ready": True,
                "fetched_at": 0.0,
                "last_error": cls._last_errors.get(meta.name, ""),
                "call_count": cls._call_counts.get(meta.name, 0),
                # 最近一次收集中是否实际注入了内容（False=已注册但未注入，如直播模式关闭）
                "injecting": False,
                "injected_at": 0.0,
                # 最近一次实际注入的正文（跨 scope 取最新，供面板展开查看）
                "last_content": last_content["content"] if last_content else None,
                "last_content_at": last_content["fetched_at"] if last_content else 0.0,
                "last_content_scope": last_content["scope"] if last_content else "",
            })

        # 用最近一次 collect 的 metrics 覆盖实际值
        last_metrics = cls._last_metrics.get(effective_scope, [])
        metrics_map = {m.name: m for m in last_metrics}
        for pm in provider_metrics:
            if pm["name"] in metrics_map:
                m = metrics_map[pm["name"]]
                pm["tokens"] = m.tokens
                pm["bytes"] = m.bytes
                pm["cost_ms"] = m.cost_ms
                pm["ready"] = m.ready
                pm["fetched_at"] = m.fetched_at
                # metrics 仅在实际产出内容时登记（provide 返回空/None 不在其中）
                pm["injecting"] = True
                pm["injected_at"] = m.fetched_at

        return {
            "total_budget": total_budget,
            "static_estimate": static_estimate,
            "current_used": current_used,
            "requested_tokens": sum(requested.values()),
            "peak_used": peak,
            "providers": provider_metrics,
            # 面板口径：数据归属的 scope 与该次收集时间（无收集记录时为空/0）
            "scope": effective_scope,
            "collected_at": float(collect_info.get("collected_at", 0)),
        }

    # ------------------------------------------------------------------
    # 清理（测试用）
    # ------------------------------------------------------------------

    @classmethod
    def reset(cls) -> None:
        """清空所有注册（测试用）。"""
        for task in cls._inflight.values():
            task.cancel()
        cls._inflight.clear()
        cls._providers.clear()
        cls._call_counts.clear()
        cls._last_errors.clear()
        cls._last_contents.clear()
        cls._last_metrics.clear()
        cls._last_collect.clear()
        cls._last_clips.clear()
        cls._peak.clear()


def context_provider(
    name: Optional[str] = None,
    priority: int = 50,
    max_tokens: int = 500,
    scope: Optional[str] = None,
    group: Optional[str] = None,
    inject_key: Optional[str] = None,
    retention_priority: int = 50,
) -> Callable:
    """装饰器：将类或函数注册为上下文提供者。

    PFC 每轮构建 volatile 层时拉取所有 provider 的最新快照，
    实体自行管理更新节奏（RunTimeline），PFC 只做被动拉取。

    类模式（有生命周期）::

        @context_provider(name="health", priority=10, max_tokens=200, group="system")
        class HealthWatcher:
            async def on_start(self):
                self._task = asyncio.create_task(self._collect_loop())

            async def provide(self, scope: str) -> Optional[ProviderSnapshot]:
                return self._snapshot  # 零 I/O，只读快照

            async def on_tick(self):       # 可选：心跳 tick 时触发
                ...

            async def on_stop(self):       # 可选：shutdown 时触发
                self._task.cancel()

    函数模式（无状态）::

        @context_provider(name="weather", priority=20)
        async def weather(scope: str) -> Optional[str]:
            return f"[天气] {await fetch_weather()}"

    Args:
        name: 提供者唯一标识（默认取类名/函数名）。
        priority: 注入位置（越小越靠前）。语义为变动率
            排序：快照越静态越小（靠前），含时间/秒计数等逐轮变化内容的实时
            快照越大（靠尾部动态区末尾）。段位：10-19 状态级 / 20-29 摘要级 /
            30-39 会话操作态势 / 40+ 实时快照（详见 core.context_provider.ProviderMeta）。
        max_tokens: 静态预估上限（Web 展示 + 预算告警参考）。
        retention_priority: 预算竞争优先级，越小越优先保留，默认 50。
        scope: 作用域过滤。None=全局；"webui:*"=前缀匹配；"webui:u123"=精确匹配。
        group: 所属工具分组（如 "ssh"）。声明后随实体启停联动：分组内全部
            工具被禁用时停止采集与注入，重新启用自动恢复；None 表示全局常驻。
            属于某个实体分组的 provider 应始终声明，否则关闭实体无法停止其注入。
        inject_key: 注入开关配置键（约定 ``<group>_context_inject``）。会产出
            注入内容的 provider 必须声明——配置为 False 时框架停止采集与注入
            （在 _is_active 层拦截，provide 内无需再手工检查）。声明后若该键
            尚未注册，装饰器自动以默认值 True 兜底注册进 ``entity/<group>``
            配置组（实体自行 register_configs 声明的更丰富定义优先，不被覆盖）；
            频道等不走 entity 配置组的 provider 直接传 ProviderMeta.inject_key。
    """
    def decorator(cls_or_func: Any) -> Any:
        provider_name = name or getattr(cls_or_func, "__name__", str(cls_or_func))
        provider_desc = getattr(cls_or_func, "__doc__", "") or ""

        if inject_key and group:
            # 注入开关兜底注册（实体未自行声明时），配置中心/实体配置 tab 自动出现
            from core.config import ConfigRegistry, register_configs_safe
            if ConfigRegistry.get_item(inject_key) is None:
                register_configs_safe({
                    f"entity/{group}": {
                        inject_key: {
                            "description": f"是否向 AI 上下文注入{provider_desc.strip().rstrip('。') or provider_name}",
                            "default": True,
                        },
                    },
                })

        if isinstance(cls_or_func, type):
            # 类模式：实例化后注册
            instance = cls_or_func()
            meta = ProviderMeta(
                name=str(provider_name),
                priority=priority,
                max_tokens=max_tokens,
                scope_filter=scope,
                group=group,
                inject_key=inject_key,
                instance=instance,
                description=provider_desc,
                retention_priority=retention_priority,
            )
            ContextProviderRegistry.register(meta)
            return cls_or_func
        else:
            # 函数模式
            meta = ProviderMeta(
                name=str(provider_name),
                priority=priority,
                max_tokens=max_tokens,
                scope_filter=scope,
                group=group,
                inject_key=inject_key,
                provide_fn=cls_or_func,
                description=provider_desc,
                retention_priority=retention_priority,
            )
            ContextProviderRegistry.register(meta)
            return cls_or_func

    return decorator
