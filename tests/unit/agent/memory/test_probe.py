"""异步深探单元测试：召回账本三键去重 + hub 生命周期 + drain 一次性消费。"""

from __future__ import annotations

import asyncio
import json

import pytest
from helpers.graph import add_verified_relation

from agent.memory.memory_types import RetrievalPlan, normalized_content_key
from agent.memory.probe import DeepProbeHub, RecallLedger, deep_probe_hub

# ==================================================================
# 召回账本（三键防重复）
# ==================================================================

def test_ledger_result_and_content_keys() -> None:
    ledger = RecallLedger()
    ledger.record_result("mem:1", "阿辰喜欢火锅")
    assert ledger.seen_result("mem:1")
    assert not ledger.seen_result("mem:2")
    # 内容键：空白差异不影响命中（同事实不同格式）
    assert ledger.seen_content("阿辰 喜欢 火锅\n")
    assert not ledger.seen_content("完全无关内容")


def test_ledger_edges() -> None:
    ledger = RecallLedger()
    ledger.record_edges([3, 7])
    assert ledger.seen_edge(3)
    assert ledger.seen_edge(7)
    assert not ledger.seen_edge(4)


def test_ledger_reset_clears_all_keys() -> None:
    ledger = RecallLedger()
    ledger.record_result("mem:1", "内容")
    ledger.record_edges([1])
    ledger.reset()
    assert not ledger.seen_result("mem:1")
    assert not ledger.seen_edge(1)
    assert not ledger.seen_content("内容")


# ==================================================================
# hub 生命周期
# ==================================================================

@pytest.mark.asyncio
async def test_hub_begin_reply_resets_ledger() -> None:
    hub = DeepProbeHub()
    hub.ledger("user_qq:1").record_result("mem:1", "旧回复内容")
    hub.begin_reply("user_qq:1")
    # 新回复开账：上一回复的记录不延续
    assert not hub.ledger("user_qq:1").seen_result("mem:1")


@pytest.mark.asyncio
async def test_hub_start_gates_on_plan_intent() -> None:
    """规划无 deep_needed 且无实体节点 → 不启动（按需触发非被动）。"""
    hub = DeepProbeHub()
    hub.begin_reply("user_qq:1")
    await hub.collect(scope="user_qq:1", plan=RetrievalPlan(queries=["查询"]), store=None)  # type: ignore[arg-type]
    assert hub.state_for("user_qq:1").task is None
    # 实体节点存在 → 启动（store 在 _probe 内才使用，None 不影响门控）
    await hub.collect(
        scope="user_qq:1",
        plan=RetrievalPlan(queries=["查询"], node_keys=["user:qq:1"]),
        store=None,  # type: ignore[arg-type]
    )
    assert hub.state_for("user_qq:1").task is not None
    await hub.state_for("user_qq:1").task


@pytest.mark.asyncio
async def test_initial_probe_waits_for_results_and_runs_only_once(monkeypatch):
    from unittest.mock import AsyncMock

    hub = DeepProbeHub()
    state = hub.begin_reply("user_qq:1")
    started, release = asyncio.Event(), asyncio.Event()

    async def collect(*args):
        started.set()
        await release.wait()
        state.rendered = "首轮事实"

    run = AsyncMock(side_effect=collect)
    monkeypatch.setattr(hub, "_run", run)
    plan = RetrievalPlan(queries=["q"], deep_needed=True)
    first = asyncio.create_task(hub.collect(scope=state.scope, plan=plan, store=None))
    await started.wait()
    second = asyncio.create_task(hub.collect(scope=state.scope, plan=plan, store=None))
    assert not first.done()
    release.set()
    await asyncio.gather(first, second)
    await hub.collect(scope=state.scope, plan=plan, store=None)
    run.assert_awaited_once()
    assert hub.current_render(state.scope) == "首轮事实"
    assert state.task.done()


@pytest.mark.asyncio
async def test_initial_budget_keeps_completed_facts_and_closes_slow_reads(monkeypatch):
    from agent.memory.probe_render import RecallDelta

    hub = DeepProbeHub()
    state = hub.begin_reply("user_qq:1")
    entered, closed = asyncio.Event(), asyncio.Event()

    budget = asyncio.timeout(5)
    monkeypatch.setattr(asyncio, "timeout", lambda _: budget)

    async def local(*args):
        await entered.wait()
        # 在下一次调度时触发真实超时，固定读取完成与预算截止的顺序。
        budget.reschedule(asyncio.get_running_loop().time())
        return [RecallDelta("相关关系", "已返回的事实", "mem:ready", "已返回的事实")]

    async def remote(*args, **kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    monkeypatch.setattr(hub, "_collect_relations", local)
    monkeypatch.setattr(hub, "_collect_cognee", remote)
    await hub.collect(scope=state.scope, plan=RetrievalPlan(node_keys=["user:qq:1"]), store=None, timeout=5)
    assert budget.expired() and closed.is_set() and state.task.done()
    snapshot = hub.current_render(state.scope)
    assert "已返回的事实" in snapshot
    await asyncio.sleep(0)
    assert hub.current_render(state.scope) == snapshot


@pytest.mark.asyncio
async def test_exhausted_initial_budget_does_not_start_another_judgment(monkeypatch):
    from unittest.mock import AsyncMock

    hub = DeepProbeHub()
    state = hub.begin_reply("user_qq:1")
    judge = AsyncMock()
    monkeypatch.setattr("agent.memory.probe.assess_optional_work", judge)
    await hub.collect(scope=state.scope, plan=RetrievalPlan(queries=["计划"], deep_needed=True), store=None, timeout=0)
    judge.assert_not_awaited()
    assert state.task is None


@pytest.mark.asyncio
async def test_cancelling_preparation_propagates_and_drains_probe(monkeypatch):
    hub = DeepProbeHub()
    state = hub.begin_reply("user_qq:1")
    entered, closed = asyncio.Event(), asyncio.Event()

    async def collect(*args):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    monkeypatch.setattr(hub, "_run", collect)
    task = asyncio.create_task(hub.collect(scope=state.scope, plan=RetrievalPlan(node_keys=["user:qq:1"]), store=None))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert closed.is_set() and state.task.cancelled()


@pytest.mark.asyncio
async def test_current_render_is_durable() -> None:
    """持久渲染语义：provider 每轮读取同一值，无新产物拿旧值（不消失）。"""
    hub = DeepProbeHub()
    state = hub.begin_reply("user_qq:1")
    state.rendered = "[系统注入·记忆召回·续] 增量内容"
    assert hub.current_render("user_qq:1") == "[系统注入·记忆召回·续] 增量内容"
    assert hub.current_render("user_qq:1") == "[系统注入·记忆召回·续] 增量内容"
    assert hub.current_render("unknown_scope") == ""
    # 新回复开账重置：不跨回复持久（防与基底层召回常驻重复）
    hub.begin_reply("user_qq:1")
    assert hub.current_render("user_qq:1") == ""


# ==================================================================
# 探针端到端（真实 store，cognee 未绑定 → 仅原生图谱邻域）
# ==================================================================

@pytest.mark.asyncio
async def test_probe_renders_relation_delta_with_ledger_dedup(store) -> None:
    await add_verified_relation(store.graph,
        "user:qq:1", "朋友", "user:qq:2", subject_label="阿辰", object_label="老王",
        evidence="常一起吃饭",
    )
    hub = DeepProbeHub()
    state = hub.begin_reply("user_qq:1")
    plan = RetrievalPlan(queries=["阿辰的朋友是谁"], node_keys=["user:qq:1"])
    # 基底层已注入的关系边入账 → 探针不重复（cognee 客户端未绑定，天然跳过）
    state.ledger.record_edges([1])
    await hub._probe(state, plan, store)

    # 账本里的边被跳过 → 无增量
    assert state.rendered == ""

    # 新账本（未记录该边）→ 渲染关系增量
    state2 = hub.begin_reply("user_qq:1")
    await hub._probe(state2, plan, store)
    assert state2.rendered
    content = state2.rendered
    assert "记忆召回·续" in content
    assert "朋友" in content
    assert state2.prepared.seen_edge(1)
    assert not state2.ledger.seen_edge(1)
    hub.acknowledge(state2.scope, content)
    assert state2.ledger.seen_edge(1)


def test_normalized_content_key_strips_whitespace() -> None:
    assert normalized_content_key("a b\nc") == normalized_content_key("abc")
    assert normalized_content_key("") == ""


def test_singleton_exported() -> None:
    assert isinstance(deep_probe_hub, DeepProbeHub)


# ==================================================================
# 端到端注入管线（recall_split fire_probe → 探针完成 → drain 增量）
# ==================================================================

class _NullEmbedder:
    available = False

    async def embed_query(self, _query: str):
        return None


@pytest.mark.asyncio
async def test_recall_split_fires_probe_and_drains_delta(store, monkeypatch) -> None:
    """回复路径端到端：被动召回（无结果 fallback 分支）→ 深探完成 →
    轮顶 drain 出格式正确的增量消息（cognee 未绑定，仅原生图谱邻域）。"""
    import agent.memory.memory_retriever as retriever_mod
    from agent.memory.memory_retriever import MemoryRetriever
    from agent.memory.memory_types import RetrievalPlan

    await add_verified_relation(store.graph,
        "user:qq:1", "朋友", "user:qq:2", subject_label="阿辰", object_label="老王",
        evidence="常一起吃饭",
    )

    async def _plan(self, query: str, *, timeout: float | None = None) -> RetrievalPlan:
        return RetrievalPlan(queries=["阿辰的朋友"], deep_needed=True, node_keys=["user:qq:1"])

    monkeypatch.setattr(MemoryRetriever, "plan_retrieval", _plan)
    hub = DeepProbeHub()
    # retriever 模块级持有 hub 引用，patch 必须打到它的绑定上
    monkeypatch.setattr(retriever_mod, "deep_probe_hub", hub)

    retriever = MemoryRetriever(store, _NullEmbedder())
    conversation = [{"role": "user", "content": "阿辰的朋友是谁呀，我想了解一下他的情况"}]
    _profile, _memory = await retriever.recall_split(
        conversation, entity_scope="user_qq:1", fire_probe=True,
    )

    # 空库无结果 → fallback 分支也必须启动深探（首轮挖不到更需深层补充）
    state = hub.state_for("user_qq:1")
    assert state is not None and state.task is not None and state.task.done()
    await state.task

    content = hub.current_render("user_qq:1")
    assert content.startswith("[系统注入·记忆召回·续]")
    assert "▸ 相关关系" in content
    assert "  - 阿辰" in content and "朋友" in content and "老王" in content
    # 持久在场：provider 每轮读取同一渲染（字节稳定，不消失）
    assert hub.current_render("user_qq:1") == content


@pytest.mark.asyncio
async def test_recall_split_without_fire_probe_skips_hub(store, monkeypatch) -> None:
    """非回复路径（fire_probe=False，心跳/任务/子代理）不触碰深探状态。"""
    import agent.memory.memory_retriever as retriever_mod
    from agent.memory.memory_retriever import MemoryRetriever

    hub = DeepProbeHub()
    monkeypatch.setattr(retriever_mod, "deep_probe_hub", hub)
    retriever = MemoryRetriever(store, _NullEmbedder())
    await retriever.recall_split(
        [{"role": "user", "content": "随便聊点什么内容的一句话"}],
        entity_scope="user_qq:1",
    )
    assert hub.state_for("user_qq:1") is None


@pytest.mark.asyncio
async def test_recall_budget_bounds_slow_planning(store, monkeypatch) -> None:
    """召回总时限兜底：规划段失控时整体召回仍不超预算（外层 wait_for 回退）。"""
    import time

    from agent.memory.memory_retriever import MemoryRetriever
    from agent.memory.memory_types import RetrievalPlan

    async def _slow_plan(self, query: str, *, timeout: float | None = None) -> RetrievalPlan:
        await asyncio.sleep(30)
        return RetrievalPlan(queries=[query])

    monkeypatch.setattr(MemoryRetriever, "plan_retrieval", _slow_plan)
    monkeypatch.setattr(
        "core.config.get_config_float",
        lambda key, default: 1.0 if key == "memory_recall_timeout_seconds" else default,
    )
    retriever = MemoryRetriever(store, _NullEmbedder())
    conversation = [{"role": "user", "content": "这是一段足够长的对话上下文内容用于测试召回预算约束"}]
    started = time.monotonic()
    await retriever.recall_split(conversation, entity_scope="user_qq:1")
    # 旧结构里规划自身就有 8s 内部超时且在总时限之外；收编后全程 ≤ 召回预算
    assert time.monotonic() - started < 5.0


def _recall_text(memory_msgs: list[dict]) -> str:
    return "".join(str(m.get("content", "")) for m in memory_msgs)


@pytest.mark.asyncio
async def test_recall_keeps_base_query_when_plan_replaces_it(store, monkeypatch) -> None:
    """规划与检索并行：计划全换词时原查询 lane 仍先行（增强不替换基础检索角度）。"""
    from agent.memory.memory_retriever import MemoryRetriever
    from agent.memory.memory_types import MemoryEntry, MemoryType, RetrievalPlan

    await store.add(MemoryEntry(
        memory_type=MemoryType.SEMANTIC, content="阿辰喜欢火锅，每周都要去吃一次",
    ))

    async def _replacing_plan(self, query: str, *, timeout: float | None = None) -> RetrievalPlan:
        return RetrievalPlan(queries=["完全不相关的其他检索词组"])

    monkeypatch.setattr(MemoryRetriever, "plan_retrieval", _replacing_plan)
    retriever = MemoryRetriever(store, _NullEmbedder())
    conversation = [{"role": "user", "content": "阿辰喜欢吃什么呀，我记得之前聊过"}]
    _profile, memory_msgs = await retriever.recall_split(conversation)
    assert "火锅" in _recall_text(memory_msgs)


@pytest.mark.asyncio
async def test_plan_slowness_doesnt_starve_search(store, monkeypatch) -> None:
    """规划超预算回退原查询时检索仍完整执行（规划慢只损失增强，不挤占检索）。"""
    import agent.memory.dedup as dedup_mod
    from agent.memory.memory_retriever import MemoryRetriever
    from agent.memory.memory_types import MemoryEntry, MemoryType

    await store.add(MemoryEntry(
        memory_type=MemoryType.SEMANTIC, content="阿辰喜欢火锅，每周都要去吃一次",
    ))

    from core.config import ConfigManager
    ConfigManager.set("memory_plan_budget_seconds", 1)
    cancelled = asyncio.Event()

    async def _slow_llm(prompt: str, **kwargs):
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(dedup_mod, "light_llm", _slow_llm)
    retriever = MemoryRetriever(store, _NullEmbedder())
    conversation = [{"role": "user", "content": "阿辰喜欢吃什么呀，我记得之前聊过"}]
    _profile, memory_msgs = await asyncio.wait_for(retriever.recall_split(conversation), 5)
    assert cancelled.is_set()
    assert "火锅" in _recall_text(memory_msgs)


@pytest.mark.asyncio
@pytest.mark.parametrize("slow_remote", [False, True])
async def test_recall_partial_timeout_harvests_landed_lanes(store, monkeypatch, slow_remote) -> None:
    """总时限到点只收割已落地 lane：挂死的检索路被取消，不拖垮也不丢弃整轮召回。"""
    from agent.memory.memory_retriever import MemoryRetriever
    from agent.memory.memory_types import MemoryEntry, MemoryType, RetrievalPlan

    await store.add(MemoryEntry(
        memory_type=MemoryType.SEMANTIC, content="阿辰喜欢火锅，每周都要去吃一次",
    ))

    real_search = store.search_unified

    async def _hang_search(query, **kwargs):
        if str(query).startswith("挂死"):
            await asyncio.sleep(30)
        return await real_search(query, **kwargs)

    monkeypatch.setattr(store, "search_unified", _hang_search)

    async def _plan(self, query: str, *, timeout: float | None = None) -> RetrievalPlan:
        return RetrievalPlan(queries=[query if slow_remote else "挂死的检索词组一二三四"])

    if slow_remote:
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        async def remote(*args, **kwargs):
            await asyncio.Event().wait()

        client = SimpleNamespace(
            projection_ready=True, projection_namespace="",
            initialize=AsyncMock(return_value=SimpleNamespace(ready=True)),
            available_datasets=AsyncMock(side_effect=lambda names: names),
            search_type=str, recall=remote,
        )
        monkeypatch.setattr("agent.memory.cognee.runtime.get_cognee_client", lambda: client)

    monkeypatch.setattr(MemoryRetriever, "plan_retrieval", _plan)
    monkeypatch.setattr(
        "core.config.get_config_float",
        lambda key, default: 1.5 if key == "memory_recall_timeout_seconds" else default,
    )
    retriever = MemoryRetriever(store, _NullEmbedder())

    async def unexpected_fallback(*args, **kwargs):
        raise AssertionError("已完成的原生证据不应被慢通道丢弃")

    monkeypatch.setattr(retriever, "_fallback_recent", unexpected_fallback)
    conversation = [{"role": "user", "content": "阿辰喜欢吃什么呀，我记得之前聊过"}]
    _profile, memory_msgs = await retriever.recall_split(conversation)
    # 基础 lane 已落地被收割（挂死的计划 lane 被取消，不回退近期记忆）
    assert "火锅" in _recall_text(memory_msgs)


def test_record_without_scope_never_changes_active_ledgers() -> None:
    """无消费会话的检索不能改变其他正在回复的去重账本。"""
    from agent.memory.memory_types import MemorySearchResult

    hub = DeepProbeHub()
    reply_state = hub.begin_reply("user_qq:1")
    hub.record("", results=[
        MemorySearchResult(id="mem:9", snippet="阿辰 喜欢 火锅", score=0.9),
    ])
    assert not reply_state.ledger.seen_result("mem:9")
    assert not reply_state.ledger.seen_content("阿辰喜欢火锅")
    # scope 已知时定向记账，不影响其他账本
    other = hub.begin_reply("user_qq:2")
    hub.record("user_qq:1", results=[
        MemorySearchResult(id="mem:10", snippet="另一条", score=0.8),
    ])
    assert hub.ledger("user_qq:1").seen_result("mem:10")
    assert not other.ledger.seen_result("mem:10")


# ==================================================================
# provider 通道（持久渲染缓存的消费面）
# ==================================================================

def test_probe_provider_registered_and_reads_cache(monkeypatch) -> None:
    """provider 注册在案（priority/门控键/函数模式），provide 直读持久缓存。"""
    from core.context_provider import ContextProviderRegistry

    meta = ContextProviderRegistry._providers.get("memory_deep_probe")
    assert meta is not None
    assert meta.priority == 34
    assert meta.group == "memory"
    assert meta.inject_key == "memory_probe_inject"

    import agent.memory.probe as probe_mod
    hub = DeepProbeHub()
    monkeypatch.setattr(probe_mod, "deep_probe_hub", hub)  # provide 读模块级单例
    state = hub.begin_reply("user_qq:1")
    state.rendered = "增量渲染"
    assert meta.provide_fn is not None
    assert meta.provide_fn("user_qq:1").content == "增量渲染"
    assert not meta.provide_fn("user_qq:2").content


def test_begin_reply_keeps_old_task_from_serving() -> None:
    """新回复重置渲染：上一回复的深探结果不泄漏进新回复的注入。"""
    hub = DeepProbeHub()
    state = hub.begin_reply("user_qq:1")
    state.rendered = "旧回复的增量"
    hub.begin_reply("user_qq:1")
    assert hub.current_render("user_qq:1") == ""


def test_probe_sheds_whole_facts_without_consuming_skipped_evidence(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent.memory import probe
    from agent.memory.probe_render import RecallDelta

    hub = DeepProbeHub()
    monkeypatch.setattr(probe, "deep_probe_hub", hub)
    state = hub.begin_reply("demo")
    state.buffer.append(RecallDelta("记忆", "大段证据" * 90, "mem:1"))
    state.buffer.append(RecallDelta("证据", "来源完整的短事实", "mem:2"))
    state.rendered = state.buffer.render()
    snap = probe._provide_probe("demo")
    assert snap.fit_text is not None
    short = snap.fit_text(145, len)
    assert len(short) <= 145 and "来源完整的短事实" in short and "大段证据" not in short
    assert "大段证据" in state.rendered and not snap.fit_text(5, len)
    # 生成期间又返回了一条与本轮证据有字面重叠的事实。
    state.buffer.append(RecallDelta("其他", "短事实", "mem:3"))
    hub.acknowledge("demo", short)
    assert not state.ledger.seen_result("mem:1") and state.ledger.seen_result("mem:2")
    assert not state.ledger.seen_result("mem:3")


@pytest.mark.asyncio
async def test_probe_staged_fast_section_publishes_before_slow(store, monkeypatch) -> None:
    """本地与远端同时读取，远端未结束时本地事实已可消费。"""
    from agent.memory.memory_types import RetrievalPlan

    await add_verified_relation(store.graph,
        "user:qq:1", "朋友", "user:qq:2", subject_label="阿辰", object_label="老王",
    )
    hub = DeepProbeHub()
    state = hub.begin_reply("user_qq:1")
    plan = RetrievalPlan(queries=["q"], deep_needed=True, node_keys=["user:qq:1"])

    remote_started, local_published = asyncio.Event(), asyncio.Event()
    release = asyncio.Event()
    collect_relations, publish = hub._collect_relations, hub._publish

    async def local(*args):
        await remote_started.wait()
        return await collect_relations(*args)

    def on_publish(*args):
        accepted = publish(*args)
        local_published.set()
        return accepted

    async def _slow_cognee(state_arg, plan_arg, store_arg, *, revision):
        remote_started.set()
        await release.wait()

    monkeypatch.setattr(hub, "_collect_relations", local)
    monkeypatch.setattr(hub, "_collect_cognee", _slow_cognee)
    monkeypatch.setattr(hub, "_publish", on_publish)
    task = asyncio.create_task(hub._probe(state, plan, store))
    try:
        await asyncio.wait_for(local_published.wait(), 2)
        assert not task.done()
        assert "相关关系" in hub.current_render("user_qq:1")
        assert "阿辰" in hub.current_render("user_qq:1")
        release.set()
        await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_probe_rejects_revision_changed_before_remote_starts(store, monkeypatch):
    from unittest.mock import Mock

    hub = DeepProbeHub()
    state = hub.begin_reply("user_qq:1")

    async def changed(*args):
        state.revision += 1
        return []

    config = Mock(side_effect=AssertionError("旧版本不应访问远端"))
    monkeypatch.setattr(hub, "_collect_relations", changed)
    monkeypatch.setattr("agent.memory.cognee.config.load_cognee_config", config)
    await hub._probe(state, RetrievalPlan(queries=["过期查询"], deep_needed=True), store)
    config.assert_not_called()
    assert not state.rendered


async def test_probe_cancellation_drains_both_lanes(store, monkeypatch):
    hub = DeepProbeHub()
    state = hub.begin_reply("user_qq:1")
    started, closed = set(), set()
    ready = asyncio.Event()

    async def waiting(name):
        started.add(name)
        if len(started) == 2:
            ready.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.add(name)

    monkeypatch.setattr(hub, "_collect_relations", lambda *args: waiting("local"))
    monkeypatch.setattr(hub, "_collect_cognee", lambda *args, **kwargs: waiting("remote"))
    task = asyncio.create_task(hub._probe(state, RetrievalPlan(queries=["查询"]), store))
    try:
        await asyncio.wait_for(ready.wait(), 2)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert closed == {"local", "remote"}


# ==================================================================
# 跨通道重复审计：被动注入 / AI 工具 / 异步深探 三通道零重复
# ==================================================================

@pytest.mark.asyncio
async def test_cross_channel_no_duplication(store, monkeypatch) -> None:
    """机械化保证：同一回复内，基底层关系快照、recall 工具返回的关系边、
    深探增量分节——三个通道的产物互不重复（账本三键去重的端到端证明）。"""
    import agent.memory.memory_retriever as retriever_mod
    import agent.memory.tools as mem_tools
    from agent.memory.memory_retriever import MemoryRetriever
    from agent.memory.memory_types import RetrievalPlan

    await add_verified_relation(store.graph,
        "user:qq:1", "朋友", "user:qq:2", subject_label="阿辰", object_label="老王",
        evidence="常一起吃饭",
    )
    hub = DeepProbeHub()
    monkeypatch.setattr(retriever_mod, "deep_probe_hub", hub)
    monkeypatch.setattr(mem_tools, "deep_probe_hub", hub)

    # 通道 1：被动召回（基底层关系快照入账）
    async def _plan(self, query: str) -> RetrievalPlan:
        return RetrievalPlan(queries=["q"], deep_needed=True, node_keys=["user:qq:1"])

    retriever = MemoryRetriever(store, _NullEmbedder())
    hub.begin_reply("user_qq:1")
    await retriever.load_relation_snippets(["user_qq:1"])  # 通道 1：基底层关系快照（边入账）

    # 通道 2：AI 主动 recall 工具（deep 返回 relations，边同样入账）
    from agent.memory.tools import recall as recall_tool
    mem_tools.memory_tools_port.set(mem_tools.MemoryToolDeps(store, None))
    out = json.loads(await recall_tool(
        "阿辰的朋友", tags="user:qq:1", depth="deep",
    ))
    assert out.get("relations"), "工具应返回关系边"

    # 通道 3：异步深探（对账本外的边渲染；确定性时序——记账全部先行）
    await hub.collect(
        scope="user_qq:1",
        plan=RetrievalPlan(queries=["阿辰的朋友"], deep_needed=True, node_keys=["user:qq:1"]),
        store=store,
    )
    state = hub.state_for("user_qq:1")
    assert state is not None and state.task is not None and state.task.done()
    await state.task

    content = hub.current_render("user_qq:1")
    # 基底层与工具都已展示过这条边 → 深探增量不再包含（零重复）
    assert "相关关系" not in content


@pytest.mark.asyncio
async def test_tool_edges_alone_block_probe_duplication(store, monkeypatch) -> None:
    """通道 2 单独隔离验证：仅工具返回过关系边（无基底层快照），
    深探也不再注入同一边——工具边记账自身的防重复证明。"""
    import agent.memory.tools as mem_tools
    from agent.memory.memory_types import RetrievalPlan

    await add_verified_relation(store.graph,
        "user:qq:1", "朋友", "user:qq:2", subject_label="阿辰", object_label="老王",
    )
    hub = DeepProbeHub()
    monkeypatch.setattr(mem_tools, "deep_probe_hub", hub)
    hub.begin_reply("user_qq:1")

    from agent.memory.tools import recall as recall_tool
    mem_tools.memory_tools_port.set(mem_tools.MemoryToolDeps(store, None))
    from core.conversation_scope import bind_scope, reset_scope
    token = bind_scope("user_qq:1")
    try:
        out = json.loads(await recall_tool("朋友", tags="user:qq:1", depth="deep"))
    finally:
        reset_scope(token)
    assert out.get("relations")

    await hub.collect(
        scope="user_qq:1",
        plan=RetrievalPlan(queries=["朋友"], deep_needed=True, node_keys=["user:qq:1"]),
        store=store,
    )
    state = hub.state_for("user_qq:1")
    assert state is not None and state.task is not None and state.task.done()
    await state.task
    assert "相关关系" not in hub.current_render("user_qq:1")


def test_record_keeps_generator_results_in_consumer_scope() -> None:
    """流式记账仅消费一次且不影响另一会话。"""
    from agent.memory.memory_types import MemorySearchResult

    hub = DeepProbeHub()
    hub.begin_reply("user_qq:1")
    hub.begin_reply("user_qq:2")
    hub.record("user_qq:1", results=(r for r in [
        MemorySearchResult(id="mem:1", snippet="内容", score=0.9),
    ]))
    hub.record("user_qq:1", edge_ids=(i for i in [3, 7]))
    ledger = hub.ledger("user_qq:1")
    assert ledger.seen_result("mem:1")
    assert ledger.seen_edge(3) and ledger.seen_edge(7)
    other = hub.ledger("user_qq:2")
    assert not other.seen_result("mem:1")
    assert not other.edge_ids
