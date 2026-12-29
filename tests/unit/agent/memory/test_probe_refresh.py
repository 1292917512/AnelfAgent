"""召回账本、生命周期、消费会话与上下文预算。"""

import asyncio
from unittest.mock import AsyncMock

import pytest

from agent.memory.memory_retriever import MemoryRetriever
from agent.memory.memory_types import MemoryEntry, MemorySearchResult, MemoryType, RetrievalPlan
from agent.memory.probe import DeepProbeHub
from agent.memory.probe_render import RecallBuffer, RecallDelta
from agent.memory.recall_fast import search_local
from agent.memory.recall_policy import RecallPolicy, recall_turn, set_turn_recall_policy
from core.conversation_scope import bind_scope, reset_scope


class NullEmbedder:
    available = False

    async def embed_query(self, query: str):
        return None


def test_cumulative_budget_only_records_presented_facts():
    hub = DeepProbeHub()
    state = hub.begin_reply("user_qq:1")
    state.buffer = RecallBuffer(400)
    hub._publish(state, 0, [RecallDelta("补充记忆", "首个事实", "mem:1", "首个事实")])
    first = state.rendered
    hub._publish(state, 0, [RecallDelta("补充记忆", "第二个事实", "mem:2", "第二个事实")])
    assert state.rendered.startswith(first)
    hub._publish(state, 0, [RecallDelta("图谱综合", "长" * 900, "mem:3", "长" * 900)])
    assert "首个事实" in state.rendered and "第二个事实" in state.rendered
    assert len(state.rendered) <= 400
    assert not state.ledger.seen_result("mem:3")
    hub._publish(state, 0, [RecallDelta("补充记忆", "可容纳的小事实", "mem:4", "小事实")])
    hub.acknowledge(state.scope, "预算省略")
    assert not state.ledger.seen_result("mem:4")
    assert state.prepared.seen_result("mem:4")
    hub.acknowledge(state.scope, state.rendered)
    assert state.ledger.seen_result("mem:4")
    assert not state.ledger.seen_result("mem:3")
    assert len(state.rendered) <= 400


def test_dialogue_correction_prioritizes_complete_new_facts_without_corrupting_ledgers():
    hub = DeepProbeHub()
    state = hub.begin_reply("user_qq:1")
    state.buffer = RecallBuffer(400)
    old = [RecallDelta("历史", f"原条件{i}" + "旧" * 81, f"mem:{i}") for i in range(3)]
    assert hub.publish(state.scope, 0, old) == 3
    hub.acknowledge(state.scope, old[1].text)
    base = RecallDelta("首轮", "基础召回尚未装配", "mem:9")
    hub.prepare_base(state.scope, [base])
    state.revision += 1
    fresh = [RecallDelta("补充", f"新条件{i}" + "新" * 87, f"mem:{i + 3}") for i in range(3)]
    assert hub.publish(state.scope, 0, fresh) == 0
    assert hub.publish(state.scope, 1, fresh + fresh) == 3
    assert len(state.rendered) <= 400
    assert all(fact.text in state.rendered for fact in fresh)
    assert hub.unseen(state.scope, [*old, base, *fresh]) == [old[0], old[2]]
    hub.acknowledge_base(state.scope, [])
    assert hub.unseen(state.scope, [base]) == [base]
    hub.acknowledge(state.scope, state.rendered)
    assert state.ledger.result_ids == {"mem:1", "mem:3", "mem:4", "mem:5"}
    previous = state.rendered
    state.revision += 1
    assert not hub.publish(state.scope, 2, [RecallDelta("补充", "长" * 900, "mem:6")])
    assert state.rendered == previous


def test_duplicate_candidates_within_one_batch_are_only_prepared_once():
    hub = DeepProbeHub()
    state = hub.begin_reply("user_qq:1")
    delta = RecallDelta("记忆", "同一事实", "mem:1", "同一事实")
    hub.publish(state.scope, state.revision, [delta, delta])
    assert state.rendered.count("同一事实") == 1
    assert len(state.buffer.facts) == 1


async def test_policy_change_rejects_late_result_and_keeps_presented_context(store, monkeypatch):
    import agent.memory.probe as probe_module

    hub = DeepProbeHub()
    monkeypatch.setattr(probe_module, "deep_probe_hub", hub)
    entered = asyncio.Event()

    async def slow_cognee(*args, revision):
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return [RecallDelta("深层记忆", "已经过期的结果", "mem:9", "过期结果")]

    monkeypatch.setattr(hub, "_collect_cognee", slow_cognee)
    async with recall_turn("user_qq:1"):
        state = hub.state_for("user_qq:1")
        hub._publish(state, 0, [RecallDelta("补充记忆", "已经展示的事实", "mem:1", "已展示")])
        previous = state.rendered
        collecting = asyncio.create_task(hub.collect(scope=state.scope, plan=RetrievalPlan(queries=["q"], deep_needed=True), store=store))
        await entered.wait()
        set_turn_recall_policy(RecallPolicy(level="off"), state.scope)
        await collecting
        assert state.rendered == previous
        assert not state.ledger.seen_result("mem:9")


async def test_old_turn_cleanup_cannot_remove_replacement():
    hub = DeepProbeHub(ttl_seconds=0)
    old = hub.begin_reply("user_qq:1", managed=True)
    hub.begin_reply("user_webui:2", managed=True)
    assert hub.state_for(old.scope) is old
    new = hub.begin_reply(old.scope, managed=True)
    await hub.end_reply(old.scope, expected=old)
    assert hub.state_for(old.scope) is new
    assert not hub._publish(old, old.revision, [RecallDelta("旧轮次", "过期结果")])
    assert not new.rendered
    await hub.end_reply(new.scope, expected=new)


async def test_manual_recall_records_consumer_not_searched_identity(store, monkeypatch):
    import agent.memory.tools as mem_tools

    hub = DeepProbeHub()
    monkeypatch.setattr(mem_tools, "deep_probe_hub", hub)
    monkeypatch.setattr(mem_tools, "_deps", lambda: mem_tools.MemoryToolDeps(store, None))
    await store.add(MemoryEntry(memory_type=MemoryType.SEMANTIC,
        content="小王的项目在青岛", tags=["user:qq:42"]))
    consumer = hub.begin_reply("user_webui:1#chat")
    other = hub.begin_reply("user_qq:42")
    token = bind_scope(consumer.scope)
    try:
        await mem_tools.recall("小王的项目", tags="user:qq:42")
    finally:
        reset_scope(token)
    assert consumer.ledger.content_keys
    assert not other.ledger.content_keys


async def test_results_returning_after_manual_recall_are_deduplicated(store):
    hub = DeepProbeHub()
    state = hub.begin_reply("user_qq:1")
    result = MemorySearchResult(id="mem:1", snippet="同一事实", score=1)
    deltas = await hub._memory_deltas([result], store, "补充记忆")
    hub.record(state.scope, results=[result])
    hub._publish(state, 0, deltas)
    assert not state.rendered


async def test_embedding_failure_keeps_local_tag_filter(store, monkeypatch):
    from types import SimpleNamespace

    await store.add(MemoryEntry(memory_type=MemoryType.SEMANTIC,
        content="航海项目将在青岛发布", tags=["topic:航海项目"]))
    await store.add(MemoryEntry(memory_type=MemoryType.SEMANTIC,
        content="另一个航海项目将在上海发布", tags=["topic:另一项目"]))
    retriever = MemoryRetriever(store, SimpleNamespace(embed_query=AsyncMock(side_effect=TimeoutError)))
    results = await search_local(retriever, "航海项目发布", tags=("topic:航海项目",))
    assert results
    assert all("topic:航海项目" in item.tags for item in results)


async def test_reapplying_policy_keeps_existing_probe(monkeypatch):
    import agent.memory.probe as probe_module

    hub = DeepProbeHub()
    monkeypatch.setattr(probe_module, "deep_probe_hub", hub)
    policy = RecallPolicy(level="fast")
    async with recall_turn("user_qq:1", policy):
        state = hub.state_for("user_qq:1")
        state.task = asyncio.create_task(asyncio.Event().wait())
        set_turn_recall_policy(policy, state.scope)
        await asyncio.sleep(0)
        assert not state.task.done()


@pytest.mark.parametrize("focus", [None, "attribute", "cue"])
async def test_zero_match_recent_material_is_bounded_and_distinct_from_evidence(store, monkeypatch, focus):
    from agent.memory.recall_policy import apply_adaptive_recall
    from agent.messages import build_entity_scope

    scope = build_entity_scope("group", "qq", "9")
    await store.add(MemoryEntry(memory_type=MemoryType.PERMANENT, content="固定规则"))
    for index in range(5):
        await store.add(MemoryEntry(memory_type=MemoryType.SEMANTIC, content=f"花卉测量记录 {index}"))
    retriever = MemoryRetriever(store, NullEmbedder())
    query = "zxyquasarvoid"
    monkeypatch.setattr(retriever, "plan_retrieval", AsyncMock(return_value=RetrievalPlan(queries=[query])))
    async with recall_turn(scope):
        apply_adaptive_recall(scope, RecallPolicy(level="deep", background=False), focus=focus)
        _, messages = await retriever.recall_split([{"role": "user", "content": query}], entity_scope=scope)
    text = "\n".join(m["content"] for m in messages)
    assert "固定规则" in text and "💡" not in text
    assert text.count("花卉测量记录") == (0 if focus else 2)
    assert ("近期背景" in text) == (focus is None)


async def test_fallback_facts_are_prepared_without_consuming_concurrent_probe(store, monkeypatch):
    import agent.memory.memory_retriever as retriever_module

    hub = DeepProbeHub()
    monkeypatch.setattr(retriever_module, "deep_probe_hub", hub)
    pin_id = await store.add(MemoryEntry(memory_type=MemoryType.PERMANENT, content="固定纪律"))
    recent_id = await store.add(MemoryEntry(memory_type=MemoryType.SEMANTIC, content="项目近期事实"))
    monkeypatch.setattr(store, "search_unified", AsyncMock(return_value=[]))
    retriever = MemoryRetriever(store, NullEmbedder())
    monkeypatch.setattr(retriever, "plan_retrieval", AsyncMock(return_value=RetrievalPlan(
        queries=["不相关的全新话题"], deep_needed=True)))
    seen: list[set[str]] = []

    async def probe(state, plan, store, revision, timeout):
        assert 0 < timeout <= 5.0
        seen.append(set(state.prepared.result_ids))
        assert not state.ledger.result_ids

    monkeypatch.setattr(hub, "_run", probe)
    # 同一时钟刻度跨过 512 秒边界，绝对截止时间转回相对时长可能向上舍入。
    with monkeypatch.context() as clock:
        clock.setattr(asyncio.get_running_loop(), "time", lambda: 511.7)
        await retriever.recall_split([{"role": "user", "content": "不相关的全新话题需要调查"}],
            entity_scope="user_qq:1", fire_probe=True)
    state = hub.state_for("user_qq:1")
    await state.task
    assert seen and {f"mem:{pin_id}", f"mem:{recent_id}"} <= state.prepared.result_ids
    assert not state.ledger.result_ids
    await hub.end_reply(state.scope)


@pytest.mark.parametrize("visible", [False, True])
async def test_early_probe_duplicates_wait_for_actual_base_visibility(visible):
    hub = DeepProbeHub()
    state = hub.begin_reply("user_qq:1")
    early = RecallDelta("深层记忆", "深探先返回的事实", "mem:1", "同一原文")
    base = RecallDelta("记忆", "基础召回的完整事实", "mem:1", "同一原文")
    assert hub.publish(state.scope, state.revision, [early])
    hub.prepare_base(state.scope, [base])
    assert not state.rendered and not state.ledger.result_ids
    assert hub.publish(state.scope, state.revision, [RecallDelta("关系", "独立的关系证据", "edge:2")])
    hub.acknowledge_base(state.scope, [{"role": "system", "content": base.text}] if visible else [])
    assert (early.text in state.rendered) is not visible
    assert "独立的关系证据" in state.rendered
    assert state.ledger.seen_result("mem:1") is visible
    assert not state.overlaps
    await hub.end_reply(state.scope)


async def test_reconciling_early_duplicates_releases_budget_for_independent_evidence():
    hub = DeepProbeHub()
    state = hub.begin_reply("user_qq:1")
    state.buffer = RecallBuffer(400)
    repeated = RecallDelta("深层记忆", "甲" * 260, "mem:1", "第一条原文")
    independent = RecallDelta("深层记忆", "乙" * 260, "mem:2", "第二条原文")
    hub.publish(state.scope, state.revision, [repeated])
    hub.prepare_base(state.scope, [repeated])
    hub.publish(state.scope, state.revision, [independent])
    assert independent.text in state.rendered and repeated.text not in state.rendered
    assert len(state.rendered) <= 400
    hub.acknowledge_base(state.scope, [{"role": "system", "content": repeated.text}])
    assert independent.text in state.rendered and repeated.text not in state.rendered
    await hub.end_reply(state.scope)


async def test_budget_omission_releases_initial_fact_for_supplement(store, monkeypatch):
    import agent.memory.memory_retriever as module
    from agent.context.preparation import apply_memory_budget
    from core.config import ConfigManager

    hub = DeepProbeHub()
    monkeypatch.setattr(module, "deep_probe_hub", hub)
    state = hub.begin_reply("user_qq:1")
    mid = await store.add(MemoryEntry(memory_type=MemoryType.SEMANTIC, content="必须先检查真实登录状态"))
    messages = await MemoryRetriever(store, NullEmbedder())._fallback_recent(1, scope=state.scope)
    ConfigManager.set("memory_inject_max_chars", 6000)
    limited = apply_memory_budget([{"role": "system", "content": "p" * 6000}, *messages])
    hub.acknowledge_base(state.scope, limited)
    assert not state.ledger.seen_result(f"mem:{mid}")
    delta = RecallDelta("记忆", "必须先检查真实登录状态", f"mem:{mid}", "必须先检查真实登录状态")
    assert hub.unseen(state.scope, [delta]) == [delta]
    assert hub.publish(state.scope, state.revision, [delta])
    hub.acknowledge(state.scope, state.rendered)
    assert state.ledger.seen_result(f"mem:{mid}")
    await hub.end_reply(state.scope)


async def test_access_commits_visible_native_revision_once_at_reply_close(store, monkeypatch):
    from types import SimpleNamespace

    import agent.memory.memory_retriever as retrieval
    from agent.mind.recall import refresh

    hub = DeepProbeHub()
    monkeypatch.setattr(retrieval, "deep_probe_hub", hub)
    monkeypatch.setattr(refresh, "deep_probe_hub", hub)
    state = hub.begin_reply("user_qq:1")
    worker = refresh.DialogueRecollection(SimpleNamespace(memory_store=store), state.scope, [])
    hits = []
    for text in ("完整证据", "预算裁剪", "已被更正", "追加追证", "固定记忆", "已撤回"):
        mid = await store.add(MemoryEntry(memory_type=MemoryType.SEMANTIC, content=text))
        hits.append(MemorySearchResult.from_entry(await store.get(mid), 1))
    hits[4].provenance["pinned"] = True
    retrieved = {hit.access_key() for hit in hits if hit is not hits[3]}
    messages = await MemoryRetriever(store, NullEmbedder()).format_results(
        hits, scope=state.scope, retrieved=retrieved,
    )
    for message in messages:
        message["content"] = message["content"].replace("预算裁剪", "预算…")
    for _ in range(2):
        worker.acknowledge(messages, [])
    ids = [hit.access_key()[0] for hit in hits]
    assert (await store.get(ids[0])).access_count == 0
    changed = await store.get(ids[2])
    changed.content = "新的说法"
    await store.update(changed)
    await store.delete(ids[5])
    await worker.close()
    await worker.close()
    assert [(await store.get(mid)).access_count for mid in ids[:5]] == [1, 0, 0, 0, 0]
    assert not await store.get(ids[5])
    await hub.end_reply(state.scope)


async def test_initial_fact_is_consumed_only_when_visible(store, monkeypatch):
    import agent.memory.memory_retriever as module
    hub = DeepProbeHub()
    monkeypatch.setattr(module, "deep_probe_hub", hub)
    state = hub.begin_reply("user_qq:1")
    mid = await store.add(MemoryEntry(memory_type=MemoryType.SEMANTIC, content="需要保留的明确约定"))
    messages = await MemoryRetriever(store, NullEmbedder())._fallback_recent(1, scope=state.scope)
    assert not state.ledger.seen_result(f"mem:{mid}")
    hub.acknowledge_base(state.scope, messages)
    assert state.ledger.seen_result(f"mem:{mid}")
    await hub.end_reply(state.scope)
