"""ContextProviderRegistry.get_status 的面板口径测试：跨 scope 最近一次收集聚合。"""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest

from core.context_provider import (
    ContextProviderRegistry,
    ProviderBatch,
    ProviderMeta,
    ProviderSnapshot,
)
from core.text_tokens import estimate_text_tokens


@pytest.fixture(autouse=True)
def clean_registry():
    providers = list(ContextProviderRegistry._providers.values())
    ContextProviderRegistry.reset()
    yield
    ContextProviderRegistry.reset()
    for provider in providers:
        ContextProviderRegistry.register(provider)


def _register(name: str = "demo") -> None:
    async def _provide(scope: str) -> ProviderSnapshot:
        return ProviderSnapshot(content="内容", tokens=120, bytes=60, ready=True)

    ContextProviderRegistry.register(ProviderMeta(name=name, provide_fn=_provide))


class TestGetStatusScopeAggregation:
    async def test_budget_fits_only_supported_text_and_reuses_original_snapshot(self) -> None:
        def broken(limit, measure):
            raise ValueError("bad fit")

        original = ProviderSnapshot(content="alpha beta", fit_text=lambda limit, measure: "alpha")
        for name, snap in (
            ("a", ProviderSnapshot(content="excessive", fit_text=broken)),
            ("b", ProviderSnapshot(content="excessive", fit_text=lambda *_: "still too long")),
            ("c", original), ("d", ProviderSnapshot(content="!")),
        ):
            ContextProviderRegistry.register(ProviderMeta(name=name, provide_fn=lambda scope, value=snap: value))
        batch = ProviderBatch("demo", measure=len)
        clips, _ = await ContextProviderRegistry.collect("demo", budget=6, batch=batch)
        assert [item.text for item in clips] == ["alpha", "!"]
        status = ContextProviderRegistry.get_status("demo")
        assert status["requested_tokens"] == 29 and status["current_used"] == 6
        assert [item["name"] for item in status["providers"] if item["omitted_by_budget"]] == ["a", "b"]
        clips, _ = await ContextProviderRegistry.collect("demo", budget=30, batch=batch)
        assert clips[2].text == original.content == "alpha beta"
        assert all(item["call_count"] == 1 for item in ContextProviderRegistry.get_status("demo")["providers"])

    async def test_fresh_collection_bypasses_cached_turn_and_inflight_context(self) -> None:
        from contextvars import ContextVar

        turn = ContextVar("provider_test_turn", default="old")
        entered, release = asyncio.Event(), asyncio.Event()

        async def provide(scope: str) -> str:
            if turn.get() == "old":
                entered.set()
                await release.wait()
            return turn.get()

        ContextProviderRegistry.register(ProviderMeta(name="turn", provide_fn=provide))
        old = asyncio.create_task(ContextProviderRegistry.collect("same-scope"))
        await entered.wait()
        token = turn.set("new")
        try:
            fresh, _ = await ContextProviderRegistry.collect("same-scope", fresh=True)
            assert [clip.text for clip in fresh] == ["new"]
            fresh.clear()
            cached, _ = await ContextProviderRegistry.collect("same-scope")
            assert [clip.text for clip in cached] == ["new"]
            release.set()
            await old
            fresh, _ = await ContextProviderRegistry.collect("same-scope", fresh=True)
            assert [clip.text for clip in fresh] == ["new"]
        finally:
            turn.reset(token)
            release.set()
            await old

    async def test_concurrent_budgets_do_not_share_filtered_results(self) -> None:
        async def provide(scope: str) -> ProviderSnapshot:
            await asyncio.sleep(0)
            return ProviderSnapshot(content="data", tokens=50)

        ContextProviderRegistry.register(ProviderMeta(name="data", provide_fn=provide))
        small, large = await asyncio.gather(
            ContextProviderRegistry.collect("scope", budget=10),
            ContextProviderRegistry.collect("scope", budget=100),
        )
        assert small == ([], [])
        assert [clip.text for clip in large[0]] == ["data"]
        large[0].clear()
        clips, _ = await ContextProviderRegistry.collect("scope", budget=100)
        assert [clip.text for clip in clips] == ["data"]

    async def test_cancelled_waiter_does_not_cancel_shared_collection(self) -> None:
        started, release = asyncio.Event(), asyncio.Event()
        calls = 0

        async def provide(scope: str) -> ProviderSnapshot:
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()
            return ProviderSnapshot(content="live status", tokens=3)

        ContextProviderRegistry.register(ProviderMeta(name="state", provide_fn=provide))
        first = asyncio.create_task(ContextProviderRegistry.collect("scope"))
        await started.wait()
        second = asyncio.create_task(ContextProviderRegistry.collect("scope"))
        await asyncio.sleep(0)
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        release.set()
        clips, _ = await second
        assert calls == 1
        assert [clip.text for clip in clips] == ["live status"]

    async def test_oversized_provider_does_not_hide_small_following_status(self) -> None:
        ContextProviderRegistry.register(ProviderMeta(
            name="large", priority=10, provide_fn=lambda scope: ProviderSnapshot(content="large", tokens=101)))
        ContextProviderRegistry.register(ProviderMeta(
            name="status", priority=40, provide_fn=lambda scope: ProviderSnapshot(content="status", tokens=3)))
        clips, _ = await ContextProviderRegistry.collect("scope", budget=100)
        assert [clip.source for clip in clips] == ["status"]

    async def test_retention_is_independent_of_prompt_position_and_cached_budget(self) -> None:
        for name, position, importance in [("static", 10, 50), ("operation", 40, 10)]:
            ContextProviderRegistry.register(ProviderMeta(
                name=name, priority=position, retention_priority=importance,
                provide_fn=lambda scope: ProviderSnapshot(content="snapshot", tokens=60)))
        full, _ = await ContextProviderRegistry.collect("scope", budget=120)
        bounded, _ = await ContextProviderRegistry.collect("scope", budget=60)
        assert [clip.source for clip in full] == ["static", "operation"]
        assert [clip.source for clip in bounded] == ["operation"]

    async def test_not_ready_placeholder_counts_towards_budget(self) -> None:
        ContextProviderRegistry.register(ProviderMeta(
            name="loading", provide_fn=lambda scope: ProviderSnapshot(
                ready=False, default_when_not_ready="x" * 400)))
        clips, _ = await ContextProviderRegistry.collect("scope", budget=10)
        assert clips == []

    async def test_panel_reads_latest_collect_across_scopes(self) -> None:
        """收集按真实 scope 分桶时，无 scope 的面板口径取最近一次收集（而非 "" 桶的零值）。"""
        _register()
        # 模拟真实会话 scope 的收集（Web 面板不带 scope）
        await ContextProviderRegistry._collect_background("user_qq:123", 4000)
        status = ContextProviderRegistry.get_status()
        assert status["current_used"] == 120
        assert status["scope"] == "user_qq:123"
        assert status["collected_at"] > 0
        assert status["peak_used"] == 120
        assert status["providers"][0]["tokens"] == 120

    async def test_panel_picks_most_recent_scope(self) -> None:
        """多个 scope 有收集记录时取最新；峰值取全 scope 历史最大。"""
        _register()
        await ContextProviderRegistry._collect_background("user_qq:111", 4000)
        await ContextProviderRegistry._collect_background("user_webui:web#c1", 4000)
        status = ContextProviderRegistry.get_status()
        assert status["scope"] == "user_webui:web#c1"
        assert status["current_used"] == 120
        assert status["peak_used"] == 120

    async def test_explicit_scope_unaffected(self) -> None:
        """指定 scope 的查询保持按 scope 取值（原有行为）。"""
        _register()
        await ContextProviderRegistry._collect_background("user_qq:123", 4000)
        scoped = ContextProviderRegistry.get_status("user_qq:123")
        assert scoped["current_used"] == 120
        empty = ContextProviderRegistry.get_status("user_qq:nobody")
        assert empty["current_used"] == 0

    def test_no_collects_returns_zero(self) -> None:
        """尚无收集记录：零值且不携带归属。"""
        _register()
        status = ContextProviderRegistry.get_status()
        assert status["current_used"] == 0
        assert status["collected_at"] == 0
        assert status["peak_used"] == 0

    async def test_snapshot_without_tokens_estimated_from_content(self) -> None:
        """快照模式未自报 tokens 时按内容粗估：占用/峰值不再恒 0（ssh/voiceprint 即此形态）。"""
        async def _provide(scope: str) -> ProviderSnapshot:
            return ProviderSnapshot(content="x" * 400, ready=True)

        ContextProviderRegistry.register(ProviderMeta(name="bare", provide_fn=_provide))
        await ContextProviderRegistry._collect_background("user_qq:123", 4000)
        status = ContextProviderRegistry.get_status()
        expected = estimate_text_tokens("x" * 400)
        assert status["current_used"] == expected
        assert status["peak_used"] == expected
        assert status["providers"][0]["tokens"] == expected

    async def test_meter_applies_to_raw_snapshot_and_placeholder_without_mutating_source(self):
        text = "本轮核对文档与行动确认" * 100
        source = ProviderSnapshot(content=text)
        for key, value in [("raw", text), ("snap", source),
                           ("pending", ProviderSnapshot(ready=False, default_when_not_ready=text))]:
            ContextProviderRegistry.register(ProviderMeta(name=key, provide_fn=lambda scope, data=value: data))
        unit = estimate_text_tokens(text)
        assert unit > len(text) // 4
        clips, metrics = await ContextProviderRegistry.collect("scope", 2 * unit)
        assert len(clips) == 2 and [m.tokens for m in metrics] == [unit, unit]
        assert not source.tokens and not source.fetched_at
        batch = ProviderBatch("scope", measure=lambda value: len(value))
        clips, metrics = await ContextProviderRegistry.collect("scope", 3 * len(text), batch=batch)
        assert len(clips) == 3 and [m.tokens for m in metrics] == [len(text)] * 3

    async def test_snapshot_self_reported_tokens_respected(self) -> None:
        """自报 tokens 时不覆盖（精确值优先于粗估）。"""
        _register()  # tokens=120
        await ContextProviderRegistry._collect_background("user_qq:123", 4000)
        status = ContextProviderRegistry.get_status()
        assert status["current_used"] == 120


class TestGroupGating:
    """声明 group 的 provider 随实体启停联动：分组工具全禁用即停止采集与注入。"""

    @pytest.fixture(autouse=True)
    def _tools(self):
        from core.entity import EntityRegistry

        for name in ("cp_g1", "cp_g2"):
            EntityRegistry.register_tool(name=name, func=lambda: "ok", group="cp_group")
        yield
        for name in ("cp_g1", "cp_g2"):
            EntityRegistry.unregister(name)

    def _register_grouped(self, group: str | None = "cp_group", name: str = "grouped") -> None:
        async def _provide(scope: str) -> ProviderSnapshot:
            return ProviderSnapshot(content=f"[{name}] 状态", tokens=10, bytes=20, ready=True)

        ContextProviderRegistry.register(
            ProviderMeta(name=name, provide_fn=_provide, group=group),
        )

    async def test_disabled_group_stops_injection(self) -> None:
        """分组全部工具禁用 → 快照不采集不注入；重新启用自动恢复。"""
        from core.entity import EntityRegistry

        self._register_grouped()
        await ContextProviderRegistry._collect_background("s1", 4000)
        assert [c.text for c in ContextProviderRegistry._last_clips["s1"]] == ["[grouped] 状态"]

        EntityRegistry.disable_group("cp_group")
        await ContextProviderRegistry._collect_background("s1", 4000)
        assert [c.text for c in ContextProviderRegistry._last_clips["s1"]] == []

        EntityRegistry.enable_group("cp_group")
        await ContextProviderRegistry._collect_background("s1", 4000)
        assert [c.text for c in ContextProviderRegistry._last_clips["s1"]] == ["[grouped] 状态"]

    async def test_partial_disable_keeps_provider_active(self) -> None:
        """分组内仍有启用工具时（目录中分组仍可见）provider 继续注入。"""
        from core.entity import EntityRegistry

        self._register_grouped()
        EntityRegistry.disable("cp_g1")
        await ContextProviderRegistry._collect_background("s1", 4000)
        assert [c.text for c in ContextProviderRegistry._last_clips["s1"]] == ["[grouped] 状态"]

    async def test_ungrouped_provider_always_active(self) -> None:
        """未声明 group 的 provider 视为全局常驻，不随实体启停。"""
        from core.entity import EntityRegistry

        self._register_grouped(group=None, name="global")
        EntityRegistry.disable_group("cp_group")
        await ContextProviderRegistry._collect_background("s1", 4000)
        assert [c.text for c in ContextProviderRegistry._last_clips["s1"]] == ["[global] 状态"]

    def test_status_exposes_group_and_active(self) -> None:
        """Web 面板可观测 provider 的归属分组与活动状态。"""
        from core.entity import EntityRegistry

        self._register_grouped()
        status = ContextProviderRegistry.get_status()
        assert status["providers"][0]["group"] == "cp_group"
        assert status["providers"][0]["active"] is True

        EntityRegistry.disable_group("cp_group")
        status = ContextProviderRegistry.get_status()
        assert status["providers"][0]["active"] is False


class TestInjectKeyGating:
    """声明 inject_key 的 provider 受配置开关门控：False 即停止采集与注入。"""

    def _register(self) -> None:
        async def _provide(scope: str) -> ProviderSnapshot:
            return ProviderSnapshot(content="[gated] 状态", tokens=10, bytes=20, ready=True)

        ContextProviderRegistry.register(
            ProviderMeta(
                name="gated", provide_fn=_provide,
                inject_key="gated_context_inject",
            ),
        )

    async def test_switch_off_stops_injection(self) -> None:
        """开关关闭 → 快照不采集不注入；重新打开自动恢复。"""
        from core.config import ConfigManager

        self._register()
        ConfigManager.set("gated_context_inject", True)
        await ContextProviderRegistry._collect_background("s1", 4000)
        assert [c.text for c in ContextProviderRegistry._last_clips["s1"]] == ["[gated] 状态"]

        ConfigManager.set("gated_context_inject", False)
        await ContextProviderRegistry._collect_background("s1", 4000)
        assert [c.text for c in ContextProviderRegistry._last_clips["s1"]] == []

        ConfigManager.set("gated_context_inject", True)
        await ContextProviderRegistry._collect_background("s1", 4000)
        assert [c.text for c in ContextProviderRegistry._last_clips["s1"]] == ["[gated] 状态"]

    def test_switch_defaults_true_when_unset(self) -> None:
        """配置项未设置时默认放行（开关是退出机制而非准入门槛）。"""
        self._register()
        meta = ContextProviderRegistry.get_all()[0]
        assert ContextProviderRegistry.is_active(meta) is True

    def test_status_exposes_inject_key_and_active(self) -> None:
        """Web 面板可观测 provider 的注入开关键与活动状态。"""
        from core.config import ConfigManager

        self._register()
        ConfigManager.set("gated_context_inject", False)
        provider = ContextProviderRegistry.get_status()["providers"][0]
        assert provider["inject_key"] == "gated_context_inject"
        assert provider["active"] is False


class TestLastContentExposure:
    """每个 provider 最近一次注入的正文被记录并暴露给 Web 面板（跨 scope 取最新）。"""

    async def test_last_content_recorded_and_updated(self) -> None:
        contents = iter(["[demo] 第一次", "[demo] 第二次"])

        async def _provide(scope: str) -> ProviderSnapshot:
            return ProviderSnapshot(content=next(contents), tokens=10, bytes=20)

        ContextProviderRegistry.register(
            ProviderMeta(name="content_demo", provide_fn=_provide),
        )
        await ContextProviderRegistry._collect_background("s1", 4000)
        provider = ContextProviderRegistry.get_status()["providers"][0]
        assert provider["last_content"] == "[demo] 第一次"
        assert provider["last_content_scope"] == "s1"
        assert provider["last_content_at"] > 0

        await ContextProviderRegistry._collect_background("s2", 4000)
        provider = ContextProviderRegistry.get_status()["providers"][0]
        assert provider["last_content"] == "[demo] 第二次"
        assert provider["last_content_scope"] == "s2"

    async def test_no_injection_no_content(self) -> None:
        async def _provide(scope: str) -> None:
            return None

        ContextProviderRegistry.register(
            ProviderMeta(name="empty_demo", provide_fn=_provide),
        )
        await ContextProviderRegistry._collect_background("s1", 4000)
        provider = ContextProviderRegistry.get_status()["providers"][0]
        assert provider["last_content"] is None
        assert provider["last_content_at"] == 0.0


class TestFreshCollect:
    """collect 的实时语义：首次/过期即内联重收，新鲜窗口内复用缓存。"""

    @pytest.mark.parametrize("threaded", [False, True])
    async def test_late_provider_isolated_until_its_real_work_exits(self, monkeypatch, threaded):
        monkeypatch.setattr("core.context_provider._PROVIDE_TIMEOUT_SECONDS", 0.05)
        release, thread_release = asyncio.Event(), threading.Event()
        calls: list[str] = []

        def sync(scope: str) -> str:
            calls.append(scope)
            if scope == "slow":
                thread_release.wait(3)
            return scope

        async def asynchronous(scope: str) -> str:
            calls.append(scope)
            if scope == "slow":
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    await release.wait()
            return scope

        source = ProviderMeta(name="isolated", provide_fn=sync if threaded else asynchronous)
        ContextProviderRegistry.register(source)
        _register("healthy")
        try:
            for _ in range(2):
                clips, _ = await asyncio.wait_for(ContextProviderRegistry.collect("slow", fresh=True), 2)
                assert [clip.source for clip in clips] == ["healthy"]
            assert calls == ["slow"]
            clips, _ = await ContextProviderRegistry.collect("other", fresh=True)
            assert [clip.text for clip in clips if clip.source == "isolated"] == ["other"]
        finally:
            thread_release.set()
            release.set()
        async with asyncio.timeout(2):
            while not source.execution.available("slow"):
                await asyncio.sleep(0.001)
        clips, _ = await ContextProviderRegistry.collect("slow", fresh=True)
        assert [clip.text for clip in clips if clip.source == "isolated"] == ["slow"]

    async def test_first_collect_returns_content_immediately(self) -> None:
        """首次调用即返回内容（不再滞后一轮返回空）。"""
        self._register_counter()
        clips, _ = await ContextProviderRegistry.collect("s1")
        assert [c.text for c in clips] == ["[fresh] 第1次"]

    async def test_within_ttl_reuses_cache(self) -> None:
        """新鲜度窗口内复用缓存，不重复调用 provider。"""
        counter = self._register_counter()
        await ContextProviderRegistry.collect("s1")
        clips, _ = await ContextProviderRegistry.collect("s1")
        assert [c.text for c in clips] == ["[fresh] 第1次"]
        assert counter[0] == 1

    async def test_refocus_has_time_left_after_optional_timeout(self, monkeypatch):
        monkeypatch.setattr("core.context_provider._PROVIDE_TIMEOUT_SECONDS", 0.3)
        starts: list[str] = []

        async def optional(scope: str):
            starts.append(scope)
            await asyncio.Event().wait()

        async def current(scope: str, focus: str):
            return ProviderSnapshot(content=focus, tokens=1)

        ContextProviderRegistry.register(ProviderMeta(name="optional", provide_fn=optional))
        ContextProviderRegistry.register(ProviderMeta(name="plan", provide_fn=current, accepts_focus=True))
        batch = ProviderBatch("scope")
        for question in ("原问题", "新问题"):
            clips, _ = await ContextProviderRegistry.collect("scope", focus=question, batch=batch)
            assert [c.text for c in clips] == [question]
        assert starts == ["scope"]

    async def test_repeated_timeouts_defer_only_same_registration_and_scope_until_success(self, monkeypatch):
        now = 60.0
        monkeypatch.setattr("core.provider_deadline.time", SimpleNamespace(monotonic=lambda: now))
        calls: list[str] = []
        fail = True

        async def source(scope: str):
            calls.append(scope)
            if fail:
                raise TimeoutError
            return "最新"

        ContextProviderRegistry.register(ProviderMeta(name="source", provide_fn=source))
        for _ in range(4):
            clips, _ = await ContextProviderRegistry.collect("s", fresh=True)
            assert clips == []
        assert calls == ["s", "s"]
        fail = False
        other, _ = await ContextProviderRegistry.collect("other", fresh=True)
        assert [c.text for c in other] == ["最新"]
        now += 6
        recovered, _ = await ContextProviderRegistry.collect("s", fresh=True)
        assert [c.text for c in recovered] == ["最新"]
        fail = True
        for _ in range(2):
            await ContextProviderRegistry.collect("s", fresh=True)
        assert calls == ["s", "s", "other", "s", "s", "s"]
        fail = False
        ContextProviderRegistry.register(ProviderMeta(name="source", provide_fn=source))
        replaced, _ = await ContextProviderRegistry.collect("s", fresh=True)
        assert [c.text for c in replaced] == ["最新"]

    async def test_refocus_reuses_only_same_batch_environment_and_rechecks_budget(self) -> None:
        calls = []

        async def environment(scope: str) -> ProviderSnapshot:
            calls.append(scope)
            return ProviderSnapshot(content="环境", tokens=4)

        async def plan(scope: str, focus: str) -> ProviderSnapshot:
            return ProviderSnapshot(content=focus, tokens=len(focus))

        ContextProviderRegistry.register(ProviderMeta(name="env", provide_fn=environment))
        ContextProviderRegistry.register(ProviderMeta(name="plan", accepts_focus=True, provide_fn=plan, retention_priority=1))
        batch = ProviderBatch("scope")
        initial, _ = await ContextProviderRegistry.collect("scope", 6, focus="原文", batch=batch)
        assert {clip.text for clip in initial} == {"原文", "环境"}
        deadline = batch.deadline
        updated, _ = await ContextProviderRegistry.collect("scope", 6, focus="改做新计划", batch=batch)
        assert [clip.text for clip in updated] == ["改做新计划"]
        assert batch.deadline == deadline and calls == ["scope"]
        with pytest.raises(ValueError):
            await ContextProviderRegistry.collect("elsewhere", batch=batch)
        await ContextProviderRegistry.collect("scope", 6, focus="新轮次", batch=ProviderBatch("scope"))
        assert calls == ["scope", "scope"]

    async def test_same_scope_keeps_concurrent_questions_and_neutral_reads_separate(self) -> None:
        import asyncio

        async def provide(scope: str, focus: str) -> ProviderSnapshot:
            return ProviderSnapshot(content=focus or "概览")

        ContextProviderRegistry.register(ProviderMeta(name="plan", provide_fn=provide, accepts_focus=True))
        self._register_counter()
        first, second = await asyncio.gather(
            ContextProviderRegistry.collect("s1", focus="甲"),
            ContextProviderRegistry.collect("s1", focus="乙"),
        )
        neutral = await ContextProviderRegistry.collect("s1")
        for (clips, _), expected in zip((first, second, neutral), ("甲", "乙", "概览"), strict=True):
            by_source = {clip.source: clip.text for clip in clips}
            assert by_source["plan"] == expected and "fresh" in by_source

    async def test_stale_cache_refreshes_inline(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """缓存超过新鲜度阈值即内联重收，返回最新内容。"""
        monkeypatch.setattr(
            "core.context_provider._COLLECT_FRESH_SECONDS", 0.0,
        )
        counter = self._register_counter()
        await ContextProviderRegistry.collect("s1")
        clips, _ = await ContextProviderRegistry.collect("s1")
        assert [c.text for c in clips] == ["[fresh] 第2次"]
        assert counter[0] == 2

    async def test_providers_collected_concurrently(self) -> None:
        """多 provider 并发采集：两个各 0.4s 的 provider 总耗时应 < 0.8s。"""
        import asyncio
        import time

        async def _slow(scope: str) -> ProviderSnapshot:
            await asyncio.sleep(0.4)
            return ProviderSnapshot(content="慢速内容")

        ContextProviderRegistry.register(
            ProviderMeta(name="slow_a", provide_fn=_slow),
        )
        ContextProviderRegistry.register(
            ProviderMeta(name="slow_b", provide_fn=_slow),
        )
        start = time.perf_counter()
        clips, _ = await ContextProviderRegistry.collect("s1")
        elapsed = time.perf_counter() - start
        assert [c.text for c in clips] == ["慢速内容", "慢速内容"]
        assert elapsed < 0.8

    def _register_counter(self) -> list:
        counter = [0]

        async def _provide(scope: str) -> ProviderSnapshot:
            counter[0] += 1
            return ProviderSnapshot(content=f"[fresh] 第{counter[0]}次")

        ContextProviderRegistry.register(
            ProviderMeta(name="fresh", provide_fn=_provide),
        )
        return counter


class TestMediaClips:
    """快照携带媒体附件：collect 产出 VolatileClip.media（按 kind 保序）。"""

    async def test_media_survives_collect(self) -> None:
        from core.context_provider import ContextMedia

        async def _provide(scope: str) -> ProviderSnapshot:
            return ProviderSnapshot(
                content="[环境] 状态",
                media=[ContextMedia.image("/tmp/a.png"), ContextMedia.audio("/tmp/b.wav")],
                tokens=10,
            )

        ContextProviderRegistry.register(ProviderMeta(name="media", provide_fn=_provide))
        clips, _ = await ContextProviderRegistry.collect("s1")
        assert len(clips) == 1
        assert clips[0].text == "[环境] 状态"
        assert [m.kind for m in clips[0].media] == ["image", "audio"]
        assert clips[0].media[0].data == "/tmp/a.png"

    async def test_media_only_snapshot_injected(self) -> None:
        """无文本但有媒体的快照不被跳过（媒体即内容）。"""
        from core.context_provider import ContextMedia

        async def _provide(scope: str) -> ProviderSnapshot:
            return ProviderSnapshot(media=[ContextMedia.video("/tmp/c.mp4")])

        ContextProviderRegistry.register(ProviderMeta(name="media_only", provide_fn=_provide))
        clips, _ = await ContextProviderRegistry.collect("s1")
        assert len(clips) == 1
        assert clips[0].text == ""
        assert clips[0].media[0].kind == "video"
