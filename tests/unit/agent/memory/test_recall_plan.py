"""检索规划单元测试：LLM 计划宽松解析 / 失败回退 / 多查询共识融合。"""

from __future__ import annotations

import pytest

from agent.memory.memory_retriever import MemoryRetriever
from agent.memory.memory_types import MemorySearchResult, RetrievalPlan
from agent.memory.retrieval_plan import parse_plan_json
from core.hooks import HookMode, hook_execution


class _NullEmbedder:
    available = False

    async def embed_query(self, _query: str):
        return None


def _retriever(store) -> MemoryRetriever:
    return MemoryRetriever(store, _NullEmbedder())


def _patch_light_llm(monkeypatch, payload):
    import agent.memory.dedup as dedup_mod

    async def _fake(prompt: str, **kwargs):
        if isinstance(payload, Exception):
            raise payload
        return payload

    monkeypatch.setattr(dedup_mod, "light_llm", _fake)


@pytest.mark.parametrize("slow", [False, True])
async def test_optional_mentions_leave_time_for_local_evidence(store, monkeypatch, slow: bool) -> None:
    import asyncio
    from unittest.mock import AsyncMock

    from agent.memory.cognee.config import CogneeConfig
    from agent.memory.memory_types import MemoryEntry, MemoryType

    await store.add(MemoryEntry(memory_type=MemoryType.SEMANTIC, content="航海项目发布地点是青岛"))
    query = "航海项目发布地点是哪里"
    retriever = _retriever(store)
    stopped = asyncio.Event()

    async def mentions(text: str) -> list[str]:
        try:
            if slow:
                await asyncio.Event().wait()
            return ["topic:航海项目"]
        finally:
            stopped.set()

    search = AsyncMock(wraps=store.search_unified)
    monkeypatch.setattr(store, "search_unified", search)
    monkeypatch.setattr(store, "extract_query_mentions", mentions)
    monkeypatch.setattr(retriever, "_cognee_config", lambda: CogneeConfig(enabled=False))
    monkeypatch.setattr(retriever, "plan_retrieval", AsyncMock(return_value=RetrievalPlan(queries=[query])))
    _, results = await retriever.recall_split(
        [{"role": "user", "content": query}], fire_probe=False, deadline=asyncio.get_running_loop().time() + 1,
    )
    assert stopped.is_set() and "青岛" in str(results)
    assert search.await_count == 1
    assert search.await_args.kwargs["query_tags"] == (None if slow else ["topic:航海项目"])


async def test_native_search_reads_text_during_embedding_and_rechecks_revision(store, monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    from agent.memory.cognee.config import CogneeConfig
    from agent.memory.memory_types import MemoryEntry, MemoryType

    key = await store.add(MemoryEntry(memory_type=MemoryType.SEMANTIC, content="南港航班停靠北堤", embedding=[1., 0.]))
    query = "南港航班停靠哪里"
    retriever = _retriever(store)
    started, ready, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    read = store._search.search_fts

    async def delayed_vector(text):
        started.set()
        await release.wait()
        return [1., 0.]

    async def text_hits(*args, **kwargs):
        hits = await read(*args, **kwargs)
        assert any(entry.id == key for entry, _ in hits)
        ready.set()
        return hits

    embed = AsyncMock(side_effect=delayed_vector)
    lookup = AsyncMock(side_effect=text_hits)
    monkeypatch.setattr(store._search, "search_fts", lookup)
    monkeypatch.setattr(retriever._embedder, "embed_query", embed)
    monkeypatch.setattr(retriever, "_cognee_config", lambda: CogneeConfig(enabled=False))
    monkeypatch.setattr(retriever, "plan_retrieval", AsyncMock(return_value=RetrievalPlan(queries=[query])))
    task = asyncio.create_task(retriever.recall_split([{"role": "user", "content": query}]))
    try:
        await asyncio.wait_for(asyncio.gather(started.wait(), ready.wait()), 3)
        assert not task.done()
        await store.delete(key)
        release.set()
        _, messages = await asyncio.wait_for(task, 2)
        assert "北堤" not in str(messages)
        embed.assert_awaited_once()
        lookup.assert_awaited_once()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("outcome", ["ready", "unavailable", "producer_cancelled", "cancel"])
async def test_planning_and_cognee_do_not_wait_for_or_own_shared_embedding(store, monkeypatch, outcome):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from agent.memory.cognee.config import CogneeConfig
    from agent.memory.cognee.fusion import CogneeSearchBatch
    from agent.memory.memory_types import MemoryEntry, MemoryType

    await store.add(MemoryEntry(memory_type=MemoryType.SEMANTIC, content="航海项目发布地点是青岛"))
    retriever = _retriever(store)
    query = "航海项目发布地点是哪里"
    remote_started = asyncio.Event()
    vector = asyncio.get_running_loop().create_future()
    plan_ready = asyncio.get_running_loop().create_future()

    async def remote(*args, on_batch, **kwargs):
        remote_started.set()
        hit = MemorySearchResult(id="cognee:pier", source="cognee_chunk", snippet="集合点是北码头", score=1)
        await on_batch(CogneeSearchBatch("CHUNKS", "done", results=[hit]))

    client = SimpleNamespace(projection_ready=True, projection_namespace="")
    monkeypatch.setattr(retriever, "_cognee_config", CogneeConfig)
    monkeypatch.setattr("agent.memory.cognee.runtime.get_cognee_client", lambda: client)
    monkeypatch.setattr("agent.memory.cognee.fusion.search_cognee", remote)
    monkeypatch.setattr(retriever, "plan_retrieval", AsyncMock(return_value=RetrievalPlan(queries=[query])))
    monkeypatch.setattr(retriever._embedder, "embed_query", AsyncMock(side_effect=AssertionError("重复向量请求")))
    task = asyncio.create_task(retriever.recall_split(
        [{"role": "user", "content": query}], query_vec_task=vector, plan_ready=plan_ready,
    ))
    try:
        async with asyncio.timeout(3):
            await remote_started.wait()
            assert await asyncio.shield(plan_ready) == [query]
        assert not vector.done() and not task.done()
        if outcome == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not vector.done()
        else:
            if outcome == "unavailable":
                vector.set_exception(TimeoutError())
            elif outcome == "producer_cancelled":
                vector.cancel()
            else:
                vector.set_result([0.2, 0.8])
            _, messages = await asyncio.wait_for(task, 2)
            assert "青岛" in str(messages) and "北码头" in str(messages)
        retriever._embedder.embed_query.assert_not_awaited()
    finally:
        task.cancel()
        vector.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("source", ["unavailable", "slow", "failed"])
async def test_planned_and_focus_queries_share_vectors_and_keep_cross_group_text(store, monkeypatch, source):
    import asyncio
    import time
    from collections import Counter
    from unittest.mock import AsyncMock, Mock

    from agent.memory.cognee.config import CogneeConfig
    from agent.memory.memory_types import MemoryEntry, MemoryType
    from agent.memory.scope_tags import scope_tags_from_entity_scopes
    from agent.messages import build_entity_scope
    from core.tags import tag_label

    current = build_entity_scope("group", "qq", "123")
    origin = build_entity_scope("group", "webui", "456")
    then = time.time() - 60
    key = await store.add(MemoryEntry(
        content="甘蓝港的发货柜代号为 NEBULA-7234。", memory_type=MemoryType.SEMANTIC, timestamp=then,
        tags=list(scope_tags_from_entity_scopes([origin])),
    ))
    for n in range(4):
        await store.add(MemoryEntry(content=f"白桦基地花卉测量第 {n} 组。", timestamp=then + n + 1,
                                    memory_type=MemoryType.SEMANTIC))
    focus = "甘蓝港的发货柜代号是什么？"
    conversation = [{"role": "assistant", "content": "我们之前讨论过港口。"}, {"role": "user", "content": focus}]
    retriever = _retriever(store)
    config = Mock(return_value=CogneeConfig(enabled=False))
    monkeypatch.setattr(retriever, "_cognee_config", config)
    monkeypatch.setattr(retriever, "plan_retrieval", AsyncMock(return_value=RetrievalPlan(
        queries=[focus, "甘蓝港 发货柜 代号"])))
    calls: Counter[str] = Counter()

    async def embed(text: str) -> None:
        calls[text] += 1
        if source == "slow":
            await asyncio.sleep(10)
        if source == "failed":
            raise OSError("temporarily offline")

    monkeypatch.setattr(retriever._embedder, "embed_query", embed)
    _, messages = await retriever.recall_split(
        conversation, entity_scope=current, related_scopes=[origin], deadline=asyncio.get_running_loop().time() + 1.2,
    )
    text = "\n".join(message["content"] for message in messages)
    assert text.count("NEBULA-7234") == 1 and f"mem:{key}" in text
    assert tag_label("channel", "webui") in text and tag_label("group_id", "456") in text
    assert calls[focus] == 1 and len(calls) == 3
    config.assert_called_once_with()


async def test_memory_postprocessing_does_not_wait_for_profiles(store, monkeypatch):
    import asyncio

    from agent.memory.memory_types import MemoryEntry, MemoryType

    await store.add(MemoryEntry(memory_type=MemoryType.SEMANTIC, content="航海项目发布地点是青岛"))
    retriever = _retriever(store)
    _patch_light_llm(monkeypatch, "{}")
    release_profile, processed = asyncio.Event(), asyncio.Event()
    format_results = retriever.format_results

    async def profile(scopes, focus):
        await release_profile.wait()
        return [{"content": "当前会话画像"}]

    async def formatted(results, **kwargs):
        messages = await format_results(results, **kwargs)
        processed.set()
        return messages

    monkeypatch.setattr(retriever, "_load_entity_profiles", profile)
    monkeypatch.setattr(retriever, "format_results", formatted)
    task = asyncio.create_task(retriever.recall_split(
        [{"role": "user", "content": "航海项目发布地点是哪里"}]))
    try:
        await asyncio.wait_for(processed.wait(), 2)
        assert not task.done()
        release_profile.set()
        profiles, messages = await asyncio.wait_for(task, 2)
        assert profiles == [{"content": "当前会话画像"}]
        assert "青岛" in str(messages)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("cancel", [False, True])
async def test_probe_overlaps_planned_search_and_is_owned_by_recall(store, monkeypatch, cancel):
    import asyncio
    from unittest.mock import AsyncMock

    from agent.memory import memory_retriever as module
    from agent.memory.memory_types import MemoryEntry, MemoryType

    await store.add(MemoryEntry(memory_type=MemoryType.SEMANTIC, content="航海项目发布地点是青岛"))
    retriever = _retriever(store)
    search_started, probe_started, release_probe, probe_drained = (asyncio.Event() for _ in range(4))
    queries = []
    monkeypatch.setattr(retriever, "plan_retrieval", AsyncMock(return_value=RetrievalPlan(
        queries=["航海项目发布地点", "航海项目发布地点", "发布地址"], deep_needed=True)))

    async def search(native, *, query, **kwargs):
        results = await native
        queries.append(query)
        search_started.set()
        await probe_started.wait()
        return results

    async def probe(**kwargs):
        assert 0 < kwargs["timeout"] <= 5
        await search_started.wait()
        probe_started.set()
        try:
            await release_probe.wait()
        finally:
            probe_drained.set()

    monkeypatch.setattr("agent.memory.cognee.fusion.federated_search", search)
    monkeypatch.setattr(module.deep_probe_hub, "collect", probe)
    task = asyncio.create_task(retriever.recall_split(
        [{"role": "user", "content": "航海项目发布地点是哪里"}], entity_scope="user_qq:1", fire_probe=True))
    try:
        await asyncio.wait_for(probe_started.wait(), 2)
        assert not task.done()
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            release_probe.set()
            _, messages = await asyncio.wait_for(task, 2)
            assert "青岛" in str(messages)
            assert queries.count("航海项目发布地点") == 1
            assert "发布地址" in queries
        assert probe_drained.is_set()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await module.deep_probe_hub.end_reply("user_qq:1")


async def test_disabled_probe_keeps_all_planned_remote_queries_independent(store, monkeypatch):
    from unittest.mock import AsyncMock

    from agent.memory import memory_retriever as module
    from core.config import ConfigManager

    ConfigManager.set("memory_probe_enabled", False)
    retriever = _retriever(store)
    monkeypatch.setattr(retriever, "plan_retrieval", AsyncMock(return_value=RetrievalPlan(
        queries=["主查询", "次要查询"], deep_needed=True)))
    dependencies = []

    async def search(native, **kwargs):
        dependencies.append(kwargs.get("remote_after"))
        return await native

    probe = AsyncMock()
    monkeypatch.setattr("agent.memory.cognee.fusion.federated_search", search)
    monkeypatch.setattr(module.deep_probe_hub, "collect", probe)
    try:
        await retriever.recall_split([{"role": "user", "content": "原始问题"}], entity_scope="user_qq:1", fire_probe=True)
        assert dependencies == [None, None, None]
        probe.assert_not_awaited()
    finally:
        await module.deep_probe_hub.end_reply("user_qq:1")


# ==================================================================
# 计划 JSON 宽松解析
# ==================================================================

def test_parse_plan_json_plain() -> None:
    raw = '{"queries": ["阿辰 火锅", "阿辰 口味"], "entities": ["阿辰"], "deep_needed": true, "rationale": "涉及人物"}'
    parsed = parse_plan_json(raw)
    assert parsed is not None
    assert parsed["deep_needed"] is True


def test_parse_plan_json_embedded_in_prose() -> None:
    raw = '好的，这是计划：\n{"queries": ["q1"], "entities": [], "deep_needed": false}\n以上。'
    parsed = parse_plan_json(raw)
    assert parsed is not None
    assert parsed["queries"] == ["q1"]


def test_parse_plan_json_invalid_returns_none() -> None:
    assert parse_plan_json("not json at all") is None
    assert parse_plan_json('{"broken": ') is None
    assert parse_plan_json('[]') is None


# ==================================================================
# 规划调用：成功 / 回退
# ==================================================================

@pytest.mark.asyncio
async def test_plan_retrieval_parses_llm_output(store, monkeypatch) -> None:
    _patch_light_llm(
        monkeypatch,
        '{"queries": ["阿辰 喜欢 什么", "阿辰 口味 偏好"], '
        '"entities": ["阿辰"], "deep_needed": true, "time_sensitive": true, "rationale": "人物偏好类问题"}',
    )
    retriever = _retriever(store)
    plan = await retriever.plan_retrieval("阿辰近来吃火锅的偏好改过吗？")
    assert plan.queries == ["阿辰 喜欢 什么", "阿辰 口味 偏好"]
    assert plan.entities == ["阿辰"]
    assert plan.deep_needed is True
    assert plan.time_sensitive is True


@pytest.mark.parametrize(("source", "payload", "queries", "entities"), [
    ("青山项目如何部署？", '{"queries":" 部署方案 ", "entities":" 青山项目 ", "deep_needed":"false"}', ["部署方案"], ["青山项目"]),
    ("小白、张三、李四、赵五、王六各自的方案", '{"queries":["甲方案", " 甲方案 ", null, "乙方案", "丙方案", "丁方案"], '
     '"entities":["小白", "小白", "张三", "李四", "赵五", "王六"]}',
     ["甲方案", "乙方案", "丙方案"], ["小白", "张三", "李四", "赵五"]),
    ("青山项目进展", '{"queries":{"错误键":1}, "entities":["青山项目"], "time_sensitive":"false"}', ["青山项目进展"], ["青山项目"]),
    ("原始请求", '{"queries":["有效查询"], "entities":null}', ["有效查询"], []),
])
async def test_plan_fields_are_independent_and_keep_distinct_phrases(store, monkeypatch, source, payload, queries, entities):
    _patch_light_llm(monkeypatch, payload)
    plan = await _retriever(store).plan_retrieval(source)
    assert plan.queries == queries and plan.entities == entities
    assert not plan.deep_needed and not plan.time_sensitive


async def test_plan_only_targets_graph_nodes_actually_mentioned(store, monkeypatch):
    from unittest.mock import AsyncMock

    _patch_light_llm(monkeypatch, '{"queries":["Starship 延期原因"],'
                                  '"entities":["SpaceX","Sam","ZX-991","Starship","王林","ZX-9917"]}')
    resolve = AsyncMock(return_value=[{"node_key": "project:starship", "label": "Starship"}])
    monkeypatch.setattr(store.graph, "resolve_nodes_for_tags", resolve)
    plan = await _retriever(store).plan_retrieval("王林提到的 STARSHIP 和 ZX-9917 Sample 是什么关系？")
    assert plan.entities == ["Starship", "王林", "ZX-9917"]
    resolve.assert_awaited_once_with(plan.entities, limit=4)
    assert plan.node_keys == ["project:starship"]


async def test_graph_timeout_keeps_ready_plan_and_releases_lookup(store, monkeypatch):
    import asyncio

    closed = asyncio.Event()

    async def slow(*args, **kwargs):
        try:
            await asyncio.sleep(30)
        finally:
            closed.set()

    _patch_light_llm(monkeypatch, '{"queries":["小北 偏好"],"entities":["小北"],"time_sensitive":true}')
    monkeypatch.setattr(store.graph, "resolve_nodes_for_tags", slow)
    async with hook_execution("memory.recall", "context_prepare", HookMode.SYNC) as run:
        plan = await _retriever(store).plan_retrieval("小北最近改过口味吗？", timeout=.05)
    assert closed.is_set() and plan.queries == ["小北 偏好"] and plan.time_sensitive
    assert plan.node_keys == [] and plan.node_labels == []
    assert "图谱定位超时" in run.detail and "小北" not in run.detail


async def test_plan_observes_only_final_payload_and_reports_counts(store, monkeypatch):
    _patch_light_llm(monkeypatch, '\ufeff<think>{"queries":["草稿"]}</think>\n```json\n{"queries":["最终查询"]}\n```')
    async with hook_execution("memory.recall", "context_prepare", HookMode.SYNC) as run:
        plan = await _retriever(store).plan_retrieval("内部原文")
    assert plan.queries == ["最终查询"]
    assert "检索规划" in run.detail and "1 路查询" in run.detail
    assert not any(word in run.detail for word in ("草稿", "最终查询", "内部原文"))


@pytest.mark.parametrize("raw", [
    '<think>{"queries":["思考草稿"]}</think>',
    '<thinking>{"queries":["思考草稿"]}',
    '[{"queries":["错误层级"]}]',
    '结果：[ {"queries":["错误层级"]} ]',
    '```json\n{"queries":["未闭合"]}',
])
async def test_plan_rejects_drafts_and_incomplete_envelopes(store, monkeypatch, raw):
    _patch_light_llm(monkeypatch, raw)
    plan = await _retriever(store).plan_retrieval("原文")
    assert plan.queries == ["原文"]


@pytest.mark.parametrize("stage", ["associations", "rerank"])
async def test_postprocessing_shares_deadline_and_preserves_retrieved_facts(store, monkeypatch, stage):
    import asyncio
    from unittest.mock import AsyncMock, MagicMock

    from agent.llm.model_api import ModelAPI
    from agent.memory.cognee.config import CogneeConfig
    from core import config

    result = MemorySearchResult(id="mem:1", snippet="小李的最新地址在南京，旧地址已失效", score=.9)
    other = MemorySearchResult(id="mem:2", snippet="另一份地址清单", score=.75)
    models = MagicMock(spec=ModelAPI)
    models.list_models.return_value = ["rank"]
    retriever = MemoryRetriever(store, _NullEmbedder(), models=models)
    monkeypatch.setattr(retriever, "plan_retrieval", AsyncMock(return_value=RetrievalPlan(queries=["最新地址"])))
    monkeypatch.setattr(retriever, "_cognee_config", lambda: CogneeConfig(enabled=False))
    monkeypatch.setattr(store, "search_unified", AsyncMock(return_value=[result, other]))
    monkeypatch.setattr(retriever, "_expand_associations", AsyncMock(return_value=[result, other]))
    cancelled = asyncio.Event()
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 60
    get_config_float = config.get_config_float
    monkeypatch.setattr(config, "get_config_float", lambda key, default=0.0:
                        120.0 if key == "memory_recall_timeout_seconds" else get_config_float(key, default))
    timeouts: list[asyncio.Timeout] = []
    timeout_at = asyncio.timeout_at

    def track_timeout(when: float | None) -> asyncio.Timeout:
        guard = timeout_at(when)
        timeouts.append(guard)
        return guard

    monkeypatch.setattr(asyncio, "timeout_at", track_timeout)

    async def slow(*args, **kwargs):
        # 到达待验证阶段后再触发期限，避免将 CI 调度开销当成被测耗时。
        if stage == "rerank":
            assert loop.time() < timeouts[-1].when() < deadline
            assert 0 < kwargs["timeout"] <= 1.
        else:
            assert loop.time() < timeouts[-1].when() < deadline
        timeouts[-1].reschedule(loop.time())
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    if stage == "associations":
        monkeypatch.setattr(retriever, "_expand_associations", slow)
        models.list_models.return_value = []
    else:
        monkeypatch.setattr(models, "rerank", slow)
    _, messages = await asyncio.wait_for(retriever.recall_split(
        [{"role": "user", "content": "最新地址"}], deadline=deadline), timeout=5)
    assert "小李的最新地址在南京" in str(messages) and cancelled.is_set()


@pytest.mark.asyncio
async def test_plan_retrieval_falls_back_on_garbage(store, monkeypatch) -> None:
    query = "这是一段足够长的对话上下文" * 4
    _patch_light_llm(monkeypatch, "模型自由发挥不想输出 JSON")
    plan = await _retriever(store).plan_retrieval(query)
    assert plan.queries == [query]
    assert plan.deep_needed is False


@pytest.mark.asyncio
async def test_plan_retrieval_falls_back_on_error(store, monkeypatch) -> None:
    query = "这是一段足够长的对话上下文" * 4
    _patch_light_llm(monkeypatch, RuntimeError("llm down"))
    plan = await _retriever(store).plan_retrieval(query)
    assert plan.queries == [query]


@pytest.mark.asyncio
async def test_short_query_still_uses_semantic_planning(store, monkeypatch) -> None:
    called = {"n": 0}

    import agent.memory.dedup as dedup_mod

    async def _should_not_call(prompt: str, **kwargs):
        called["n"] += 1
        return "{}"

    monkeypatch.setattr(dedup_mod, "light_llm", _should_not_call)
    plan = await _retriever(store).plan_retrieval("短查询")
    assert called["n"] == 1
    assert plan.queries == ["短查询"]


@pytest.mark.asyncio
async def test_plan_retrieval_timeout_falls_back(store, monkeypatch) -> None:
    """预算超时回退原查询：wait_for 收口 LLM 调用与实体解析全程。"""
    import asyncio

    import agent.memory.dedup as dedup_mod

    async def _slow(prompt: str, **kwargs):
        await asyncio.sleep(30)
        return "{}"

    monkeypatch.setattr(dedup_mod, "light_llm", _slow)
    query = "这是一段足够长的对话上下文" * 4
    plan = await _retriever(store).plan_retrieval(query, timeout=0.05)
    assert plan.queries == [query]
    assert plan.deep_needed is False


# ==================================================================
# 规划预算派生
# ==================================================================

def test_plan_budget_derivation(monkeypatch) -> None:
    """规划默认有完整的 30 秒，显式总时限与已用掉的分级时间都不能被重置。"""
    from agent.memory.recall_policy import plan_budget_seconds, recall_timeout_seconds

    values: dict[str, float] = {}
    monkeypatch.setattr(
        "core.config.get_config_float", lambda key, default=0.0: values.get(key, default))
    monkeypatch.setattr("agent.memory.recall_policy.get_config_bool", lambda *args: True)
    assert recall_timeout_seconds() == 5.0
    assert recall_timeout_seconds(planning=True) == 35.0
    assert plan_budget_seconds() == plan_budget_seconds(35.0, remaining=34.0) == 30.0
    assert plan_budget_seconds(35.0, remaining=4.5) == 3.5
    assert plan_budget_seconds(35.0, remaining=0.3) == 0.3
    assert plan_budget_seconds(35.0, remaining=-1.0) == 0.0
    values["memory_plan_budget_seconds"] = 10.0
    assert recall_timeout_seconds(planning=True) == 15.0
    monkeypatch.setattr("agent.memory.recall_policy.get_config_bool", lambda *args: False)
    assert recall_timeout_seconds(planning=True) == 5.0
    values["memory_recall_timeout_seconds"] = 5.0
    assert recall_timeout_seconds(planning=True) == 5.0
    assert plan_budget_seconds(5.0) == 4.0
    assert plan_budget_seconds() == 10.0
    values["memory_plan_budget_seconds"] = 0.0
    assert plan_budget_seconds(5.0) == 2.0
    assert plan_budget_seconds() == 8.0
    assert plan_budget_seconds(1.0) == 1.0


# ==================================================================
# 多查询共识融合
# ==================================================================

def _item(rid: str, score: float, memory_id: str = "") -> MemorySearchResult:
    return MemorySearchResult(
        id=rid, snippet=f"内容{rid}", score=score,
        source="cognee_chunk" if rid.startswith("cognee:") else "memory",
        provenance={"anelf_memory_id": memory_id} if memory_id else {},
    )


def test_merge_consensus_boosts_multi_lane_hits() -> None:
    shared_a = _item("cognee:1", 0.6, memory_id="7")   # 与原生 mem:7 同源
    shared_b = _item("mem:7", 0.8, memory_id="7")
    only_first = _item("mem:8", 0.85)

    merged = MemoryRetriever.merge_consensus(
        [[shared_a, only_first], [shared_b]],
        limit=10,
    )
    ids = [r.id for r in merged]
    # 同 anelf_memory_id 的两路命中合并为一条（取最高分），且获得共识加成后置顶
    assert ids.count("mem:7") + ids.count("cognee:1") == 1
    assert merged[0].id == "mem:7"
    assert merged[0].score == pytest.approx(min(1.0, 0.8 * 1.1), abs=0.001)
    # 单路命中的分数不受加成
    only = next(r for r in merged if r.id == "mem:8")
    assert only.score == 0.85


def test_merge_consensus_respects_limit() -> None:
    lanes = [[_item(f"mem:{i}", 0.5) for i in range(10)]]
    assert len(MemoryRetriever.merge_consensus(lanes, limit=3)) == 3


def test_plan_dataclass_defaults() -> None:
    plan = RetrievalPlan(queries=["q"])
    assert plan.entities == [] and plan.node_keys == [] and plan.node_labels == []
    assert plan.deep_needed is False and plan.rationale == ""
