"""主标签记忆（main:hub）单元测试：骨架自愈 / 注入渲染 / pins 排除 / 工具侧守卫。"""

from __future__ import annotations

import json
from unittest.mock import Mock

import pytest

from agent.memory import hub
from agent.memory.memory_store import MemoryStore
from agent.memory.memory_types import MemoryEntry, MemorySearchResult, MemoryType


@pytest.fixture
def bound_store(store: MemoryStore):
    from agent.memory import tools as mem_tools

    mem_tools.memory_tools_port.set(mem_tools.MemoryToolDeps(store, None))
    yield mem_tools
    mem_tools.memory_tools_port.unbind()


class TestEnsureHub:
    async def test_creates_skeleton(self, store: MemoryStore) -> None:
        assert await hub.ensure_hub(store) is True
        entry = await hub.get_hub_entry(store)
        assert entry is not None
        assert entry.memory_type == MemoryType.PERMANENT
        assert hub.HUB_TAG in entry.tags
        assert entry.importance == 1.0
        assert "## 标签索引" in entry.content
        assert "## 即时记录" in entry.content

    async def test_idempotent(self, store: MemoryStore) -> None:
        assert await hub.ensure_hub(store) is True
        assert await hub.ensure_hub(store) is False
        entries = await store.search_by_tags([hub.HUB_TAG], limit=5)
        assert len(entries) == 1


class TestLoadHubBlock:
    async def test_missing_returns_empty(self, store: MemoryStore) -> None:
        assert await hub.load_hub_block(store) == ""

    async def test_renders_header_and_content(self, store: MemoryStore) -> None:
        await hub.ensure_hub(store)
        block = await hub.load_hub_block(store)
        assert block.startswith("[主标签记忆]")
        assert "## 标签索引" in block

    async def test_budget_preserves_index_and_recent_work(self, store: MemoryStore) -> None:
        from core.config import ConfigManager
        ConfigManager.set("memory_hub_inject_max_chars", 200)
        await store.add(MemoryEntry(memory_type=MemoryType.PERMANENT,
            content="## 标签索引\n资产入口" + "长期条目" * 200 + "\n## 即时记录\n等待扫码后再发探针",
            tags=hub.HUB_TAGS))
        block = await hub.load_hub_block(store)
        assert "超出注入预算已截断" in block
        assert "## 标签索引" in block and "等待扫码后再发探针" in block
        assert len(block) <= 200 + len(hub._INJECT_HEADER) + 1

    async def test_provider_reads_latest_hub_on_each_round(self, store, monkeypatch):
        from agent.context.providers import collect_provider_messages
        from core.context_provider import ContextProviderRegistry
        monkeypatch.setattr(ContextProviderRegistry, "_providers", {})
        hub.register_provider(store)
        await hub.ensure_hub(store)
        first = await collect_provider_messages(None, "user_qq:1")
        entry = await hub.get_hub_entry(store)
        entry.content = "## 标签索引\n工程入口\n## 即时记录\n等待扫码"
        await store.update(entry)
        second = await collect_provider_messages(None, "user_qq:1")
        assert first != second
        assert len(second) == 1 and "等待扫码" in second[0]["content"]
        assert second[0]["_layer"] == "provider"
        assert second[0]["_source"]["provider"] == "memory_hub"
        assert await collect_provider_messages(None, "user_qq:1") == second


class TestPinsExclusion:
    async def test_hub_not_in_permanent_pins(self, store: MemoryStore) -> None:
        from agent.memory.memory_retriever import MemoryRetriever

        retriever = MemoryRetriever(store, Mock())
        await hub.ensure_hub(store)
        await store.add(MemoryEntry(
            memory_type=MemoryType.PERMANENT, content="pinrule 核心规则",
            tags=["type:permanent", "topic:规则"], importance=1.0,
        ))
        pins = await retriever._load_permanent_pins([])
        assert pins, "普通永久记忆应出现在 pins 中"
        assert all(hub.HUB_TAG not in (p.tags or []) for p in pins)
        assert any("pinrule" in p.snippet for p in pins)

    async def test_hub_excluded_from_automatic_recall_but_readable(
        self, store: MemoryStore,
    ) -> None:
        from agent.memory.memory_retriever import MemoryRetriever
        from agent.memory.probe import DeepProbeHub

        retriever = MemoryRetriever(store, Mock())
        entry = MemoryEntry(
            memory_type=MemoryType.PERMANENT, content="过期工作窗口",
            tags=[*hub.HUB_TAGS, "user:qq:1"],
        )
        entry.id = await store.add(entry)
        rule = MemoryEntry(
            memory_type=MemoryType.SEMANTIC, content="操作前先查询密码本",
            tags=["user:qq:1"],
        )
        rule.id = await store.add(rule)
        results = [MemorySearchResult.from_entry(item, 1) for item in (entry, rule)]

        assert await retriever._load_entity_profiles(["user_qq:1"]) == []
        injected = [
            await retriever._format_unified_results(results),
            await retriever._fallback_recent(5),
        ]
        for messages in injected:
            text = json.dumps(messages, ensure_ascii=False)
            assert "操作前先查询密码本" in text
            assert "过期工作窗口" not in text
        deltas = await DeepProbeHub._memory_deltas(results, store, "记忆")
        assert len(deltas) == 1 and deltas[0].result_id == f"mem:{rule.id}"
        assert "过期工作窗口" in await hub.load_hub_block(store)
        assert (await store.search_by_tags([hub.HUB_TAG]))[0].id == entry.id


class TestHubToolGuards:
    async def test_upsert_matches_by_hub_tag_only(
        self, bound_store, store: MemoryStore,
    ) -> None:
        """附带额外标签覆写仍匹配同一 hub 条目（不会创建重复 hub）。"""
        r1 = json.loads(await bound_store.memorize(
            "v1 内容", tags="type:permanent,main:hub,topic:工作",
        ))
        assert r1["verdict"] == "stored"
        r2 = json.loads(await bound_store.memorize(
            "v2 内容", tags="type:permanent,main:hub",
        ))
        assert r2["verdict"] == "updated"
        entries = await store.search_by_tags([hub.HUB_TAG], limit=5)
        assert len(entries) == 1
        assert entries[0].content == "v2 内容"

    async def test_forget_hub_rejected(self, bound_store, store: MemoryStore) -> None:
        await bound_store.memorize("hub 内容", tags="type:permanent,main:hub")
        entry = await hub.get_hub_entry(store)
        assert entry is not None and entry.id is not None
        result = json.loads(await bound_store.forget(entry.id))
        assert "error" in result
        assert "禁止归档" in result["error"]
        assert await hub.get_hub_entry(store) is not None  # 仍活跃

    async def test_shared_tags_do_not_turn_the_directory_into_a_fact(self, bound_store, store):
        directory = json.loads(await bound_store.memorize("专题目录", tags="type:permanent,main:hub,topic:工作"))
        rule = json.loads(await bound_store.memorize("先核对工作安排", tags="type:permanent,topic:工作"))
        assert rule["id"] != directory["id"]
        for mid, tags in ((directory["id"], "type:permanent"), (rule["id"], "type:permanent,main:hub")):
            assert "error" in json.loads(await bound_store.update_memory(mid, tags=tags))
        assert (await hub.get_hub_entry(store)).content == "专题目录"

    async def test_forget_normal_memory_unaffected(
        self, bound_store, store: MemoryStore,
    ) -> None:
        mid = await store.add(MemoryEntry(
            memory_type=MemoryType.SEMANTIC, content="普通事实",
            tags=["type:fact"], importance=0.6,
        ))
        result = json.loads(await bound_store.forget(mid))
        assert result["ok"] is True

async def test_heartbeat_and_explicit_hub_creation_choose_one_id(store, bound_store):
    import asyncio

    _, reply = await asyncio.gather(hub.ensure_hub(store), bound_store.memorize(
        "handwritten navigation", tags="type:permanent,main:hub",
    ))
    entry = await hub.get_hub_entry(store)
    assert entry.id == json.loads(reply)["id"] and entry.content == "handwritten navigation"
    assert len(await store.search_by_tags(hub.HUB_TAGS)) == 1


async def test_pin_reviews_only_relations_and_keeps_ordinary_rules_editable(store, bound_store, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from agent import judgment
    from agent.judgment import ChoiceAnswer, JudgmentError
    from core.tool_errors import ErrorCause

    edge = await store.graph.add_relation("person:Ann", "可能是别名", "person:Bob", evidence="私下的推测")
    judge = AsyncMock()
    monkeypatch.setattr(judgment, "get_judgment_engine", lambda: SimpleNamespace(judge=judge))
    rule = json.loads(await bound_store.memorize("Annabelle and Bob submitted documents", tags="type:permanent,topic:rule"))
    assert rule["ok"]
    judge.assert_not_awaited()
    text = "Ann and Bob are the same person"
    for choice, probs in (("relation", {"relation": 1, "unclear": 0, "independent": 0}),
                          ("independent", {"independent": 1})):
        judge.return_value = SimpleNamespace(answers={"route": ChoiceAnswer(choice=choice, probabilities=probs,
                                                                            confidence=1)})
        assert "error" in json.loads(await bound_store.memorize(text, tags="type:permanent,topic:alias"))
        assert "error" in json.loads(await bound_store.update_memory(rule["id"], content=text))
    judge.side_effect = JudgmentError("temporarily unavailable", cause=ErrorCause.NETWORK, retryable=True)
    assert json.loads(await bound_store.update_memory(rule["id"], content=text))["retryable"]
    assert (await store.get(rule["id"])).content.startswith("Annabelle")
    legacy = await store.add(MemoryEntry(memory_type=MemoryType.PERMANENT, content=text, tags=["type:permanent","topic:legacy"]))
    calls = judge.await_count
    assert json.loads(await bound_store.memorize(text, tags="type:permanent,topic:legacy"))["id"] == legacy
    assert judge.await_count == calls
    assert (await store.graph.get_relation(edge["id"]))["verification"] == "pending"
    judge.side_effect = None
    judge.return_value = SimpleNamespace(answers={"route": ChoiceAnswer(choice="independent", confidence=1,
        probabilities={"relation": 0, "unclear": 0, "independent": 1})})
    independent = "Read Ann and Bob's reports separately before filing."
    assert json.loads(await bound_store.update_memory(rule["id"], content=independent))["ok"]
    assert judge.await_args.args[0] == {"content": independent, "pairs": [["Ann", "Bob"]]}
    assert await store.graph.set_relation_archived(edge["id"], True)
    judge.reset_mock()
    assert (await store.review_permanent_claim(text)).pairs == ()
    judge.assert_not_awaited()


async def test_graph_write_between_review_and_commit_cannot_promote_a_stale_claim(store):
    from agent.memory.graph.claims import RelationClaimError

    content = "Alex and Kim are the same person."
    review = await store.review_permanent_claim(content)
    item = MemoryEntry(memory_type=MemoryType.PERMANENT, content=content, tags=["topic:alias"])
    other = MemoryStore(store._db_path)
    try:
        await other.graph.add_relation("user:qq:7", "可能同人", "person:Kim", subject_label="Alex")
        with pytest.raises(RelationClaimError, match="重试"):
            await store.get_or_add_permanent(item, item.tags, actor="test", claim_review=review)
        assert not await store.find_permanent(item.tags)
        await other.graph.upsert_node("user:telegram:7", label="Alex")
        with pytest.raises(RelationClaimError):
            await store.get_or_add_permanent(item, item.tags, actor="test", claim_review=review)
        assert (await store.review_permanent_claim("user:telegram:7 and Kim")).pairs == ()
    finally:
        await other.close()
