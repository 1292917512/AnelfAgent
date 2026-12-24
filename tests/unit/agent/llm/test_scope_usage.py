"""会话级用量统计（agent.llm.scope_usage + sqlite_backend.scope_usage）单元测试。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from agent.llm.scope_usage import ScopeUsageStats
from agent.llm.types import UsageInfo
from agent.messages import build_entity_scope
from agent.storage.sqlite_backend import SqliteBackend


def _usage(prompt: int = 100, completion: int = 50, cache_read: int = 80) -> UsageInfo:
    return UsageInfo(
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=prompt + completion,
        cache_read_input_tokens=cache_read,
    )


class TestScopeUsageStats:
    async def test_completed_scopes_flush_late_usage_and_turn_only_updates(self, monkeypatch) -> None:
        from agent.llm import scope_usage

        monkeypatch.setattr(scope_usage, "_MAX_SCOPES", 2)
        writes = []

        async def save(batch):
            writes.append(batch)

        stats = ScopeUsageStats(save)
        for uid in range(1, 6):
            scope = build_entity_scope("user", "qq", str(uid))
            stats.record(scope, _usage())
            await stats.finish_turn(scope)
            stats.record(scope, _usage())
        await stats.finish_turn(build_entity_scope("user", "qq", "extra"))
        assert len(writes) == 6
        assert sum(row["llm_calls"] for batch in writes for row in batch.values()) == 10
        assert sum(row["turns"] for batch in writes for row in batch.values()) == 6
        assert stats.snapshot() == {}

    async def test_cancelled_writer_preserves_inflight_and_new_usage(self) -> None:
        started = asyncio.Event()
        cancel_write = asyncio.Event()
        rows = []

        async def save(batch):
            if not started.is_set():
                started.set()
                await cancel_write.wait()
                raise asyncio.CancelledError
            rows.append(batch[scope])

        stats = ScopeUsageStats(save)
        scope = "user_qq:1"
        stats.record(scope, _usage())
        task = asyncio.create_task(stats.flush())
        await asyncio.wait_for(started.wait(), 2)
        stats.record(scope, _usage())
        cancel_write.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        await stats.finish_turn(scope)
        assert len(rows) == 1
        assert rows[0]["llm_calls"] == 2 and rows[0]["turns"] == 1
        assert stats.snapshot() == {}

    async def test_record_accumulates_and_flushes(self) -> None:
        flushed: list = []

        async def cb(batch):
            flushed.extend(batch.items())

        s = ScopeUsageStats(flush_callback=cb)
        s.record("user_qq:1", _usage())
        s.record("user_qq:1", _usage(prompt=10, completion=5, cache_read=0))
        await s.finish_turn("user_qq:1")
        scope, delta = flushed[-1]
        assert scope == "user_qq:1"
        assert delta["llm_calls"] == 2
        assert delta["prompt_tokens"] == 110
        assert delta["total_tokens"] == 165
        assert delta["turns"] == 1

    async def test_flush_failure_rolls_back_pending(self) -> None:
        calls = {"n": 0}

        async def cb(batch):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("db down")

        s = ScopeUsageStats(flush_callback=cb)
        s.record("user_qq:1", _usage())
        await s.flush()  # 失败：pending 回滚
        await s.flush()  # 重试：再次携带增量
        assert calls["n"] == 2

    def test_empty_scope_skipped(self) -> None:
        s = ScopeUsageStats()
        s.record("", _usage())  # 不抛、不累计
        assert s.snapshot() == {}

    async def test_turn_without_record_creates_entry(self) -> None:
        s = ScopeUsageStats()
        await s.finish_turn("user_qq:9")
        assert s.snapshot()["user_qq:9"]["turns"] == 1

    def test_snapshot_hides_internal_fields(self) -> None:
        s = ScopeUsageStats()
        s.record("user_qq:1", _usage())
        snap = s.snapshot()["user_qq:1"]
        assert "_pending" not in snap
        assert snap["llm_calls"] == 1

    async def test_auto_flush_after_threshold(self) -> None:
        from core.config import ConfigManager
        ConfigManager.set("usage_stats_flush_every", 2)
        flushed: list = []
        written = asyncio.Event()

        async def cb(batch):
            flushed.extend(batch)
            written.set()

        s = ScopeUsageStats(flush_callback=cb)
        s.record("user_qq:1", _usage())
        s.record("user_qq:1", _usage())  # 达阈值 2 → 自动排入 flush
        await asyncio.wait_for(written.wait(), 3)
        assert flushed == ["user_qq:1"]


class TestScopeUsageSqlite:
    async def test_cancel_after_sql_commit_does_not_replay_usage(self, sqlite, monkeypatch):
        db = await sqlite._get_db()
        committed = asyncio.Event()
        release = asyncio.Event()
        commit = db.commit

        async def pause_after_commit():
            await commit()
            committed.set()
            await release.wait()

        monkeypatch.setattr(db, "commit", pause_after_commit)
        scope = build_entity_scope("user", "qq", "42")
        stats = ScopeUsageStats(sqlite.upsert_scope_usage)
        stats.record(scope, _usage())
        task = asyncio.create_task(stats.finish_turn(scope))
        try:
            await asyncio.wait_for(committed.wait(), 3)
            stats.record(scope, _usage())
            task.cancel()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        await stats.flush()
        row, = await sqlite.list_scope_usage()
        assert (row["turns"], row["llm_calls"], row["total_tokens"]) == (1, 2, 300)

    async def test_totals_include_every_scope_without_expanding_the_leaderboard(self, sqlite, monkeypatch):
        from services import usage

        mind = SimpleNamespace(conversation_data=SimpleNamespace(router=SimpleNamespace(sqlite=sqlite)))
        monkeypatch.setattr(usage, "get_runtime", lambda: SimpleNamespace(mind=mind))
        svc = usage.UsageService()
        assert not any((await svc.summary()).values())
        stats = ScopeUsageStats(sqlite.upsert_scope_usage)
        for uid in range(501):
            stats.record(build_entity_scope("user", "qq", str(uid + 1)), _usage())
        await stats.flush()
        assert len(await svc.list_usage(3)) == 3
        assert await svc.summary() == {
            "scopes": 501, "turns": 0, "llm_calls": 501, "prompt_tokens": 50100, "completion_tokens": 25050,
            "total_tokens": 75150, "cache_read_tokens": 40080, "prompt_miss_tokens": 10020,
        }
        assert stats.snapshot() == {}

    async def test_upsert_accumulates(self, tmp_path) -> None:
        sqlite = SqliteBackend(db_path=str(tmp_path / "u.sqlite3"))
        await sqlite._ensure_init()
        try:
            await sqlite.upsert_scope_usage({"user_qq:1": {
                "turns": 1, "llm_calls": 2, "prompt_tokens": 100,
                "completion_tokens": 40, "total_tokens": 140, "cache_read_tokens": 60,
            }})
            await sqlite.upsert_scope_usage({"user_qq:1": {
                "turns": 1, "llm_calls": 3, "prompt_tokens": 50,
                "completion_tokens": 10, "total_tokens": 60, "cache_read_tokens": 30,
            }})
            rows = await sqlite.list_scope_usage()
            assert len(rows) == 1
            row = rows[0]
            assert row["turns"] == 2
            assert row["llm_calls"] == 5
            assert row["prompt_tokens"] == 150
            assert row["total_tokens"] == 200
            assert row["cache_read_tokens"] == 90
        finally:
            await sqlite.close()

    async def test_list_orders_by_total_desc(self, tmp_path) -> None:
        sqlite = SqliteBackend(db_path=str(tmp_path / "u2.sqlite3"))
        await sqlite._ensure_init()
        try:
            await sqlite.upsert_scope_usage({"user_qq:small": {"total_tokens": 10}, "user_qq:big": {"total_tokens": 999}})
            rows = await sqlite.list_scope_usage()
            assert rows[0]["scope_key"] == "user_qq:big"
        finally:
            await sqlite.close()


class TestEphemeralScopeAndAttribution:
    def test_reflect_scope_not_recorded(self) -> None:
        """reflect:{uuid} 一次性 scope 不建独立统计行（防孤儿挤爆容量）。"""
        stats = ScopeUsageStats()
        stats.record("reflect:ab12cd34", _usage())
        assert stats.snapshot() == {}

    async def test_reflect_scope_turn_not_recorded(self) -> None:
        stats = ScopeUsageStats()
        await stats.finish_turn("reflect:ab12cd34")
        assert stats.snapshot() == {}

    def test_usage_scope_bind_roundtrip(self) -> None:
        """bind_usage_scope 绑定/复位往返（委托链归属父会话）。"""
        from agent.llm.scope_usage import (
            bind_usage_scope,
            current_usage_scope,
            reset_usage_scope,
        )
        assert current_usage_scope() == ""
        token = bind_usage_scope("user_qq:parent")
        try:
            assert current_usage_scope() == "user_qq:parent"
        finally:
            reset_usage_scope(token)
        assert current_usage_scope() == ""

    async def test_list_scope_usage_prompt_miss_column(self, tmp_path) -> None:
        """list_scope_usage 输出 prompt_miss_tokens 计算列（防重复计误读）。"""
        sqlite = SqliteBackend(db_path=str(tmp_path / "miss.sqlite3"))
        await sqlite._ensure_init()
        try:
            await sqlite.upsert_scope_usage({"user_qq:s": {
                "prompt_tokens": 1000, "cache_read_tokens": 700,
            }})
            rows = await sqlite.list_scope_usage()
            assert rows[0]["prompt_miss_tokens"] == 300
        finally:
            await sqlite.close()


class TestAccountingNormalization:
    async def test_anthropic_native_accounting_normalized(self) -> None:
        """Anthropic 原生口径（prompt 不含缓存）记录时归一补回——
        下游 prompt_miss = prompt - cache_read 计算列才成立。"""
        flushed: list = []

        async def cb(batch):
            flushed.extend(batch.values())

        s = ScopeUsageStats(flush_callback=cb)
        usage = UsageInfo(
            prompt_tokens=100, completion_tokens=50, total_tokens=150,
            cache_read_input_tokens=800, cache_creation_input_tokens=100,
            prompt_includes_cache=False,
        )
        s.record("user_qq:1", usage)
        await s.flush()
        delta = flushed[-1]
        # prompt 归一为含缓存的总输入：100 + 800 + 100
        assert delta["prompt_tokens"] == 1000
        assert delta["total_tokens"] == 1050
        # prompt_miss 计算列 = 1000 - 800 = 200（真实未命中输入）
