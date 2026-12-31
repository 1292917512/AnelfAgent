"""Embedding 引擎（Embedder）行为测试：超时/降级/限速/重试/恢复探测。"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import httpx
import pytest

from agent.llm import admission
from agent.llm.config import LLMClientConfig
from agent.llm.llm_client import LLMClient
from agent.memory.embedding import Embedder
from agent.memory.embedding import engine as engine_module


class FakeClient(LLMClient):
    """可控 embedding 客户端 stub。"""

    def __init__(self, dims: int = 4, delay: float = 0.0) -> None:
        super().__init__(LLMClientConfig(name="fake", model="unit", api_key="local", base_url="https://unit.invalid/v1"))
        self.config_revision = "old"
        self.dims = dims
        self.delay = delay
        self.calls: list[list[str]] = []

    async def _embed_sdk(self, texts: list[str]) -> object:
        return [{"embedding": vector} for vector in await self._encode(texts)]

    async def _encode(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        if self.delay:
            await asyncio.sleep(self.delay)
        return [[1.0] + [0.0] * (self.dims - 1) for _ in texts]


class FlakyClient(FakeClient):
    """前 fail_times 次调用抛异常，之后恢复正常。"""

    def __init__(self, fail_times: int, **kwargs) -> None:
        super().__init__(**kwargs)
        self.fail_times = fail_times

    async def _encode(self, texts: list[str]) -> list[list[float]]:
        if self.fail_times > 0:
            self.fail_times -= 1
            raise RuntimeError("transient")
        return await super()._encode(texts)


def _make_embedder(client: FakeClient) -> Embedder:
    e = Embedder()
    e._get_client = lambda: client  # type: ignore[method-assign]
    return e


class TestEmbedQuery:
    async def test_returns_vector(self) -> None:
        e = _make_embedder(FakeClient())
        vec = await e.embed_query("查询文本")
        assert vec is not None
        assert len(vec) == 4
        assert e.available is True

    async def test_timeout_degrades_without_killing_state(self, monkeypatch) -> None:
        """慢端点：embed_query 超时返回 None，但不改变可用性状态。

        超时多为与后台回填的瞬时争抢（端点其实存活），可用性状态机由
        后台路径掌管，避免单次超时误杀后续所有轮次的向量召回。
        """
        monkeypatch.setattr(
            engine_module, "get_config_float", lambda key, default=0.0: 0.05
        )
        e = _make_embedder(FakeClient(delay=60.0))
        start = time.monotonic()
        vec = await e.embed_query("查询文本")
        assert vec is None
        assert time.monotonic() - start < 5.0
        assert e.available is True

    async def test_empty_text_short_circuits(self) -> None:
        client = FakeClient()
        e = _make_embedder(client)
        assert await e.embed_query("   ") is None
        assert client.calls == []

    async def test_unavailable_short_circuits(self) -> None:
        """故障状态下不再冲击端点（恢复由 probe 负责）。"""
        client = FakeClient()
        e = _make_embedder(client)
        assert e.available
        e._available = False
        assert await e.embed_query("查询文本") is None
        assert client.calls == []

    async def test_exception_keeps_state(self) -> None:
        """查询失败仅本次降级，可用性状态由后台路径（embed_text/probe）掌管。"""
        e = _make_embedder(FlakyClient(fail_times=99))
        assert await e.embed_query("x") is None
        assert e.available is True


class TestEmbedText:
    async def test_batch_success(self) -> None:
        e = _make_embedder(FakeClient(delay=0.05))
        result = await e.embed_text(["a", "b", "c"])
        assert len(result) == 3
        assert e.available is True

    async def test_empty_text_sanitized(self) -> None:
        """空白文本以占位符兜底，避免部分 API 整批 400。"""
        client = FakeClient()
        e = _make_embedder(client)
        result = await e.embed_text(["正常", "  "])
        assert len(result) == 2
        assert client.calls[0][1] == " "

    async def test_retry_then_success(self, monkeypatch) -> None:
        """瞬时失败按抖动退避重试，后续尝试成功则整体成功。"""
        monkeypatch.setattr("agent.llm.retry.jittered_backoff", lambda *a, **k: 0.01)
        e = _make_embedder(FlakyClient(fail_times=1))
        result = await e.embed_text(["a"])
        assert len(result) == 1
        assert e.available is True

    async def test_retries_exhausted_degrades(self, monkeypatch) -> None:
        monkeypatch.setattr("agent.llm.retry.jittered_backoff", lambda *a, **k: 0.01)
        e = _make_embedder(FlakyClient(fail_times=99))
        assert await e.embed_text(["a"]) == []
        assert e.available is False

    async def test_spacing_counts_physical_batches_and_keeps_queries_interactive(self, monkeypatch) -> None:
        monkeypatch.setattr(admission, "get_config_float", lambda *_: 1.0)
        monkeypatch.setattr(admission, "get_config_int", lambda key, default: 4 if key == "embed_rate_limit_requests" else default)
        client = FakeClient()
        client.config.embedding_max_batch = 1
        e = _make_embedder(client)
        started = time.monotonic()
        batch = asyncio.create_task(e.embed_text(["a", "b"]))
        await asyncio.sleep(0)
        assert await e.embed_query("查询文本")
        assert len(await batch) == 2
        assert client.calls == [["a"], ["查询文本"], ["b"]]
        assert time.monotonic() - started >= 0.24


class TestQueryCache:
    async def test_concurrent_queries_reuse_result_after_waiting_for_gate(self) -> None:
        client = FakeClient(delay=0.02)
        e = _make_embedder(client)
        values = await asyncio.gather(*(e.embed_query("共享查询") for _ in range(4)))
        assert all(value == [1.0, 0.0, 0.0, 0.0] for value in values)
        assert client.calls == [["共享查询"]]

    @pytest.mark.parametrize("failed", [False, True])
    async def test_readers_share_one_attempt_without_persistent_cache(self, monkeypatch, failed: bool) -> None:
        original = engine_module.get_config_int
        monkeypatch.setattr(engine_module, "get_config_int", lambda key, default=0:
                            0 if key == "embed_query_cache_size" else original(key, default))
        client = FlakyClient(1 if failed else 0)
        embedder = _make_embedder(client)
        results = await asyncio.gather(*(embedder.embed_query("一批") for _ in range(8)))
        if failed:
            assert results == [None] * 8 and client.calls == []
        else:
            assert client.calls == [["一批"]]
            assert len({id(result) for result in results}) == len(results)
        assert not embedder._space.pending
        assert await embedder.embed_query("一批") is not None
        assert len(client.calls) == (1 if failed else 2)

    @pytest.mark.parametrize("cancel_all", [False, True])
    async def test_shared_request_lifetime_follows_readers(self, cancel_all: bool) -> None:
        entered, release, stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()

        class WaitingClient(FakeClient):
            async def _encode(self, texts: list[str]) -> list[list[float]]:
                self.calls.append(texts)
                entered.set()
                try:
                    await release.wait()
                    return [[1.0]]
                finally:
                    stopped.set()

        client = WaitingClient()
        embedder = _make_embedder(client)
        first, second = [asyncio.create_task(embedder.embed_query("同一句")) for _ in range(2)]
        try:
            await asyncio.wait_for(entered.wait(), 2)
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
            assert not stopped.is_set()
            if cancel_all:
                second.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await second
            else:
                release.set()
                assert await second == [1.0]
            assert stopped.is_set() and not embedder._space.pending and client.calls == [["同一句"]]
            assert client.requests.for_config(client.config, "embedding").idle
        finally:
            release.set()
            await asyncio.gather(first, second, return_exceptions=True)

    async def test_new_revision_can_request_same_key_before_previous_revision_finishes(self, monkeypatch) -> None:
        original = admission.get_config_int
        monkeypatch.setattr(admission, "get_config_int", lambda key, default=0:
                            2 if key == "embed_request_concurrency" else original(key, default))
        entered, release = asyncio.Event(), asyncio.Event()

        class Client(FakeClient):
            async def _encode(self, texts: list[str]) -> list[list[float]]:
                self.calls.append(texts)
                if self.config_revision == "old":
                    entered.set()
                    await release.wait()
                    return [[1.0]]
                return [[0.0, 1.0]]

        client = Client()
        embedder = _make_embedder(client)
        old = asyncio.create_task(embedder.embed_query("相同"))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            client.config_revision = "new"
            assert await asyncio.wait_for(embedder.embed_query("相同"), 2) == [0.0, 1.0]
        finally:
            release.set()
            await old
        assert old.result() is None
        assert await embedder.embed_query("相同") == [0.0, 1.0]
        assert embedder.dimensions == 2 and len(client.calls) == 2

    async def test_invalidation_during_request_does_not_cache_old_vector(self) -> None:
        started, release = asyncio.Event(), asyncio.Event()

        class WaitingClient(FakeClient):
            async def _encode(self, texts):
                started.set()
                await release.wait()
                return await super()._encode(texts)

        client = WaitingClient()
        e = _make_embedder(client)
        task = asyncio.create_task(e.embed_query("切换中的查询"))
        try:
            await asyncio.wait_for(started.wait(), 2)
            e.invalidate()
            release.set()
            assert await asyncio.wait_for(task, 2) is not None
            await e.embed_query("切换中的查询")
            assert len(client.calls) == 2
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_fused_query_is_shared_and_returns_independent_vectors(self) -> None:
        class VisionClient(FakeClient):
            supports_multimodal_embedding = True

            async def embed_multimodal(self, contents: list[dict[str, str]]) -> list[list[float]]:
                self.calls.append([next(iter(item.values())) for item in contents])
                await asyncio.sleep(0)
                return [[1., 0.], [3., 2.]]

        client = VisionClient()
        e = _make_embedder(client)
        vectors = await asyncio.gather(*(e.embed_image("b|c", text="a") for _ in range(8)))
        assert vectors == [[2., 1.]] * 8
        assert client.calls == [["a", "b|c"]]
        for vec in vectors:
            assert vec is not None and vec[0] == 2.
            vec[0] = 99.
        assert await e.embed_image("b|c", text="a") == [2., 1.]
        await e.embed_image("c", text="a|b")
        client.config_revision = "b"
        assert e.dimensions is None
        await e.embed_image("b|c", text="a")
        assert client.calls == [["a", "b|c"], ["a|b", "c"], ["a", "b|c"]]

    async def test_disabled_cache_and_small_capacity(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = FakeClient()
        e = _make_embedder(client)
        ttl, size = 0., 1
        monkeypatch.setattr(engine_module, "get_config_float",
                            lambda key, default: ttl if key == "embed_query_cache_ttl_seconds" else default)
        monkeypatch.setattr(engine_module, "get_config_int",
                            lambda key, default: size if key == "embed_query_cache_size" else default)
        await e.embed_query("a")
        ttl = 60.
        for key in ("a", "a", "b", "a"):
            await e.embed_query(key)
        size = 0
        await e.embed_query("a")
        size = 1
        await e.embed_query("a")
        assert client.calls == [["a"], ["a"], ["b"], ["a"], ["a"], ["a"]]

    async def test_cache_retains_frequently_read_values_without_renewing_ttl(self, monkeypatch: pytest.MonkeyPatch) -> None:
        now = 100.
        monkeypatch.setattr(engine_module, "get_config_int", lambda key, default: 2)
        monkeypatch.setattr(engine_module, "get_config_float", lambda key, default: 10.)
        monkeypatch.setattr(engine_module, "time", SimpleNamespace(monotonic=lambda: now))
        space = engine_module._EmbeddingSpace("test")
        original = [1 / 3, 1e-100]
        space.put("a", original)
        space.put("b", [0.])
        now += 9
        hit = space.get("a")
        assert hit == original
        hit[0] = 0.
        space.put("c", [1.])
        assert space.get("a") == original
        assert space.get("b") is None
        now += 1
        assert space.get("a") is None and space.get("c") == [1.]

    async def test_retired_model_cannot_backfill_or_change_probe_state(self) -> None:
        started, release = asyncio.Event(), asyncio.Event()

        class Client(FakeClient):
            async def _encode(self, texts: list[str]) -> list[list[float]]:
                if self.config_revision == "old":
                    started.set()
                    await release.wait()
                    if texts == ["ping"]:
                        raise RuntimeError("offline")
                    return [[1.]]
                return await super()._encode(texts)

        client = Client()
        e = _make_embedder(client)
        task = asyncio.create_task(e.embed_text(["old"]))
        await asyncio.wait_for(started.wait(), 2)
        started.clear()
        probe = asyncio.create_task(e.probe())
        await asyncio.sleep(0)
        assert not started.is_set()  # 探测也必须走后台排队。
        client.config_revision = "new"
        release.set()
        assert await task == []
        assert not await probe
        assert e.available and e.dimensions is None
        assert await e.embed_query("new") == [1., 0., 0., 0.]

    async def test_repeated_query_hits_cache(self) -> None:
        """相同查询在 TTL 内命中缓存，不再调用端点。"""
        client = FakeClient()
        e = _make_embedder(client)
        v1 = await e.embed_query("相同查询")
        v2 = await e.embed_query("相同查询")
        assert v1 is not None and v1 == v2
        assert len(client.calls) == 1

    async def test_cache_not_shared_across_texts(self) -> None:
        client = FakeClient()
        e = _make_embedder(client)
        await e.embed_query("查询一")
        await e.embed_query("查询二")
        assert len(client.calls) == 2


class TestPriorityGate:
    async def test_waiters_respect_current_capacity(self, monkeypatch: pytest.MonkeyPatch) -> None:
        capacity = 2
        monkeypatch.setattr(admission, "get_config_int", lambda key, default: capacity)
        gate = admission.RequestLane("embedding", time.monotonic)
        await gate.acquire(background=False)
        await gate.acquire(background=False)
        waiter = asyncio.create_task(gate.acquire(background=False))
        try:
            await asyncio.sleep(0)
            capacity = 1
            gate.release(background=False, success=True)
            await asyncio.sleep(0)
            assert not waiter.done()
            gate.release(background=False, success=True)
            await asyncio.wait_for(waiter, timeout=1)
            gate.release(background=False, success=True)
        finally:
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)

    async def test_query_preempts_queued_batch(self) -> None:
        """批量占用端点时，交互式查询优先于排队中的批量获得调度。"""
        client = FakeClient(delay=0.1)
        e = _make_embedder(client)

        batch1 = asyncio.create_task(e.embed_text(["batch1"]))
        await asyncio.sleep(0.03)  # 确保 batch1 已占用端点
        batch2 = asyncio.create_task(e.embed_text(["batch2"]))
        await asyncio.sleep(0.01)  # batch2 先于查询排队
        query = asyncio.create_task(e.embed_query("q"))

        await asyncio.gather(batch1, batch2, query)
        order = [c[0] for c in client.calls]
        assert order == ["batch1", "q", "batch2"]

    async def test_gate_released_after_query_timeout(self, monkeypatch) -> None:
        """查询超时后门正确释放，后续批量调用不受影响。"""
        monkeypatch.setattr(
            engine_module, "get_config_float", lambda key, default=0.0: 0.05
        )
        e = _make_embedder(FakeClient(delay=60.0))
        assert await e.embed_query("查询文本") is None
        # 门未泄漏：批量调用可正常获得调度
        e._get_client = lambda: FakeClient()  # type: ignore[method-assign]
        result = await e.embed_text(["a"])
        assert len(result) == 1


class TestProbe:
    async def test_rate_limit_keeps_cached_queries_and_suppresses_probe_until_retry(self, monkeypatch):
        now = 20.0
        called = []
        client = FakeClient()
        client.requests = admission.RequestScheduler(lambda: now)

        async def send(texts):
            called.append(texts)
            if len(called) == 2:
                response = httpx.Response(429, request=httpx.Request("POST", "https://endpoint.invalid"),
                                          headers={"Retry-After-Ms": "41000"}, json={"code": "limited"})
                response.raise_for_status()
            return [[1.0] for _ in texts]

        monkeypatch.setattr(client, "_encode", send)
        e = _make_embedder(client)
        assert await e.embed_query("known") == [1.]
        assert await e.embed_text(["file"]) == []
        assert e.available and e.cooldown == 41
        assert await e.embed_query("known") == [1.]
        assert not await e.embed_query("new")
        assert not await e.probe()
        assert not any(await asyncio.gather(*(e.embed_text(["file"]) for _ in range(30))))
        assert called == [["known"], ["file"]]
        now += 41
        assert await e.embed_text(["file"]) == [[1.]]
        assert len(called) == 3 and e.cooldown == 0 and e.available

    async def test_probe_recovers(self) -> None:
        e = _make_embedder(FakeClient())
        e._available = False
        assert await e.probe() is True
        assert e.available is True
        assert e.dimensions == 4

    async def test_probe_failure_stays_unavailable(self) -> None:
        e = _make_embedder(FlakyClient(fail_times=99))
        assert await e.probe() is False
        assert e.available is False

    async def test_invalidate_resets_state(self) -> None:
        e = _make_embedder(FakeClient())
        await e.embed_text(["a"])
        e.invalidate()
        assert e._available is None
        assert e.dimensions is None


class TestUsageLedger:
    async def test_calls_are_recorded_and_summarized(self, tmp_path, monkeypatch) -> None:
        """引擎成功调用写入日级账本（calls/texts/chars），落盘后可汇总。"""
        from agent.memory.embedding import usage as usage_module

        monkeypatch.setattr(usage_module, "_state", {})
        monkeypatch.setattr(usage_module, "_pending", 0)
        monkeypatch.setattr(usage_module, "_loaded", False)
        monkeypatch.setattr(usage_module, "_path", lambda: tmp_path / "usage.json")

        e = _make_embedder(FakeClient())
        await e.embed_text(["甲", "乙"])
        await e.embed_query("丙")
        usage_module.flush_embedding_usage()

        summary = usage_module.embedding_usage_summary()
        assert summary["totals"]["calls"] == 2
        assert summary["totals"]["texts"] == 3
        assert summary["totals"]["chars"] == 3
        assert (tmp_path / "usage.json").exists()


class TestDomainFactory:
    def test_get_embedder_per_purpose(self) -> None:
        from agent.memory.embedding import get_embedder
        text = get_embedder("text")
        vision = get_embedder("vision")
        assert text is get_embedder("text")
        assert vision is get_embedder("vision")
        assert text is not vision
        # 未知用途归一为 text 域
        assert get_embedder("unknown") is text


async def test_reserved_query_capacity_does_not_duplicate_same_query_or_parallelize_backfills(monkeypatch):
    original = admission.get_config_int
    monkeypatch.setattr(admission, "get_config_int", lambda key, default=0:
                        2 if key == "embed_request_concurrency" else original(key, default))
    entered, release = asyncio.Event(), asyncio.Event()
    query_entered, query_release = asyncio.Event(), asyncio.Event()

    class Client(FakeClient):
        async def _encode(self, texts):
            self.calls.append(texts)
            if texts[0] == "batch1":
                entered.set()
                await release.wait()
            elif texts[0] == "query":
                query_entered.set()
                await query_release.wait()
            return [[1., 0., 0., 0.] for _ in texts]

    client = Client()
    embedder = _make_embedder(client)
    background = asyncio.create_task(embedder.embed_text(["batch1"]))
    await asyncio.wait_for(entered.wait(), 2)
    background2 = asyncio.create_task(embedder.embed_text(["batch2"]))
    queries = [asyncio.create_task(embedder.embed_query("query")) for _ in range(4)]
    try:
        await asyncio.wait_for(query_entered.wait(), 2)
        assert not background.done() and ["batch2"] not in client.calls
        query_release.set()
        assert all(v == [1., 0., 0., 0.] for v in await asyncio.wait_for(asyncio.gather(*queries), 2))
        assert client.calls.count(["query"]) == 1
    finally:
        query_release.set()
        release.set()
        await asyncio.gather(background, background2, *queries, return_exceptions=True)
