"""遗忘与强化机制（memory_store）单元测试。"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from agent.config import BotConfigProvider, get_config_provider
from agent.memory.health import memory_warnings
from agent.memory.memory_store import MemoryStore
from agent.memory.memory_types import MemoryEntry, MemoryType
from core.config import ConfigManager


@pytest.fixture
def memory_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> BotConfigProvider:
    ConfigManager.set("mind_config_path", str(tmp_path / "mind.json"))
    monkeypatch.setattr("agent.config._provider", None)
    return get_config_provider()


def _entry(
    content: str = "测试记忆",
    memory_type: MemoryType = MemoryType.SEMANTIC,
    importance: float = 0.5,
    age_hours: float = 0.0,
    access_count: int = 0,
) -> MemoryEntry:
    return MemoryEntry(
        memory_type=memory_type,
        content=content,
        importance=importance,
        timestamp=time.time() - age_hours * 3600,
        access_count=access_count,
    )


class TestEffectiveScore:
    def test_permanent_always_max(self) -> None:
        e = _entry(memory_type=MemoryType.PERMANENT, importance=0.1, age_hours=9999)
        assert MemoryStore.compute_effective_score(e) == 1.0

    def test_fresh_high_importance(self) -> None:
        e = _entry(importance=0.9, age_hours=0)
        score = MemoryStore.compute_effective_score(e)
        assert score == pytest.approx(0.9, abs=0.01)

    def test_decay_half_life(self, memory_config: BotConfigProvider) -> None:
        entry = _entry(importance=0.8)
        now = entry.timestamp + 90 * 86400
        assert MemoryStore.compute_effective_score(entry, now) == pytest.approx(0.4)
        memory_config.save_mind_config(memory_time_decay_days=30)
        assert MemoryStore.compute_effective_score(entry, now) == pytest.approx(0.1)

    def test_access_reinforcement(self) -> None:
        plain = _entry(importance=0.5, access_count=0)
        reinforced = _entry(importance=0.5, access_count=20)
        assert (
            MemoryStore.compute_effective_score(reinforced)
            > MemoryStore.compute_effective_score(plain)
        )


class TestForgetWeakMemories:
    async def test_forgets_old_weak(self, store: MemoryStore) -> None:
        # 60 天前的低重要性、从未访问的记忆 → 应被遗忘了
        weak = _entry("陈年旧事", importance=0.1, age_hours=60 * 24, access_count=0)
        weak_id = await store.add(weak)
        # 新记忆不应被遗忘（最小年龄保护）
        fresh = _entry("新记忆", importance=0.1, age_hours=1, access_count=0)
        fresh_id = await store.add(fresh)

        report = await store.forget_weak_memories(min_age_days=30, score_threshold=0.08, min_keep_per_type=0)
        assert report["count"] == 1
        assert report["forgotten"][0]["id"] == weak_id
        assert await store.get(fresh_id) is not None

    async def test_forgetting_is_archived_and_restorable(self, store: MemoryStore) -> None:
        weak_id = await store.add(_entry(
            "可恢复的记忆", importance=0.1, age_hours=90 * 24, access_count=0,
        ))
        report = await store.forget_weak_memories(min_age_days=30, score_threshold=0.08, min_keep_per_type=0)
        assert report["count"] == 1
        # 已归档：不在活跃库，但在归档表
        assert await store.get(weak_id) is None
        archived = await store.list_archived()
        assert any(a["id"] == weak_id for a in archived)
        # 可恢复
        assert await store.restore_memory(weak_id)
        restored = await store.get(weak_id)
        assert restored is not None
        assert restored.content == "可恢复的记忆"

    async def test_permanent_exempt(self, store: MemoryStore) -> None:
        pid = await store.add(_entry(
            "永久规则", memory_type=MemoryType.PERMANENT,
            importance=0.1, age_hours=365 * 24, access_count=0,
        ))
        report = await store.forget_weak_memories(min_age_days=1, score_threshold=0.99, min_keep_per_type=0)
        assert report["count"] == 0
        assert await store.get(pid) is not None

    async def test_reinforced_memory_survives(self, store: MemoryStore) -> None:
        # 老记忆但频繁访问 → 有效分高 → 不遗忘
        strong = _entry("常用知识", importance=0.5, age_hours=60 * 24, access_count=100)
        strong_id = await store.add(strong)
        report = await store.forget_weak_memories(min_age_days=30, score_threshold=0.08, min_keep_per_type=0)
        assert report["count"] == 0
        assert await store.get(strong_id) is not None


class TestEnforceTypeLimits:
    async def test_health_and_archival_follow_configured_limits(
        self, store: MemoryStore, memory_config: BotConfigProvider,
    ) -> None:
        health = await store.get_health_status()
        assert (health["warn_threshold"], health["max_per_type"]) == (4000, 5000)
        assert not memory_warnings({"semantic": 3999, "episodic": 3999})
        assert "数量较多" in memory_warnings({"semantic": 4000})[0]
        assert "已达上限" in memory_warnings({"semantic": 5000})[0]

        memory_config.save_mind_config(memory_warn_threshold=1, memory_max_per_type=2)
        memory_config.reload()
        for i in range(3):
            await store.add(_entry(f"记忆{i}"))
        assert await store.enforce_type_limits() == {"semantic": 1}
        health = await store.get_health_status()
        assert (health["warn_threshold"], health["max_per_type"]) == (1, 2)
        assert "2/2" in health["warnings"][0]

    async def test_excess_removed(self, store: MemoryStore) -> None:
        for i in range(5):
            await store.add(_entry(f"记忆{i}", importance=0.1 * (i + 1)))
        removed = await store.enforce_type_limits(max_per_type=3)
        assert removed.get("semantic") == 2
        assert await store.count(MemoryType.SEMANTIC) == 3
        # 保留的应是重要性最高的
        entries = await store.list_recent(limit=10, memory_type=MemoryType.SEMANTIC)
        importances = [e.importance for e in entries]
        assert 0.5 in importances and 0.1 not in importances

    async def test_permanent_unlimited(self, store: MemoryStore) -> None:
        for i in range(5):
            await store.add(_entry(f"永久{i}", memory_type=MemoryType.PERMANENT))
        removed = await store.enforce_type_limits(max_per_type=2)
        assert "permanent" not in removed
        assert await store.count(MemoryType.PERMANENT) == 5


class TestReinforcement:
    async def test_record_access_boosts_importance(self, store: MemoryStore) -> None:
        mid = await store.add(_entry("知识", importance=0.5))
        await store.record_access([mid])
        entry = await store.get(mid)
        assert entry.access_count == 1
        assert entry.importance == pytest.approx(0.52, abs=0.001)

    async def test_importance_capped(self, store: MemoryStore) -> None:
        mid = await store.add(_entry("知识", importance=0.99))
        await store.record_access([mid, mid])
        entry = await store.get(mid)
        assert entry.importance <= 1.0

    async def test_permanent_not_boosted(self, store: MemoryStore) -> None:
        mid = await store.add(_entry("永久", memory_type=MemoryType.PERMANENT, importance=0.5))
        await store.record_access([mid])
        entry = await store.get(mid)
        assert entry.access_count == 1
        assert entry.importance == 0.5


class TestSimilarMerge:
    @pytest.mark.parametrize("difference", ["content", "source", "tags", "metadata", "none"])
    async def test_automatic_merge_preserves_distinct_facts_and_origins(
        self, store: MemoryStore, difference: str,
    ) -> None:
        from agent.memory.consolidator import MemoryConsolidator

        first = _entry("蓝鸢项目部署在杭州", importance=0.7)
        first.source = "source-a"
        first.tags = ["project:蓝鸢"]
        first.embedding = [1.0, 0.0, 0.0]
        second = first.model_copy(deep=True)
        if difference == "content":
            second.content = "蓝鸢项目部署在南京"
        elif difference == "source":
            second.source = "source-b"
        elif difference == "tags":
            second.tags = ["project:蓝鸢", "future:extended"]
        elif difference == "metadata":
            second.metadata = {"evidence": "another source"}
        ids = [await store.add(first), await store.add(second)]

        report = await MemoryConsolidator(store).consolidate()
        assert report.merged_count == (1 if difference == "none" else 0)
        remaining = [await store.get(entry_id) for entry_id in ids]
        assert all(entry is not None for entry in remaining)
        assert sum(entry.importance > 0 for entry in remaining if entry is not None) == (
            1 if difference == "none" else 2
        )

    async def test_find_and_merge_similar(self, store: MemoryStore) -> None:
        vec_a = [1.0, 0.0, 0.0]
        vec_b = [0.99, 0.01, 0.0]
        a_id = await store.add(_entry("相似记忆A", importance=0.6))
        b_id = await store.add(_entry("相似记忆B", importance=0.4))
        await store.update(MemoryEntry(
            id=a_id, memory_type=MemoryType.SEMANTIC, content="相似记忆A",
            importance=0.6, tags=["topic:x"],
        ), new_embedding=vec_a)
        await store.update(MemoryEntry(
            id=b_id, memory_type=MemoryType.SEMANTIC, content="相似记忆B",
            importance=0.4, tags=["topic:y"],
        ), new_embedding=vec_b)

        pairs = await store.find_similar_memories(0.92)
        assert len(pairs) == 1
        assert pairs[0][2] > 0.92

        keep, drop = (a_id, b_id) if pairs[0][0].id == a_id else (b_id, a_id)
        assert await store.merge_into_keep(keep, [drop], actor="test")
        # drop 软标记不物理删除：importance=0 且谱系指向 keep
        dropped = await store.get(drop)
        assert dropped is not None
        assert dropped.importance == 0
        assert dropped.metadata["merged_into"] == keep
        merged = await store.get(keep)
        assert set(merged.tags) == {"topic:x", "topic:y"}
        assert merged.metadata["merged_from"] == [drop]
        # drop 的 mem:ID 经 resolve 重定向到 keep
        resolution = await store.resolve(drop)
        assert resolution["status"] == "active"
        assert resolution["entry"].id == keep
        assert resolution["chain"] == [drop]


class TestRelaxImportance:
    async def test_never_accessed_uses_creation_time_and_visits_next_page(self, store: MemoryStore) -> None:
        fresh = await store.add(_entry("新记忆", importance=0.9))
        db = await store._get_db()
        old = int((time.time() - 30 * 86400) * 1e9)
        await db.executemany(
            "INSERT INTO memories(type,content,importance,ts_ns) VALUES('semantic',?,0.9,?)",
            [(f"旧记忆 {i}", old) for i in range(501)],
        )
        await db.commit()
        assert await store.relax_importance(stale_days=14, rate=0.1) == 500
        assert (await store.get(fresh)).importance == 0.9
        assert await store.relax_importance(stale_days=14, rate=0.1) == 1
        aged = await (await db.execute("SELECT COUNT(*) FROM memories WHERE importance < 0.9")).fetchone()
        assert aged[0] == 501

    async def test_stale_high_importance_relaxed(self, store: MemoryStore) -> None:
        mid = await store.add(_entry("强化过的记忆", importance=0.9, age_hours=24 * 20))
        adjusted = await store.relax_importance(stale_days=14, rate=0.1)
        assert adjusted == 1
        entry = await store.get(mid)
        # 0.5 + (0.9 - 0.5) * 0.9 = 0.86
        assert entry.importance == pytest.approx(0.86, abs=0.001)

    async def test_recently_accessed_exempt(self, store: MemoryStore) -> None:
        mid = await store.add(_entry("刚被想起的记忆", importance=0.9, age_hours=24 * 20))
        await store.record_access([mid])
        adjusted = await store.relax_importance(stale_days=14, rate=0.1)
        assert adjusted == 0
        entry = await store.get(mid)
        assert entry.importance == pytest.approx(0.92, abs=0.001)

    async def test_permanent_exempt(self, store: MemoryStore) -> None:
        await store.add(_entry("永久记忆", memory_type=MemoryType.PERMANENT, importance=1.0, age_hours=24 * 20))
        assert await store.relax_importance(stale_days=14, rate=0.1) == 0

    async def test_below_baseline_untouched(self, store: MemoryStore) -> None:
        mid = await store.add(_entry("低重要性记忆", importance=0.3, age_hours=24 * 20))
        assert await store.relax_importance(stale_days=14, rate=0.1) == 0
        entry = await store.get(mid)
        assert entry.importance == pytest.approx(0.3, abs=0.001)

    async def test_zero_rate_disabled(self, store: MemoryStore) -> None:
        await store.add(_entry("记忆", importance=0.9, age_hours=24 * 20))
        assert await store.relax_importance(stale_days=14, rate=0.0) == 0

    async def test_access_shield_slows_relax(self, store: MemoryStore) -> None:
        # 检索练习效应：历史访问越多的记忆回归越慢
        plain_id = await store.add(_entry("很少想起", importance=0.9, age_hours=24 * 20))
        shielded_id = await store.add(_entry("常被想起", importance=0.9, age_hours=24 * 20))
        db = await store._get_db()
        await db.execute(
            "UPDATE memories SET access_count=20 WHERE id=?", (shielded_id,),
        )
        await db.commit()

        adjusted = await store.relax_importance(stale_days=14, rate=0.1)
        assert adjusted == 2
        plain = await store.get(plain_id)
        shielded = await store.get(shielded_id)
        # 无护盾：0.5 + 0.4 × 0.9 = 0.86；20 次访问护盾 ÷(1+ln20) ≈ ÷4.0 → 0.89
        assert plain.importance == pytest.approx(0.86, abs=0.001)
        assert shielded.importance == pytest.approx(0.89, abs=0.001)
        assert shielded.importance > plain.importance


class TestPurgeTombstone:
    async def _archive_with_backdate(
        self, store: MemoryStore, content: str, days: int = 100,
    ) -> int:
        """新增并归档一条记忆，归档时间回拨指定天数（满足 purge 保留期）。"""
        mid = await store.add(_entry(content, importance=0.6))
        assert await store.archive_memory(mid)
        db = await store._get_db()
        backdated_ns = int((time.time() - days * 86400) * 1e9)
        await db.execute(
            "UPDATE memories_archive SET archived_at_ns=? WHERE id=?",
            (backdated_ns, mid),
        )
        await db.commit()
        return mid

    async def test_purge_leaves_tombstone(self, store: MemoryStore) -> None:
        mid = await self._archive_with_backdate(store, "tombanchor 会被物理删除的记忆")

        deleted = await store.purge_archived_memories(90)
        assert deleted == 1
        assert await store.count_archived() == 0
        assert await store.count_tombstones() == 1
        # 归档原文已删除，墓碑仍可经 gist 检索到
        hits = await store.search_forgotten("tombanchor")
        assert len(hits) == 1
        assert hits[0]["kind"] == "tombstone"
        assert hits[0]["memory_id"] == mid
        assert "会被物理删除" in hits[0]["gist"]
        assert hits[0]["score"] <= 0.3

    async def test_tombstone_gist_truncated(self, store: MemoryStore) -> None:
        long_content = "长内容 " + "字" * 500
        await self._archive_with_backdate(store, long_content)
        await store.purge_archived_memories(90)
        db = await store._get_db()
        cursor = await db.execute("SELECT gist FROM memories_tombstone")
        row = await cursor.fetchone()
        assert row is not None
        assert row["gist"] == long_content[:200]

    async def test_tombstone_cap_fifo(self, store: MemoryStore) -> None:
        oldest = await self._archive_with_backdate(store, "capanchor 最老的记忆", days=120)
        await self._archive_with_backdate(store, "capanchor 中间的记忆", days=110)
        newest = await self._archive_with_backdate(store, "capanchor 最新的记忆", days=100)

        deleted = await store.purge_archived_memories(90, tombstone_max_rows=2)
        assert deleted == 3
        assert await store.count_tombstones() == 2
        # FIFO：最老归档的墓碑被淘汰，较新的两条保留
        hits = await store.search_forgotten("capanchor")
        kept_ids = {h["memory_id"] for h in hits}
        assert kept_ids != set()
        assert oldest not in kept_ids
        assert newest in kept_ids

    async def test_tombstone_cap_zero_unlimited(self, store: MemoryStore) -> None:
        for i in range(3):
            await self._archive_with_backdate(store, f"zeroanchor 记忆{i}", days=100 + i)
        await store.purge_archived_memories(90, tombstone_max_rows=0)
        assert await store.count_tombstones() == 3


class TestSearchForgotten:
    async def test_archive_exact_top_k_across_pages_without_keyword_overlap(self, store: MemoryStore) -> None:
        from agent.memory.memory_utils import pack_embedding

        db = await store._get_db()
        rows = [(i, "semantic", f"历史资料{i}", 1, 2, pack_embedding([1, (1005 - i) / 1005]))
                for i in range(1, 1006)]
        await db.executemany(
            "INSERT INTO memories_archive(id,type,content,ts_ns,archived_at_ns,embedding_blob) VALUES(?,?,?,?,?,?)",
            rows,
        )
        await db.commit()
        hits = await store.search_forgotten("措辞完全不同的提问", [1, 0], limit=3)
        assert [hit["id"] for hit in hits] == [1005, 1004, 1003]
        assert all(hit["kind"] == "archived" for hit in hits)
        assert (await (await db.execute("SELECT COUNT(*) FROM memories_archive")).fetchone())[0] == 1005

    async def test_keyword_signal_not_suppressed_by_weaker_vector_hit(self, store: MemoryStore) -> None:
        import math

        entry = _entry("keywordanchor 保留的历史")
        entry.embedding = [0.31, math.sqrt(1 - 0.31 ** 2)]
        mid = await store.add(entry)
        assert await store.archive_memory(mid)
        hits = await store.search_forgotten("keywordanchor", [1, 0], limit=1)
        assert hits[0]["id"] == mid
        assert hits[0]["score"] == pytest.approx(0.35)

    async def test_archived_keyword_hit(self, store: MemoryStore) -> None:
        mid = await store.add(_entry("forgotanchor 被遗忘的知识", importance=0.6))
        assert await store.archive_memory(mid)

        hits = await store.search_forgotten("forgotanchor")
        assert len(hits) == 1
        assert hits[0]["kind"] == "archived"
        assert hits[0]["id"] == mid
        assert hits[0]["score"] == pytest.approx(0.35)
        assert "被遗忘的知识" in hits[0]["content"]

    async def test_archived_vector_hit_outranks_keyword(self, store: MemoryStore) -> None:
        entry = _entry("vecanchor 向量记忆", importance=0.6)
        entry.embedding = [1.0, 0.0, 0.0]
        mid = await store.add(entry)
        assert await store.archive_memory(mid)

        hits = await store.search_forgotten("无关键词命中", [1.0, 0.0, 0.0])
        assert len(hits) == 1
        assert hits[0]["kind"] == "archived"
        assert hits[0]["score"] == pytest.approx(1.0, abs=0.01)

    async def test_active_memory_not_in_forgotten(self, store: MemoryStore) -> None:
        await store.add(_entry("liveanchor 活跃记忆", importance=0.6))
        hits = await store.search_forgotten("liveanchor")
        assert hits == []


class TestManualForgetArchived:
    @pytest.mark.parametrize("path", ["manual", "weak", "limit", "low"])
    async def test_goals_and_live_goal_links_survive_all_archive_paths(
        self, store: MemoryStore, path: str,
    ) -> None:
        goal = _entry(json.dumps({"goal_id": "g1", "status": "active"}), importance=0.01, age_hours=2400)
        goal.source = "goal"
        # 兼容旧条目：没有 metadata.goal_id 时仍从 JSON 文档定位关联。
        goal_id = await store.add(goal)
        linked = _entry("目标依据", importance=0.01, age_hours=2400)
        linked.tags = ["goal:g1"]
        linked_id = await store.add(linked)
        ordinary = linked.model_copy(deep=True, update={"id": None, "content": "相似但无关的标签", "tags": ["goal:g10"]})
        ordinary_id = await store.add(ordinary)

        if path == "manual":
            from agent.memory import tools as mem_tools
            mem_tools.memory_tools_port.set(mem_tools.MemoryToolDeps(store, None))
            try:
                for mid in (goal_id, linked_id):
                    result = json.loads(await mem_tools.forget(mid))
                    assert result["cause"] == "state"
                    assert "get_goal" in result["hint"]
                assert json.loads(await mem_tools.forget(ordinary_id))["ok"]
            finally:
                mem_tools.memory_tools_port.unbind()
        elif path == "weak":
            report = await store.forget_weak_memories(min_keep_per_type=0)
            assert [item["id"] for item in report["forgotten"]] == [ordinary_id]
        elif path == "limit":
            assert await store.enforce_type_limits(max_per_type=1) == {"semantic": 1}
        else:
            assert await store.cleanup_low_importance() == 1

        assert await store.get(goal_id) is not None
        assert await store.get(linked_id) is not None
        assert (await store.resolve(ordinary_id))["status"] == "archived"
        # 目标清理后解除关联保护；不存在的 goal 标签不会造成永久保留。
        assert await store.delete(goal_id)
        assert await store.archive_memory(linked_id)

    async def test_archive_rechecks_current_version_and_goal_links(self, store: MemoryStore) -> None:
        mid = await store.add(_entry("将被修改的材料"))
        stale = await store.get(mid)
        assert stale is not None
        current = stale.model_copy(deep=True, update={"content": "新增事实"})
        assert await store.update(current)
        db = await store._get_db()
        async with store._tx(db):
            assert not await store._archive_entry(db, stale, "stale decision")
        goal = _entry(json.dumps({"goal_id": "g1", "status": "active"}))
        goal.source = "goal"
        await store.add(goal)
        current.tags = ["goal:g1"]
        assert await store.update(current)
        assert not await store.archive_memory(mid)
        assert (await store.get(mid)).content == "新增事实"

    @pytest.mark.parametrize("status", ["completed", "cancelled"])
    async def test_terminal_plan_and_its_links_can_still_be_archived(
        self, store: MemoryStore, status: str,
    ) -> None:
        plan = _entry(json.dumps({"goal_id": "plan1", "status": status}))
        plan.source = "goal"
        plan.metadata = {"kind": "present_plan"}
        mid = await store.add(plan)
        linked = _entry("已结束计划的材料")
        linked.tags = ["goal:plan1"]
        linked_id = await store.add(linked)
        assert await store.archive_memory(mid)
        assert await store.archive_memory(linked_id)

    async def test_new_access_invalidates_automatic_archive_snapshot(self, store: MemoryStore) -> None:
        mid = await store.add(_entry("已重新使用的记忆", importance=0.01, age_hours=2400))
        stale = await store.get(mid)
        assert stale is not None
        await store.record_access([mid])
        db = await store._get_db()
        async with store._tx(db):
            assert not await store._archive_entry(db, stale, "outdated score")
        assert await store.get(mid) is not None

    async def test_forget_archives_and_restorable(self, store: MemoryStore) -> None:
        from agent.memory import tools as mem_tools

        mem_tools.memory_tools_port.set(mem_tools.MemoryToolDeps(store, None))
        try:
            mid = await store.add(_entry("待遗忘的记忆", importance=0.7))

            result = json.loads(await mem_tools.forget(mid))
            assert result["ok"] is True
            assert await store.get(mid) is None
            archived = await store.list_archived()
            assert any(a["id"] == mid and a["reason"] == "manual_forget" for a in archived)

            assert await store.restore_memory(mid) is True
        finally:
            mem_tools.memory_tools_port.unbind()
        assert (await store.get(mid)).content == "待遗忘的记忆"


class TestCleanupLowImportanceArchived:
    async def test_cleanup_archives_instead_of_delete(self, store: MemoryStore) -> None:
        mid = await store.add(_entry(
            "极低重要性老记忆", importance=0.01, age_hours=24 * 100,
        ))
        removed = await store.cleanup_low_importance(threshold=0.05, max_age_hours=24 * 90)
        assert removed == 1
        assert await store.get(mid) is None
        archived = await store.list_archived()
        assert any(a["id"] == mid for a in archived)
        assert await store.restore_memory(mid) is True
