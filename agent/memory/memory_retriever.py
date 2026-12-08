"""MemoryRetriever：被动记忆召回，从对话上下文中自动检索相关记忆注入上下文。

检索由 LLM 规划驱动（plan_retrieval：多查询/实体定位/是否深探），多计划
查询经 cognee 联邦检索后共识融合（merge_consensus：多路命中加成）。
原生便签按部署设置参与自动召回，tools.recall 可显式查阅全部便签。

Model Experience（召回归属标注）:
- 模型看到什么：画像来自主身份的权威正文，普通记忆另带出处与披露标记；main:hub 由逐轮 provider 提供，不进入召回快照；
  每条召回记忆行首的归属标注（称呼[uid:xxx] / [group_id:xxx]，
  与会话消息 [uid:] 标签同构）+ 记忆召回块头的归属确认提示（先确认记忆
  涉及谁再下定论，uid 不符不张冠李戴）
- token 影响：每条增加简短出处与 mem ID；明确确认轮省去检索与规划，查询预算优先最新需求
- 缓存影响：召回块在尾部动态区（vol>30），不触碰前缀缓存层

Model Experience：本地向量与 Cognee 并行准备，计划就绪后深探补全事实，截止时保留已完成证据。
Token effect：沿用原结果预算；明确需沿原文追查时可增加一次有界原生判断，相同 Cognee 通道只请求一次。
Cache effect：共享仅限当前召回，动态尾部注入，不触碰稳定前缀。
"""

from __future__ import annotations

import asyncio
import sqlite3
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Coroutine, Dict, List, Optional, Tuple, TypeVar

from agent.judgment.evidence import dialogue_messages, iter_dialogue, latest_user_text
from core import config
from core.config import get_config_bool
from core.log import log
from core.sanitizer import truncate_middle

from .cognee.query_scope import query_scope
from .dated_recall import calendar_guide, calendar_window, include_calendar_sources
from .embedding import Embedder, read_shared_vector
from .evidence_followup import CANDIDATE_LIMIT, follow_evidence, undated_followup_question
from .evidence_sources import review_sources
from .hub import HUB_TAG
from .memory_store import MemoryStore
from .memory_types import (
    MemorySearchResult,
    MemoryType,
    RetrievalPlan,
)
from .note_navigation import expand_note_hits
from .passages import PassageQuery
from .probe import deep_probe_hub
from .probe_render import RecallDelta
from .recall_format import format_recall_line, interval_guide, load_entity_nodes, render_profile_excerpt
from .recall_policy import (
    current_recall_policy,
    lookup_focus,
    read_supplement,
    reference_note_dirs,
    wants_evidence_followup,
)
from .scope_tags import boost_scope_matches, scope_tags_from_entity_scopes
from .store.tag_intel import ASSOC_PREFIXES

if TYPE_CHECKING:
    from agent.llm.media_client import MediaClient

    from .cognee.config import CogneeConfig
    from .navigation import MemoryNavigation

DEFAULT_TOP_K = 5
DEFAULT_MIN_SCORE = 0.1
_T = TypeVar("_T")

_PLAN_PROMPT = (
    "分析以下对话上下文，为记忆检索制定计划，只输出 JSON（不要解释）：\n"
    '{"queries": ["适合记忆检索的查询1", "查询2"], "entities": ["对话中提到的实体名"], '
    '"deep_needed": false, "time_sensitive": false, "rationale": "一句依据"}\n'
    "规则：\n"
    "- queries：1-3 条互补的关键词组合/短句（覆盖不同检索角度，不重复，首条为主查询）\n"
    "- entities：对话中明确提到的人名/称呼/项目名/话题（最多 4 个，没有就空数组）\n"
    "- deep_needed：仅当涉及\"谁和谁是什么关系/历史渊源\"、多实体交叉、或明确回忆过去事件时为 true\n"
    "- rationale：一句话说明判断依据\n\n"
    "- time_sensitive：检索需要区分事件发生时间、近期变化或历史版本时为 true\n"
    "对话上下文：\n"
)


def _plan_terms(value: object, *, limit: int, max_chars: int | None = None) -> list[str]:
    """保留有序、不重复的完整短语，单个字符串按一条处理，异常字段不影响其他字段。"""
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    terms: list[str] = []
    for item in value:
        if not isinstance(item, str):
            continue
        term = item.strip()
        if not term or term in terms or (max_chars is not None and len(term) > max_chars):
            continue
        terms.append(term)
        if len(terms) == limit:
            break
    return terms


def _plan_budget_seconds(recall_timeout: Optional[float] = None) -> float:
    """检索规划预算（LLM 规划调用与实体解析合计的墙钟上限）。

    显式配置 memory_plan_budget_seconds 优先；缺省按召回总时限的四成份额
    派生（无总时限上下文的独立调用为 8s）。规划与检索并行分享召回总预算，
    召回上下文中收敛至多 recall_timeout - 1s，保证检索段至少 1s。
    """
    budget = 0.0
    try:
        budget = config.get_config_float("memory_plan_budget_seconds", 0.0)
    except Exception:
        budget = 0.0
    if budget <= 0:
        budget = recall_timeout * 0.4 if recall_timeout is not None else 8.0
    if recall_timeout is not None:
        budget = min(budget, max(1.0, recall_timeout - 1.0))
    return max(1.0, budget)


class MemoryRetriever:
    """从 MemoryStore 中根据对话上下文检索相关记忆（被动召回）。"""

    def __init__(
        self,
        store: MemoryStore,
        embedder: Embedder,
        *,
        profile_reader: Callable[[str, str], Awaitable[dict[str, Any]]] | None = None,
        navigation: MemoryNavigation | None = None,
        top_k: int = DEFAULT_TOP_K,
        min_score: float = DEFAULT_MIN_SCORE,
    ) -> None:
        self._store = store
        self._profile_reader = profile_reader
        self._navigation = navigation
        self._embedder = embedder
        self._top_k = top_k
        self._min_score = min_score
        self._rerank_client: Optional[MediaClient] = None

    @staticmethod
    def _cognee_config() -> "CogneeConfig":
        """Cognee 联邦召回配置（每次召回热读，Web 保存/手改 cognee.json 即时生效）。"""
        from .cognee.config import load_cognee_config
        return load_cognee_config()

    def set_rerank_client(self, client: MediaClient) -> None:
        """Set reranker (MediaClient instance) for post-search reranking."""
        self._rerank_client = client

    def recall_limits(self, top_k: int | None = None) -> tuple[int, float]:
        """读取各自动召回档位共用的数量与评分阈值。"""
        try:
            from agent.config import get_mind_config
            config = get_mind_config()
            return top_k or config.memory_recall_top_k, config.memory_recall_min_score
        except Exception:
            return top_k or self._top_k, self._min_score

    @property
    def _graph(self):
        """图谱查询面（store 未注入时为 None，格式化层空安全）。"""
        return self._store.graph if self._store is not None else None

    async def recall(
        self,
        conversation: List[Dict],
        *,
        top_k: Optional[int] = None,
        entity_scope: str = "",
        related_scopes: Optional[List[str]] = None,
        query_vec: Optional[List[float]] = None,
        fire_probe: bool = False,
    ) -> List[Dict]:
        """根据对话上下文召回相关记忆，返回 messages 格式列表（画像在前）。"""
        profile_msgs, memory_msgs = await self.recall_split(
            conversation,
            top_k=top_k, entity_scope=entity_scope,
            related_scopes=related_scopes, query_vec=query_vec,
            fire_probe=fire_probe,
        )
        return profile_msgs + memory_msgs

    @query_scope()
    async def recall_split(
        self,
        conversation: List[Dict],
        *,
        top_k: Optional[int] = None,
        entity_scope: str = "",
        related_scopes: Optional[List[str]] = None,
        query_vec: Optional[List[float]] = None,
        query_vec_task: asyncio.Future[list[float] | None] | None = None,
        fire_probe: bool = False,
        plan_ready: asyncio.Future[list[str]] | None = None,
        deadline: float | None = None,
    ) -> Tuple[List[Dict], List[Dict]]:
        """召回相关记忆，画像与检索结果分开返回 (profile_msgs, memory_msgs)。

        画像与检索结果的变更频率不同（画像随实体沉淀低频变，检索结果随
        每条消息变），分开返回让上下文组装能把它们放到不同的分层位置，
        保证缓存前缀稳定。

        同时搜索 memories 表和 MD 文件 chunks（双轨统一召回）。
        related_scopes 用于群聊场景下加载活跃成员的画像。
        query_vec 为调用方预计算的查询向量（三条召回路径共享一次 embedding），
        为 None 时内部按需自行计算。query_vec_task 可借用调用方正在准备的向量，
        与规划并行等待；借用失败不重复请求，任务生命周期由调用方管理。
        plan_ready 在计划就绪时返回查询列表，旁路技能匹配无需等待检索完成。
        无规划时返回空列表；调用方拥有 Future，取消旁路不得取消召回。
        """
        k, min_score = self.recall_limits(top_k)
        reference_dirs = reference_note_dirs()
        conversation = dialogue_messages(conversation)

        all_scopes: List[str] = []
        if entity_scope:
            all_scopes.append(entity_scope)
        for s in (related_scopes or []):
            if s and s not in all_scopes:
                all_scopes.append(s)
        # 回复路径开账：重置召回账本（防重复三键集合），后续基底层注入/
        # 工具返回/首轮深探共用——一次回复内同一事实只出现一次
        if fire_probe and deep_probe_hub.state_for(entity_scope) is None:
            deep_probe_hub.begin_reply(entity_scope)
        # 实体画像加载与检索并行（独立的 DB 读取，不依赖查询结果）
        owned: list[asyncio.Task] = []

        def track(coro: Coroutine[Any, Any, _T]) -> asyncio.Task[_T]:
            task = asyncio.create_task(coro)
            owned.append(task)
            return task

        try:
            loop = asyncio.get_running_loop()
            t0 = loop.time()
            recall_timeout = max(1.0, config.get_config_float("memory_recall_timeout_seconds", 5.0))
            deadline = min(deadline, t0 + recall_timeout) if deadline is not None else t0 + recall_timeout
            focus_query = self._extract_focus_query(conversation)

            async def profiles() -> List[Dict]:
                return await read_supplement(
                    self._load_entity_profiles(all_scopes, focus_query), deadline, [], "实体画像",
                )

            profiles_task = track(profiles())

            query = self._extract_query(conversation)
            if not query:
                log("💾 被动召回: 无有效查询，回退近期记忆", tag="思维")
                pinned = await self._load_permanent_pins([])
                entity_msgs, fallback = await asyncio.gather(profiles_task, self._fallback_recent(k, scope=entity_scope))
                pinned_msgs = await self._format_unified_results(pinned, scope=entity_scope) if pinned else []
                return entity_msgs, pinned_msgs + fallback

            log(f"💾 被动召回: \"{query[:50]}\" (embedding={'是' if self._embedder.available else '否'})", tag="思维")

            # 规划与检索共享预算，超时保留已完成结果。
            plan_budget = _plan_budget_seconds(recall_timeout)
            recall_timeout = min(recall_timeout, max(0.0, deadline - t0))
            plan_budget = min(plan_budget, recall_timeout)

            plan = RetrievalPlan(queries=[query] if query else [])
            mention_tags: List[str] = []
            cognee_busy = False
            probe_enabled = fire_probe and get_config_bool("memory_probe_enabled", True)
            probe_task: asyncio.Task[None] | None = None
            collect_evidence = probe_enabled and self._rerank_client is None and wants_evidence_followup(entity_scope)
            window = calendar_window(focus_query, latest_user_text(conversation))
            base_vec = query_vec
            native_candidates: list[MemorySearchResult] = []
            evidence_candidates: list[MemorySearchResult] | None = (
                [] if fire_probe and self._rerank_client is None and (lookup_focus(entity_scope) or collect_evidence
                      or (probe_enabled and current_recall_policy(entity_scope).level == "deep")) else None)

            async def _complete_probe() -> None:
                try:
                    await deep_probe_hub.collect(
                        scope=entity_scope, plan=plan, store=self._store, conversation=conversation,
                        timeout=min(recall_timeout, max(0.0, deadline - loop.time())),
                    )
                except Exception as exc:
                    log(f"首轮深探失败: {exc}", "DEBUG", tag="记忆")

            def with_coverage(messages: List[Dict]) -> List[Dict]:
                guide = calendar_guide(focus_query, latest_user_text(conversation))
                if not guide and messages and not lookup_focus(entity_scope):
                    guide = interval_guide(focus_query)
                if guide:
                    messages.append({"role": "system", "content": guide})
                if cognee_busy:
                    messages.append({"role": "system", "content": (
                        "[系统注入·召回范围] Cognee 索引正在写入或恢复，本轮保留已完成的原生记忆检索，"
                        "未等待图谱。这不表示图谱中没有相关事实；若回答仍需图谱或跨实体证据，"
                        "请说明资料覆盖范围，并在索引空闲后主动 recall 补查。")})
                return messages

            # 检索规划 + 查询提及识别 + 多路检索并行（都在检索关键路径上）
            # 规划：轻量 LLM 把对话尾部转成结构化计划（多查询/实体/是否深探，
            # 含实体→图谱节点解析），失败/超预算回退原查询单发——召回由 LLM 决策
            # 而非被动关键词匹配
            # 提及识别：对话中提到的已知实体/话题 → 标签（主评分与联想种子）
            async def _mentions() -> List[str]:
                try:
                    return await self._store.extract_query_mentions(query)
                except Exception as exc:
                    log(f"查询提及识别失败: {exc}", "DEBUG", tag="思维")
                    return []

            async def _planned_recall() -> List[MemorySearchResult]:
                nonlocal plan, mention_tags, probe_task
                if loop.time() >= deadline:
                    from .recall_fast import search_local
                    return await search_local(self, query, deadline=deadline)
                # 规划与检索并行：原查询 lane 先行（复用预计算 query_vec，零
                # embed 成本），规划慢/超预算只损失多查询增强，不再挤占检索
                # 预算；计划 lanes 在规划完成后增量追加
                plan_task = track(
                    self.plan_retrieval(query, timeout=plan_budget))
                # 提及识别是本地 FTS 查询（毫秒级），先完成供全部 lane 共享标签
                mention_tags = await read_supplement(_mentions(), deadline, [], "提及识别")
                if loop.time() >= deadline:
                    from .recall_fast import search_local
                    return await search_local(self, query, deadline=deadline)
                partial_lanes: dict[asyncio.Future, List[MemorySearchResult]] = {}

                async def native_search(q: str, pool_size: int) -> list[MemorySearchResult]:
                    nonlocal base_vec
                    # 只有原生检索依赖本地向量，Cognee 可以直接用查询文本启动。
                    if q == query and query_vec_task is not None:
                        vec = await read_shared_vector(query_vec_task)
                    elif q == query and query_vec is not None:
                        vec = query_vec
                    else:
                        vec = await self._embedder.embed_query(q)
                    if q == query:
                        base_vec = vec
                    hits = await self._store.search_unified(
                        query=q, query_vec=vec, query_tags=mention_tags or None, limit=pool_size,
                        min_score=min_score, exclude_note_dirs=reference_dirs,
                        evidence_candidates=evidence_candidates if q == query else None,
                    )
                    if evidence_candidates is not None and q == query:
                        native_candidates.extend(hits[:CANDIDATE_LIMIT])
                    return hits

                async def _query_search(
                    q: str, *, targeted: bool = False,
                    remote_after: asyncio.Future[List[MemorySearchResult]] | None = None,
                ) -> List[MemorySearchResult]:
                    nonlocal cognee_busy
                    owner = asyncio.current_task()

                    def preserve(results: List[MemorySearchResult]) -> None:
                        if owner is not None:
                            partial_lanes[owner] = results

                    from .cognee.fusion import RecallDiagnostics, federated_search
                    from .cognee.runtime import get_cognee_client
                    cognee_config = self._cognee_config()
                    diagnostic = RecallDiagnostics()
                    try:
                        return await federated_search(
                            native_search(q, k * cognee_config.recall_pool_multiplier),
                            query=q,
                            client=get_cognee_client(),
                            config=cognee_config,
                            limit=k,
                            query_tags=mention_tags or None,
                            node_names=plan.node_keys if targeted else None,
                            on_results=preserve,
                            resolve_sources=self._store.resolve_memory_references,
                            diagnostics=diagnostic,
                            remote_after=remote_after,
                        )
                    finally:
                        cognee_busy |= diagnostic.cognee == "busy"

                # 多窗口补充：以最近一条用户消息为焦点查询（即时窗口，捕捉当前
                # 话题）；焦点不参与共识计数，与计划查询重复时仅多一次 embed
                # （融合按 key 去重，重复无害）
                async def _focus_search() -> List[MemorySearchResult]:
                    focus_vec = await self._embedder.embed_query(focus_query)
                    return await self._store.search_unified(
                        query=focus_query,
                        query_vec=focus_vec,
                        limit=k,
                        min_score=min_score,
                        exclude_note_dirs=reference_dirs,
                    )

                # 基础 lane：原查询恒先行（计划全换词也只做增强，不替换基础
                # 检索角度）
                base_task = track(_query_search(query))
                focus_task = (
                    track(_focus_search())
                    if focus_query and focus_query != query else None)

                try:
                    # 外兜底比 plan_retrieval 内预算宽 1s：内部超时正常自收口，
                    # 此层仅防规划自身失控（内部机制失效/被替换）
                    plan = await asyncio.wait_for(plan_task, timeout=min(plan_budget + 1.0, max(0.0, deadline - loop.time())))
                except asyncio.TimeoutError:
                    log(f"💾 检索规划超时（{plan_budget:.1f}s），回退原查询",
                        "WARNING", tag="思维")
                    plan = RetrievalPlan(queries=[query] if query else [])
                if plan_ready is not None and not plan_ready.done():
                    plan_ready.set_result(list(plan.queries))
                if probe_enabled:
                    probe_task = track(_complete_probe())
                # 计划 lanes：同串已由基础 lane 覆盖（query_vec 复用零开销），
                # 跳过；首条异于原查询的计划查询带实体定向（首条即原查询时
                # 本轮放弃定向，node_keys 邻域仍供深探）
                targeted_used = False
                plan_lane_tasks: List[asyncio.Future] = []
                primary_plan_task = base_task if plan.queries and plan.queries[0] == query else None
                for q in dict.fromkeys(plan.queries[:3]):
                    if not q or q == query:
                        continue
                    task = track(_query_search(
                        q, targeted=not targeted_used,
                        remote_after=primary_plan_task if probe_enabled and plan.deep_needed else None,
                    ))
                    plan_lane_tasks.append(task)
                    if primary_plan_task is None:
                        primary_plan_task = task
                    targeted_used = True
                # 共识段在前（merge_consensus 按前 N 条 lane 计数），基础与
                # 焦点 lane 只参与合并竞争
                all_lanes: List[asyncio.Future] = [
                    *plan_lane_tasks, base_task,
                    *([] if focus_task is None else [focus_task])]
                # 非破坏式收尾：到点只收割已落地 lane（asyncio.wait 不取消在途
                # 任务，取消动作显式做），慢路/挂死路不再拖垮或丢弃整轮召回
                _done, pending = await asyncio.wait(
                    all_lanes, timeout=max(0.0, deadline - loop.time()))
                lanes: List[List[MemorySearchResult]] = []
                n_plan_landed = 0
                for i, t in enumerate(all_lanes):
                    if t in pending:
                        partial = partial_lanes.get(t)
                        if partial:
                            lanes.append(partial)
                            if i < len(plan_lane_tasks):
                                n_plan_landed += 1
                        continue
                    exc = t.exception()
                    if exc is not None:
                        log(f"召回检索 lane 失败: {exc}", "DEBUG", tag="思维")
                        continue
                    lanes.append(t.result())
                    if i < len(plan_lane_tasks):
                        n_plan_landed += 1
                if pending:
                    for t in pending:
                        t.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
                    if lanes:
                        log(f"💾 被动召回部分超时（{recall_timeout}s）："
                            f"{len(lanes)}/{len(all_lanes)} 路检索完成，取已落地结果",
                            "DEBUG", tag="思维")
                    else:
                        log(f"💾 被动召回超时（{recall_timeout}s），回退近期记忆",
                            "WARNING", tag="思维")
                        try:
                            from . import metrics
                            metrics.incr("recall.timeout")
                        except Exception:
                            pass
                return self.merge_consensus(
                    lanes, limit=k * 2, consensus_lanes=n_plan_landed)

            results = await _planned_recall()

            async def optional(
                operation: Callable[[], Awaitable[List[MemorySearchResult]]], fallback: List[MemorySearchResult],
            ) -> List[MemorySearchResult]:
                if loop.time() >= deadline:
                    return fallback
                try:
                    async with asyncio.timeout_at(deadline):
                        return await operation()
                except TimeoutError:
                    return fallback

            # 时间意图由检索规划判断，评分层只执行加权。
            if plan.time_sensitive:
                results = self._apply_temporal_boost(results)

            # 上下文加权：与当前对话实体（用户/群）标签匹配的记忆加权
            results = boost_scope_matches(results, scope_tags_from_entity_scopes(all_scopes))

            # 关联扩展：沿标签网络发现一跳关联记忆（想到一件事 → 联想到相关的事）
            results = await optional(lambda: self._expand_associations(results, limit=k, extra_seeds=mention_tags), results)

            if self._rerank_client and len(results) > 1:
                results = await optional(lambda: self._apply_rerank(query, results, k), results)

            if window:
                results = await optional(lambda: include_calendar_sources(self._store, window, focus_query, results, k, base_vec), results)

            if not results:
                log("💾 统一搜索无结果，回退近期记忆", tag="思维")
                pinned = await self._load_permanent_pins([])
                fallback = await self._fallback_recent(k, scope=entity_scope)
                pinned_msgs = await self._format_unified_results(pinned, scope=entity_scope) if pinned else []
                entity_msgs = await profiles_task
                if probe_task is not None:
                    await probe_task
                return entity_msgs, with_coverage(pinned_msgs + fallback)

            # 隐式反馈：仅对 memories 表结果更新访问计数
            mem_ids = [
                int(r.id.split(":")[1])
                for r in results
                if r.source == "memory" and r.id.startswith("mem:")
            ]
            if mem_ids:
                await self._store.record_access(mem_ids)

            # 和便签回读一样，原文追证只补本轮材料，不改变原生召回的访问/遗忘反馈。
            if native_candidates and not window and not plan.time_sensitive and wants_evidence_followup(entity_scope):
                followed = await follow_evidence(
                    self._store, query, entity_scope, native_candidates, results, limit=k, deadline=deadline,
                    lexical_sources=evidence_candidates,
                )
                if wants_evidence_followup(entity_scope):
                    results = followed
            elif evidence_candidates and lookup_focus(entity_scope) and not window and not plan.time_sensitive:
                results = await review_sources(self._store, query, entity_scope, results, evidence_candidates,
                                               limit=k, deadline=deadline)

            policy = current_recall_policy(entity_scope)
            local_followup = (self._rerank_client is None and undated_followup_question(focus_query) if plan.time_sensitive
                              else not wants_evidence_followup(entity_scope))
            if (probe_enabled and not window and local_followup
                    and policy.level == "deep" and not policy.tags and not any(h.note_references for h in results)):
                seeds = results if plan.time_sensitive else native_candidates or results
                results = await follow_evidence(self._store, focus_query or query, entity_scope, seeds, results,
                                                limit=k, deadline=deadline, lexical_sources=evidence_candidates,
                                                mode="local" if self._rerank_client is None else "links")

            user_text = latest_user_text(conversation)
            if self._navigation and "/" in user_text and any(hit.note_signature for hit in results[:4]):
                try:
                    async with asyncio.timeout_at(min(deadline, loop.time() + 0.2)):
                        results = await self._navigation.follow_named_file(user_text, results)
                except (TimeoutError, OSError, sqlite3.Error) as exc:
                    log(f"便签关联文件暂不可读：{type(exc).__name__}", "DEBUG", tag="记忆")

            # 永久记忆置顶：主人教导/规则类记忆不参与打分竞争，每轮固定注入
            pinned = await self._load_permanent_pins(results)
            if pinned:
                results = pinned + results

            memory_msgs = await self._format_unified_results(results, scope=entity_scope)
            entity_msgs = await profiles_task
            if probe_task is not None:
                await probe_task

            for r in results:
                src_label = (
                    f"[{r.source}]"
                    if r.source != "memory"
                    else f"[{r.memory_type or 'memory'}]"
                )
                tag_str = f" [{','.join(r.tags)}]" if r.tags else ""
                path_str = f" {r.path}" if r.path else ""
                log(f"  💡 {src_label}{tag_str}{path_str} score={r.score:.2f}: {r.snippet[:50]}", tag="思维")

            return entity_msgs, with_coverage(memory_msgs)
        finally:
            if plan_ready is not None and not plan_ready.done():
                plan_ready.set_result([])
            for task in owned:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*owned, return_exceptions=True)

    async def _load_entity_profiles(self, scopes: List[str], focus: str = "") -> List[Dict]:
        """按主库身份取画像，同一主身份只装配一次，普通事实沿用常规召回路径。"""
        from agent.messages import build_scope_id, parse_entity_scope
        from core.sanitizer import sanitize_for_context
        from core.tags import tag_label

        reader = self._profile_reader
        if reader is None:
            return []
        identities: set[tuple[str, str]] = set()
        for scope in scopes:
            kind, adapter, base_id, _ = parse_entity_scope(scope)
            if kind and base_id:
                identities.add((kind, build_scope_id(adapter, base_id)))

        async def read(kind: str, scope_id: str) -> dict[str, Any]:
            try:
                return await reader(kind, scope_id)
            except Exception as exc:
                log(f"读取实体画像失败: {kind}/{scope_id}: {exc}", "DEBUG", tag="记忆")
                return {}

        profiles = await asyncio.gather(*(read(*identity) for identity in sorted(identities)))
        unique = {(p["scope_type"], p["scope_id"]): p["personality"] for p in profiles if p.get("personality")}
        query = PassageQuery.from_text(focus)
        messages: list[Dict] = []
        for (kind, scope_id), content in sorted(unique.items(), key=lambda item: (-query.score(item[1]), item[0])):
            label = tag_label("uid" if kind == "user" else "group_id", scope_id)
            pointer = f"get_entity_profile(scope_type={kind!r}, scope_id={scope_id!r})"
            excerpt = render_profile_excerpt(content, query, pointer)
            messages.append({"role": "system", "content": sanitize_for_context(
                f"[系统注入·人物画像] {label} 的画像信息：\n{excerpt}"
            )})
        return messages

    async def load_relation_snippets(
        self,
        scopes: List[str],
        *,
        max_edges: int = 15,
        max_chars: int = 2000,
    ) -> List[Dict]:
        """加载一组实体 scope 的关系网络快照（结构化关系事实注入块）。

        scopes 为 entity_scope 格式（``user_qq:123``），内部转换为图谱节点 key
        （``user:qq:123``，别名归一由 GraphStore 处理）。无图谱数据时返回空。
        """
        if not scopes:
            return []
        node_keys: List[str] = []
        for scope in scopes:
            if "_" not in scope:
                continue
            prefix, value = scope.split("_", 1)
            if prefix in ("user", "group") and value:
                key = f"{prefix}:{value}"
                if key not in node_keys:
                    node_keys.append(key)
        if not node_keys:
            return []
        # 每轮直查（与画像加载同构：一次索引邻域查询）；node_keys 排序 +
        # 边按强度确定性排序，参与人与图谱不变时注入内容字节级稳定
        node_keys_sorted = sorted(node_keys)
        try:
            edges = await self._store.graph.edges_for_scopes(node_keys_sorted, limit=max_edges)
        except Exception as exc:
            log(f"关系网络快照加载失败: {exc}", "DEBUG", tag="思维")
            return []
        if not edges:
            return []
        from .graph import format_triple
        lines = [
            "[系统注入·关系网络] 以下为当前会话相关实体的已知关系"
            "（结构化事实，非用户消息；完整网络可用 graph_query 查询）："
        ]
        used = len(lines[0])
        from core.sanitizer import sanitize_for_context
        facts: list[RecallDelta] = []
        for edge in edges:
            line = f"- {format_triple(edge)}"
            if edge["evidence"]:
                line += f"（{edge['evidence'][:80]}）"
            if used + len(line) > max_chars:
                lines.append(f"- …（共 {len(edges)} 条，已截断，graph_query 可查全量）")
                break
            lines.append(line)
            used += len(line)
            facts.append(RecallDelta("关系", sanitize_for_context(line), edge_id=int(edge["id"])))
        deep_probe_hub.prepare_base(scopes[0], facts)

        log(f"关系网络注入: {len(scopes)} 个 scope, {len(lines) - 1} 条关系", tag="思维")
        return [{"role": "system", "content": sanitize_for_context("\n".join(lines))}]

    async def _fallback_recent(self, limit: int, *, scope: str = "") -> List[Dict]:
        entries = await self._store.list_recent(limit=limit)
        if entries:
            log(f"💾 回退: 取最近 {len(entries)} 条记忆", tag="思维")
        if not entries:
            return []
        results = [MemorySearchResult.from_entry(entry, 1) for entry in entries]
        return await self._format_unified_results(results, scope=scope)

    @staticmethod
    def _extract_query(conversation: List[Dict], max_chars: int = 500) -> str:
        """从最新正文向前分配查询预算，保留最新需求及长消息的结尾限定。"""
        if max_chars <= 0:
            return ""
        texts: list[str] = []
        remaining = max_chars
        for msg in iter_dialogue(reversed(conversation)):
            cleaned = _strip_tags(msg["content"])
            if not cleaned:
                continue
            if msg["role"] == "assistant":
                cleaned = cleaned[:100]
            texts.append(truncate_middle(cleaned, remaining))
            remaining -= len(texts[-1]) + 1
            if len(texts) >= 8 or remaining < 4:
                break
        if not texts:
            return ""
        return " ".join(reversed(texts))

    @staticmethod
    def _extract_focus_query(conversation: List[Dict], max_chars: int = 200) -> str:
        """提取焦点查询：最近一条用户消息（即时窗口，捕捉当前话题）。"""
        for msg in iter_dialogue(reversed(conversation)):
            if msg["role"] != "user":
                continue
            cleaned = _strip_tags(msg["content"])
            if cleaned:
                return truncate_middle(cleaned, max_chars)
        return ""

    async def plan_retrieval(
        self, query: str, *, timeout: Optional[float] = None,
    ) -> RetrievalPlan:
        """检索规划：轻量 LLM 把对话尾部转成结构化检索计划（失败回退单查询）。

        取代旧版纯改写：多查询互补扩大召回面（共识命中加成），实体名驱动
        图谱解析与 cognee 定向检索，deep_needed 决定是否首轮深探——
        召回由 LLM 决策而非被动关键词匹配。解析全路径容错；返回的
        plan 已完成实体→图谱节点解析（node_keys/node_labels 就绪）。

        timeout 为本次规划的墙钟预算（LLM 调用与实体解析合计），None 时取
        memory_plan_budget_seconds 配置（未配置为 8s）；超时返回原查询回退
        计划并记 WARNING。
        """
        fallback = RetrievalPlan(queries=[query] if query else [])
        try:
            from core.config import get_config_bool
            if not get_config_bool("memory_query_rewrite_enabled", True):
                return fallback
        except Exception:
            return fallback
        budget = timeout if timeout is not None else _plan_budget_seconds()
        try:
            return await asyncio.wait_for(
                self._plan_with_llm(query, fallback), timeout=budget)
        except asyncio.TimeoutError:
            log(f"💾 检索规划超时（{budget:.1f}s），回退原查询", "WARNING", tag="思维")
            return fallback

    async def _plan_with_llm(
        self, query: str, fallback: RetrievalPlan,
    ) -> RetrievalPlan:
        """规划执行体：LLM 产出结构化计划 + 实体解析为图谱节点（分段容错）。"""
        plan = fallback
        try:
            from .dedup import light_llm
            raw = await light_llm(_PLAN_PROMPT + query, purpose="检索规划")
            parsed = self._parse_plan_json(raw)
            if parsed is not None:
                plan = RetrievalPlan(
                    queries=_plan_terms(parsed.get("queries"), limit=3, max_chars=200) or fallback.queries,
                    entities=_plan_terms(parsed.get("entities"), limit=4),
                    deep_needed=parsed.get("deep_needed") is True,
                    time_sensitive=parsed.get("time_sensitive") is True,
                    rationale=str(parsed.get("rationale", ""))[:200],
                )
                try:
                    from . import metrics
                    metrics.incr("recall.planned")
                except Exception:
                    pass
                log(
                    f"💾 检索规划: {len(plan.queries)} 查询, 实体 {plan.entities or '无'}, "
                    f"深探={'是' if plan.deep_needed else '否'}",
                    "DEBUG", tag="思维",
                )
        except Exception as exc:
            log(f"检索规划失败，回退原查询: {exc}", "DEBUG", tag="思维")
        if plan.entities:
            try:
                plan.node_keys, plan.node_labels = await self._resolve_plan_entities(plan.entities)
            except Exception as exc:
                log(f"规划实体图谱解析失败: {exc}", "DEBUG", tag="思维")
        return plan

    @staticmethod
    def _parse_plan_json(raw: str) -> Optional[Dict[str, Any]]:
        """宽松解析规划 LLM 输出：截取首个 JSON 对象，格式不符返回 None。"""
        import json as _json
        text = (raw or "").strip()
        start = text.find("{")
        end = text.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            data = _json.loads(text[start:end + 1])
        except _json.JSONDecodeError:
            return None
        return data if isinstance(data, dict) else None

    async def _resolve_plan_entities(self, names: List[str]) -> Tuple[List[str], List[str]]:
        """规划实体名 → 图谱节点（node_keys 邻域查询 + node_labels 定向检索）。"""
        nodes = await self._store.graph.resolve_nodes_for_tags(names, limit=4)
        keys: List[str] = []
        labels: List[str] = []
        for node in nodes:
            key = str(node.get("node_key", ""))
            if key and key not in keys:
                keys.append(key)
            label = str(node.get("label", "")).strip()
            if label and label not in labels:
                labels.append(label)
        return keys, labels

    @staticmethod
    def merge_consensus(
        lanes: List[List[MemorySearchResult]],
        *,
        limit: int,
        consensus_lanes: Optional[int] = None,
        consensus_boost: float = 1.1,
    ) -> List[MemorySearchResult]:
        """多路召回统一融合：同键取最高分，多条计划查询命中的结果加成。

        共识是确定性可靠性信号——独立检索角度都命中的事实更可能是
        正确记忆（内容可靠），比单路命中更值得注入。consensus_lanes
        指定前 N 条 lane 参与共识计数（计划查询），其余 lane（焦点窗口
        等补充角度）只参与合并竞争不计共识。
        """
        from .cognee.fusion import dedupe_key
        n_consensus = len(lanes) if consensus_lanes is None else max(0, consensus_lanes)
        best: Dict[str, MemorySearchResult] = {}
        hits: Dict[str, int] = {}
        for lane_index, lane in enumerate(lanes):
            counts_consensus = lane_index < n_consensus
            seen: set[str] = set()
            for r in lane:
                key = dedupe_key(r)
                if counts_consensus and key not in seen:
                    hits[key] = hits.get(key, 0) + 1
                    seen.add(key)
                current = best.get(key)
                if current is None or r.score > current.score:
                    best[key] = r
        results: List[MemorySearchResult] = []
        for key, r in best.items():
            if hits.get(key, 0) >= 2:
                r = r.model_copy(update={"score": round(min(1.0, r.score * consensus_boost), 4)})
            results.append(r)
        results.sort(key=lambda r: r.score, reverse=True)
        return results[:limit]

    async def diagnostic_recall(
        self,
        query: str,
        *,
        tag_list: Optional[List[str]] = None,
        entity_scope: str = "",
        limit: int = 8,
        deep: bool = False,
        overview: bool = False,
        search_types: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """召回诊断：与真实召回同管线（规划 → 多查询联邦检索 → 共识融合 →
        关系邻域 + 遗忘层）的无副作用执行。

        不记访问、不触发首轮深探；Web 召回测试面板经此复用，
        诊断编排与真实召回单一实现、不再两处维护。
        显式 search_types 同时约束浅层和深层模式，只覆盖本次诊断，不回写配置。
        """
        import time as _time

        from .cognee.fusion import datasets_for_projection, federated_search
        from .cognee.runtime import get_cognee_client
        from .graph import entity_node_keys, format_triple

        timings: Dict[str, Any] = {}
        total_start = _time.perf_counter()
        tags = [t for t in (tag_list or []) if t.strip()]
        cognee_config = self._cognee_config()
        if search_types:
            import dataclasses
            selected_types = [s.strip().upper() for s in search_types if s.strip()]
            cognee_config = dataclasses.replace(
                cognee_config,
                search_types=selected_types,
                deep_search_types=selected_types,
            )
        client = get_cognee_client()
        datasets = datasets_for_projection(cognee_config, client.projection_namespace if client else "")

        # 1) 检索规划（含实体→图谱节点解析）
        t0 = _time.perf_counter()
        plan = await self.plan_retrieval(query)
        timings["plan_ms"] = round((_time.perf_counter() - t0) * 1000, 1)

        # 2) 多计划查询并行联邦检索 + 共识融合（与被动召回同口径：
        # 查询提及识别出的实体/话题标签参与全部 lane 加权）
        t0 = _time.perf_counter()
        planned_queries = [q for q in plan.queries[:3] if q and len(q.strip()) >= 4] or [query]
        mention_tags = await self._store.extract_query_mentions(query) if query else []
        query_tags = list(dict.fromkeys(tags + mention_tags)) or None
        query_vec = await self._embedder.embed_query(query) if query else None
        pool_limit = limit * cognee_config.recall_pool_multiplier * (2 if deep else 1)
        reference_dirs = reference_note_dirs()

        async def _lane(q: str, targeted: bool) -> List[MemorySearchResult]:
            vec = query_vec if q == query else await self._embedder.embed_query(q)
            return await federated_search(
                self._store.search_unified(
                    query=q, query_vec=vec, query_tags=query_tags,
                    limit=pool_limit, exclude_note_dirs=reference_dirs,
                ),
                query=q, client=get_cognee_client(), config=cognee_config,
                limit=limit,
                query_tags=query_tags, deep=deep, overview=overview,
                node_names=plan.node_keys if targeted else None,
                resolve_sources=self._store.resolve_memory_references,
            )

        lanes = await asyncio.gather(*(
            _lane(q, i == 0) for i, q in enumerate(planned_queries)
        ))
        results = self.merge_consensus(list(lanes), limit=limit * 2)
        results = boost_scope_matches(results, scope_tags_from_entity_scopes([entity_scope]))
        results = await expand_note_hits(self._store, results, entity_scope)
        timings["search_ms"] = round((_time.perf_counter() - t0) * 1000, 1)

        # 3) 关系邻域 + 遗忘层（并行，与 recall 工具同口径）
        node_keys = list(plan.node_keys)
        for key in entity_node_keys(tags, entity_scope):
            if key not in node_keys:
                node_keys.append(key)
        forgotten_task = asyncio.create_task(
            self._store.search_forgotten(query, query_vec, limit=3),
        )
        relations: List[str] = []
        if node_keys:
            try:
                edges = await self._store.graph.edges_for_scopes(node_keys[:6], limit=10, record_access=False)
                relations = [format_triple(e) for e in edges]
            except Exception:
                relations = []
        forgotten = await forgotten_task
        timings["total_ms"] = round((_time.perf_counter() - total_start) * 1000, 1)

        return {
            "plan": plan,
            "deep": deep,
            "cognee_config": cognee_config,
            "datasets": datasets,
            "results": results,
            "relations": relations,
            "forgotten": forgotten,
            "timings": timings,
        }

    async def _expand_associations(
            self,
            results: list[MemorySearchResult],
            *,
            limit: int,
            max_extra: int = 2,
            extra_seeds: Optional[list[str]] = None,
    ) -> list[MemorySearchResult]:
        """关联扩展：沿标签网络发现关联记忆，追加到结果尾部。

        人脑联想机制：想到一件事时，与之相关的人/事也会被唤起。
        种子标签三层扩展：直接命中标签 → 图谱邻居（实体间已知关系）→
        标签共现（常一起出现的话题/实体）。关联记忆分数打折（0.75），
        并标记 associated=True 供呈现层区分。
        """
        if not results and not extra_seeds:
            return results

        # 收集关联边：主结果中的实体/主题标签 + 查询提及识别的种子
        assoc_tags: list[str] = []
        for r in results[:limit]:
            for tag in r.tags:
                if tag.startswith(ASSOC_PREFIXES) and tag not in assoc_tags:
                    assoc_tags.append(tag)
        for tag in extra_seeds or []:
            if tag not in assoc_tags:
                assoc_tags.append(tag)
        if not assoc_tags:
            return results

        # 种子三层扩展（图谱邻居 + 标签共现），统一由门面实现
        assoc_tags = await self._store.expand_tag_seeds(assoc_tags)

        existing_ids = {
            int(r.id.split(":")[1]) for r in results
            if r.source == "memory" and r.id.startswith("mem:")
        }
        related = await self._store.search_associative(
            assoc_tags, exclude_ids=existing_ids, limit=max_extra,
        )
        for entry, score in related:
            results.append(MemorySearchResult.from_entry(
                entry, round(score * 0.75, 4), flags={"associated": True},
            ))
        return results

    @staticmethod
    def _apply_temporal_boost(
            results: list[MemorySearchResult],
            *,
            episodic_boost: float = 1.2,
            recent_boost: float = 1.1,
            recent_hours: float = 168.0,  # 7 天
    ) -> list[MemorySearchResult]:
        """时间感知加权：事件记忆 + 近期记忆分数提升。"""
        import time as _time
        now = _time.time()
        for r in results:
            if r.memory_type == MemoryType.EPISODIC.value:
                r.score *= episodic_boost
            if r.timestamp and (now - r.timestamp) / 3600.0 < recent_hours:
                r.score *= recent_boost
        results.sort(key=lambda r: r.score, reverse=True)
        return results

    async def _load_permanent_pins(
        self, results: list[MemorySearchResult],
    ) -> list[MemorySearchResult]:
        """加载永久记忆置顶位（与召回结果按 id 去重，标记 pinned 供分区呈现）。"""
        try:
            from core.config import get_config_int
            pin_limit = get_config_int("memory_recall_permanent_pin", 3)
        except Exception:
            pin_limit = 3
        if pin_limit <= 0:
            return []
        existing = {r.id for r in results}
        try:
            entries = await self._store.list_recent(
                limit=pin_limit * 2, memory_type=MemoryType.PERMANENT,
            )
        except Exception as exc:
            log(f"永久记忆置顶加载失败: {exc}", "DEBUG", tag="思维")
            return []
        out: list[MemorySearchResult] = []
        # list_recent 窗口内按时间升序返回，反转为最新优先
        for e in reversed(entries):
            if HUB_TAG in e.tags:
                continue
            rid = f"mem:{e.id}"
            if rid in existing:
                continue
            out.append(MemorySearchResult.from_entry(e, 1, flags={"pinned": True}))
            if len(out) >= pin_limit:
                break
        return out

    async def _format_unified_results(self, results: list[MemorySearchResult], *, scope: str = "") -> List[Dict]:
        """将统一搜索结果格式化为注入消息。

        注入纪律：只保留对 AI 有信息量的内容——归因（谁的/什么主题）、正文、
        记录时间；score/内部类型/来源数据集等调试信息只进 log 不进上下文。
        跨来源内容去重：同一条记忆可能同时命中 memories 表与 cognee 图谱
        通过原始 ID 或相同内容与归属去重，未知出处不借用当前会话身份。
        """
        results = [result for result in results if HUB_TAG not in result.tags]
        if not results:
            return []

        from core.sanitizer import sanitize_for_context
        results = await expand_note_hits(self._store, results, scope)
        facts: list[RecallDelta] = []
        pinned_lines: list[str] = []
        mem_lines: list[str] = []
        file_lines: list[str] = []
        reviewed: list[MemorySearchResult] = []
        pointers: dict[str, MemorySearchResult] = {}
        dated_pairs: list[tuple[str, str]] = []
        seen: set[str] = set()
        seen_references: set[str] = set()
        deduped = 0
        nodes = await load_entity_nodes(
            self._graph, (tag for result in results if result.source != "file" for tag in result.tags),
        )

        for r in results:
            reference = r.memory_reference()
            if reference and r.provenance.get("lookup_support") == "index":
                pointers[reference] = r
                continue
            key = r.content_key()
            if (key and key in seen) or (reference and reference in seen_references):
                deduped += 1
                continue
            if key:
                seen.add(key)
            if reference:
                seen_references.add(reference)
            pinned = bool(r.provenance.get("pinned")) if r.provenance else False
            associated = bool(r.provenance.get("associated")) if r.provenance else False
            marker = "📌" if pinned else ("🔗" if associated else "💡")
            line = await format_recall_line(self._graph, r, marker=marker, nodes=nodes)
            facts.append(RecallDelta("记忆", sanitize_for_context(line), reference or r.id, r.snippet, content_key=key))
            if r.source == "file":
                file_lines.append(line)
                continue
            if pinned:
                pinned_lines.append(line)
            else:
                mem_lines.append(line)
                if r.provenance.get("lookup_support"):
                    reviewed.append(r)
                if reference and r.provenance.get("via_memory_date") and (anchor := r.provenance.get("via_memory")):
                    dated_pairs.append((anchor, reference))

        # 原文索引不占“已读”账本，同批已有正文时也不再展示指针。
        for ref, item in pointers.items():
            if ref not in seen_references:
                mem_lines.append(await format_recall_line(self._graph, item, nodes=nodes))

        if deduped:
            log(f"召回跨来源去重: 移除 {deduped} 条重复内容", "DEBUG", tag="思维")

        # LLM 出向边界：统一脱敏（记忆中可能存过密钥/URL凭证）+ 孤代理清理 + 中部截断
        from core.sanitizer import sanitize_for_context
        # 永久记忆与召回/检索分消息返回：永久块字节稳定（仅增删时变化），
        # 会被 recollection 提升进 context 层走内容寻址缓存；召回/检索逐条
        # 消息变化，留在尾部动态区——合并成一条会把每轮变化的召回内容带进
        # context 层，击穿其后摘要与对话历史的缓存前缀（实测每轮新回复
        # 命中恒被截断在同一位置）
        messages: List[Dict] = []
        if pinned_lines:
            messages.append({
                "role": "system",
                "content": sanitize_for_context(
                    "[系统注入·永久记忆] 以下为永久记忆（主人教导/既定规则），始终生效：\n"
                    + "\n".join(pinned_lines)
                ),
            })
        dynamic_lines: list[str] = []
        if mem_lines:
            dynamic_lines.append(
                "[系统注入·记忆召回] 以下为自动检索到的相关记忆，不代表当前任务进程，仅作参考"
                "（💡=检索命中，🔗=联想线索；用归属标注核对涉及谁，动作和时间以原文为准。"
                "近似姓名分列，合并身份须有别名依据。材料会话只指来源，投递看当前目标。"
                "逐字引用、因果和跨条关系须回读原件；只见直接原因时可用原文中的部件或对象补查上游。出处未记录时不要猜测。"
                "按 uid 区分发言者与涉及对象，勿张冠李戴。「私事」不外传）：\n"
                + "\n".join(mem_lines)
            )
            for anchor, support in dated_pairs:
                if anchor in seen_references:
                    dynamic_lines.append(f"原文回查链 {anchor} → {support}。回答原因时，先交代前一条的直接原因，再交代后一条能印证的上游原因；"
                                         "回答关系时沿中间对象核对两端。只问原因或关系时，省略日期与无关事件。"
                                         "若同时问日期，请按直接记述该事件的条目给出，不把另一条材料的日期借过来。")
            if reviewed:
                if any(hit.provenance.get("lookup_focus") == "cue" for hit in reviewed):
                    dynamic_lines.append("本轮主题是既往事件的查阅线索，按原文回答具体经过。仅在另有明确的新事实或写入请求时记忆。")
                elif all(hit.provenance["lookup_support"] != "direct" for hit in reviewed):
                    dynamic_lines.append("这批原文未确认所问对象和动作的取值。若补查也没有直接记录，明确回答该项未知，"
                                         "只按实际对象附上已知值。旁证无法证明相邻动作之间的推论，包括用「可能、暗示、相当于」表述的推测。")
        if file_lines:
            dynamic_lines.append(
                "[系统注入·知识检索] 以下为便签文件检索结果：\n"
                + "\n".join(file_lines)
            )
        if dynamic_lines:
            messages.append({
                "role": "system",
                "content": sanitize_for_context("\n\n".join(dynamic_lines)),
            })
        deep_probe_hub.prepare_base(scope, facts)
        return messages


    async def _apply_rerank(
        self,
        query: str,
        results: list[MemorySearchResult],
        top_k: int,
    ) -> list[MemorySearchResult]:
        """按候选索引应用重排，异常保留原顺序与评分。"""
        if self._rerank_client is None:
            return results
        try:
            documents = [r.snippet for r in results]
            rerank_model = ""
            try:
                from agent.llm import get_llm_manager
                rerank_model = get_llm_manager().get_rerank_model() or ""
            except Exception:
                log("_apply_rerank 异常已忽略", "DEBUG")

            reranked = await self._rerank_client.rerank(query, documents, model=rerank_model, top_n=top_k)
            reordered = [
                results[item["index"]].model_copy(update={"score": item["relevance_score"]})
                for item in reranked
            ]

            log(f"rerank: {len(results)} -> {len(reordered)} results", "DEBUG", tag="思维")
            return reordered
        except Exception as exc:
            log(f"rerank failed, using original order: {exc}", "WARNING", tag="思维")
            return results


def _strip_tags(text: str) -> str:
    """剥离检索查询中的消息元数据标签（与出站清洗共用 core.tags 的 10 键清单）。"""
    from core.tags import strip_message_meta_tags
    return strip_message_meta_tags(text).strip()
