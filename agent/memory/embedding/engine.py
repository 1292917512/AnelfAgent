"""Embedding 引擎：embedding 调用的唯一入口（参考 cognee EmbeddingEngine）。

可用性状态机、端点限速、超时、重试与降级全部封装在引擎内部，
调用方只需面向两个方法，且引擎保证永不抛异常：

- embed_query: 交互式单条（召回查询/去重/技能匹配）。短超时、单次尝试、
  不占限速预算、优先于批量调用调度，结果按内容哈希短时缓存；失败返回
  None（降级 FTS-only），保证对话路径等待有上界。
- embed_text:  后台批量（回填/索引）。共享限速器保护端点，瞬时错误抖动
  重试，最终失败返回 []。

端点访问经优先级门限流。默认串行，支持并发的端点可为交互查询预留容量，
后台回填始终最多占用一个位置。

故障恢复由后台 EmbeddingWorker 的 probe 探测负责；引擎处于故障状态时
所有调用直接短路，避免各路径反复冲击不可用端点。

模型可见：查询结果和失败降级不变，同一模型版本的相同文本或图文共享在途查询。
Token 影响：减少重复 embedding 请求，不增加模型输入。
缓存影响：复用有界查询缓存，配置变更拒绝旧请求回填；不触碰 LLM 前缀。
"""

from __future__ import annotations

import asyncio
import time
from array import array
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Dict, Optional, Tuple

from aiolimiter import AsyncLimiter

from agent.vector_space import QueryVector, VectorSpace
from core.cancellation import bounded_deadline, current_tool_deadline
from core.config import get_config_float, get_config_int, register_configs_safe
from core.log import log

from ..memory_utils import hash_text
from .usage import record_embedding_call

if TYPE_CHECKING:
    from agent.llm import LLMClient

_ENGINE_CONFIGS = {
    "memory/embedding": {
        "embed_request_concurrency": {
            "description": "同域向量请求并发上限；1 适合串行端点，云端支持并发时可设 2，为交互查询预留容量；后台最多一个请求",
            "default": 1, "min": 1, "max": 8, "advanced": True,
        },
        "embed_query_timeout_seconds": {
            "description": "交互式 embedding（召回查询等单条调用）超时，超时降级为 FTS-only",
            "default": 15.0,
            "advanced": True,
            "unit": "秒",
        },
        "embed_query_cache_ttl_seconds": {
            "description": "交互式查询向量的缓存时长（相同查询命中缓存不再调用端点）",
            "default": 300.0,
            "advanced": True,
            "unit": "秒",
        },
        "embed_query_cache_size": {
            "description": "交互式查询向量缓存容量（淘汰最久未使用的条目，命中不延长有效期）",
            "default": 256,
            "advanced": True,
            "unit": "条",
        },
        "embed_rate_limit_requests": {
            "description": "批量限速：每个时间窗内允许的 API 请求数",
            "default": 60,
            "advanced": True,
            "unit": "次",
        },
        "embed_rate_limit_interval_seconds": {
            "description": "批量限速时间窗",
            "default": 60.0,
            "advanced": True,
            "unit": "秒",
        },
        "embed_max_retries": {
            "description": "批量失败重试次数（指数退避 + 抖动）",
            "default": 2,
            "advanced": True,
            "unit": "次",
        },
        "embedding_text_model": {
            "description": "文本域（记忆/对话/技能）使用的 embedding 模型 ID，空 = embedding 优先级首位",
            "default": "",
        },
        "embedding_vision_model": {
            "description": "视觉域（贴纸/图片索引与检索）使用的 embedding 模型 ID，空 = 跟随文本域",
            "default": "",
        },
    },
}

register_configs_safe(_ENGINE_CONFIGS)


async def read_shared_vector(shared: asyncio.Future[list[float] | None]) -> list[float] | None:
    """预取失败或被取消时返回 None，等待者取消时保留共享请求并向上传播取消。"""
    try:
        return await asyncio.shield(shared)
    except asyncio.CancelledError:
        owner = asyncio.current_task()
        if owner is not None and owner.cancelling():
            raise
        return None
    except Exception as exc:
        log(f"共享查询向量不可用: {type(exc).__name__}", "DEBUG", tag="记忆")
        return None


class _PriorityGate:
    """有界端点访问门：查询优先，后台单飞，并发容量允许时为查询留位。

    低速端点服务端本身串行处理，若客户端不做调度，查询会排在批量任务
    之后超时；此门保证查询最多等待一个进行中的调用。
    """

    def __init__(self) -> None:
        self._cond = asyncio.Condition()
        self._in_flight = 0
        self._background = 0
        self._waiting_queries = 0

    async def acquire(self, *, priority: bool) -> None:
        def ready() -> bool:
            # 等待期间端点并发配置可能变化，唤醒后按当前容量放行。
            capacity = max(1, min(8, get_config_int("embed_request_concurrency", 1)))
            if priority:
                return self._in_flight < capacity
            return not self._background and not self._waiting_queries and self._in_flight < max(1, capacity - 1)

        async with self._cond:
            if priority:
                self._waiting_queries += 1
            try:
                await self._cond.wait_for(ready)
                self._in_flight += 1
                self._background += int(not priority)
            finally:
                if priority:
                    self._waiting_queries -= 1
                self._cond.notify_all()

    async def release(self, *, priority: bool) -> None:
        async with self._cond:
            self._in_flight -= 1
            self._background -= int(not priority)
            self._cond.notify_all()


@dataclass(slots=True)
class _Query:
    """同一空间的读者借用一次请求；最后一个读者退出时负责回收。"""

    task: asyncio.Task[list[float] | None]
    readers: int = 0


@dataclass
class _EmbeddingSpace:
    """单次模型配置对应的向量空间。对象被替换时，在途任务仍持有原空间。"""

    revision: str
    identity: VectorSpace | None = None
    dimensions: int | None = None
    # 只长期持有连续双精度值。读者拿到独立列表，不共享可变向量或损失精度。
    _cache: OrderedDict[str, tuple[array[float], float]] = field(default_factory=OrderedDict, repr=False)
    pending: dict[str, _Query] = field(default_factory=dict)

    def _trim(self, reserve: int = 0) -> float:
        ttl = get_config_float("embed_query_cache_ttl_seconds", 300.0)
        capacity = get_config_int("embed_query_cache_size", 256)
        if ttl <= 0 or capacity <= 0:
            self._cache.clear()
            return 0.0
        while len(self._cache) + reserve > capacity:
            self._cache.popitem(last=False)
        return ttl

    def get(self, key: str) -> list[float] | None:
        ttl = self._trim()
        hit = self._cache.get(key)
        if hit and time.monotonic() - hit[1] < ttl:
            self._cache.move_to_end(key)
            return hit[0].tolist()
        self._cache.pop(key, None)
        return None

    def put(self, key: str, vec: list[float]) -> None:
        self._cache.pop(key, None)
        if self._trim(reserve=1):
            self._cache[key] = (array("d", vec), time.monotonic())

    def accept(self, results: list[list[float]]) -> None:
        width = len(results[0])
        if self.dimensions is not None and width != self.dimensions:
            from agent.llm.embeddings import InvalidEmbedding
            raise InvalidEmbedding("同一模型配置返回了不同维度的向量")
        self.dimensions = width


class Embedder:
    """文本嵌入引擎，通过 LLMManager 按用途域查找 ModelType.EMBEDDING 客户端。

    purpose="text"（记忆/对话/技能）与 "vision"（贴纸/图片）各自独立实例，
    可用性状态、限速器、查询缓存互不影响。
    无可用客户端或调用失败时所有方法降级（返回 None/[]，上层回退 FTS-only）。
    """

    def __init__(self, purpose: str = "text") -> None:
        self._purpose = purpose
        self._available: Optional[bool] = None
        self._space = _EmbeddingSpace("")
        self._limiter: Optional[AsyncLimiter] = None
        self._limiter_spec: Optional[Tuple[int, float]] = None
        self._gate = _PriorityGate()

    def _get_client(self) -> LLMClient | None:
        from agent.llm import get_llm_manager
        return get_llm_manager().get_embedding_client(self._purpose)

    def _resolve_client(self) -> LLMClient | None:
        client = self._get_client()
        revision = getattr(client, "config_revision", "")
        if revision != self._space.revision:
            self._reset(revision)
        return client

    def _current(self, space: _EmbeddingSpace) -> bool:
        self._resolve_client()
        return space is self._space

    @property
    def available(self) -> bool:
        client = self._resolve_client()
        if self._available is None:
            self._available = client is not None
            if client:
                name = getattr(client, "name", None) or getattr(getattr(client, "config", None), "name", "?")
                log(f"Embedding 客户端就绪: {name}", tag="思维")
            else:
                log("Embedding 客户端未找到，降级为 FTS-only", "WARNING", tag="思维")
        return self._available

    @property
    def configured_space(self) -> VectorSpace | None:
        """只使用实际嵌入路由的稳定标识。临时配置修订只负责内存在途请求。"""
        client = self._resolve_client()
        if client is None:
            return None
        space = self._space
        if space.identity is None:
            from agent.llm.providers.embedding import embedding_space

            config = getattr(client, "config", None)
            if config is None or not getattr(config, "model", ""):
                name = getattr(client, "name", "") or getattr(config, "name", "")
                if not name:
                    return None
                space.identity = VectorSpace.from_model("local", str(name), "", self._purpose)
            else:
                space.identity = embedding_space(config)
        return space.identity

    @property
    def vector_space(self) -> VectorSpace | None:
        """已获取向量时以实际维度为准，不改写原始配置。"""
        identity = self.configured_space
        if identity is None or not self._space.dimensions:
            return identity
        return VectorSpace(identity.key, self._space.dimensions)

    @property
    def dimensions(self) -> Optional[int]:
        self._resolve_client()
        return self._space.dimensions

    @property
    def client_name(self) -> str:
        """当前域实际使用的 embedding 模型名（无可用客户端返回空串）。"""
        client = self._get_client()
        return str(getattr(getattr(client, "config", None), "name", "") or getattr(client, "name", "") or "")

    @property
    def max_batch_size(self) -> int:
        """当前客户端声明的单批上限（embedding_max_batch；未配置返回 0）。"""
        client = self._get_client()
        value = getattr(getattr(client, "config", None), "embedding_max_batch", 0) if client else 0
        return int(value) if value else 0

    def invalidate(self) -> None:
        """配置变更后重新检测（含限速器与查询缓存重建）。"""
        self._reset("")

    def _reset(self, revision: str) -> None:
        self._space = _EmbeddingSpace(revision)
        self._available = None
        self._limiter = None
        self._limiter_spec = None

    def _get_limiter(self) -> AsyncLimiter:
        """后台批量共享限速器（惰性构建；配置值变化时自动重建，保存即生效）。"""
        spec = (
            max(1, get_config_int("embed_rate_limit_requests", 60)),
            max(1.0, get_config_float("embed_rate_limit_interval_seconds", 60.0)),
        )
        if self._limiter is None or self._limiter_spec != spec:
            self._limiter = AsyncLimiter(spec[0], spec[1])
            self._limiter_spec = spec
        return self._limiter

    async def embed_query(self, text: str) -> list[float] | None:
        """交互式单条查询。超时和失败只影响当前查询，后台负责故障探测。"""
        if not text.strip() or not self.available:
            return None
        return await self._query(hash_text(text), [text])

    @property
    def supports_vision_embedding(self) -> bool:
        """当前 embedding 客户端是否支持图片向量化（文本/图片同一向量空间）。"""
        client = self._resolve_client()
        return bool(client and client.supports_multimodal_embedding)

    async def embed_image(self, image: str, *, text: str = "") -> list[float] | None:
        """图片与可选描述按内容分别嵌入，缓存均值池化后的向量。"""
        if not image or not self.available or not self.supports_vision_embedding:
            return None
        text = text if text.strip() else ""
        key = "img:" + hash_text(f"{len(text)}:{text}{image}")
        return await self._query(key, [text] if text else [], image=image)

    async def _query(self, key: str, texts: list[str], *, image: str = "") -> list[float] | None:
        identity = self.vector_space
        space = self._space
        cached = space.get(key)
        if cached is not None:
            return QueryVector(cached, identity) if identity else cached
        request = space.pending.get(key)
        if request is None or request.task.done():
            task = asyncio.create_task(self._request(space, key, texts, image), name="embedding.query")
            request = space.pending[key] = _Query(task)
        request.readers += 1
        try:
            # 限制当前读者，保留其他消费者仍在等待的请求和独立的端点超时。
            if current_tool_deadline.get() is None:
                vector = await read_shared_vector(request.task)
            else:
                remaining = bounded_deadline(float("inf"), reserve=1.0) - time.monotonic()
                async with asyncio.timeout(max(0.0, remaining)):
                    vector = await read_shared_vector(request.task)
            if vector is None:
                return None
            return QueryVector(vector, identity) if identity else vector.copy()
        except TimeoutError:
            return None
        finally:
            request.readers -= 1
            if not request.readers:
                if space.pending.get(key) is request:
                    del space.pending[key]
                if not request.task.done():
                    request.task.cancel()
                    await asyncio.gather(request.task, return_exceptions=True)

    async def _request(
        self, space: _EmbeddingSpace, key: str, texts: list[str], image: str,
    ) -> list[float] | None:
        """端点超时和失败属于这一次请求，既不重复执行也不写入失败缓存。"""
        timeout = max(0.5, get_config_float("embed_query_timeout_seconds", 15.0))
        try:
            async with asyncio.timeout(timeout):
                results = await self._gated_call(texts, space, query_key=key, image=image)
            return results[0] if results else None
        except TimeoutError:
            log(f"Embedding 查询超时（{timeout:.0f}s，本次降级）", "WARNING", tag="思维")
        except Exception as exc:
            log(f"Embedding 查询失败（本次降级）: {exc}", "WARNING", tag="思维")
        return None

    async def embed_text(self, texts: list[str]) -> list[list[float]]:
        """后台批量 embedding：共享限速 + 优先级门让行 + 抖动重试，最终失败返回 []。"""
        if not texts or not self.available:
            return []
        from agent.llm.embeddings import InvalidEmbedding
        from agent.llm.retry import jittered_backoff

        texts = [t if t.strip() else " " for t in texts]
        space = self._space
        attempts = 1 + max(0, get_config_int("embed_max_retries", 2))
        for attempt in range(1, attempts + 1):
            try:
                async with self._get_limiter():
                    return await self._gated_call(texts, space)
            except Exception as exc:
                if not self._current(space):
                    return []
                reason = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
                if isinstance(exc, InvalidEmbedding) or attempt >= attempts:
                    log(f"Embedding 批量失败（降级 FTS-only）: {reason}", "WARNING", tag="思维")
                    self._available = False
                    return []
                delay = jittered_backoff(attempt, base_delay=1.0, max_delay=10.0)
                log(f"Embedding 批量第 {attempt} 次失败，{delay:.1f}s 后重试: {reason}", "DEBUG", tag="思维")
                await asyncio.sleep(delay)
        return []

    @staticmethod
    async def _invoke(client: LLMClient, texts: list[str], image: str) -> list[list[float]]:
        """单次逻辑请求。图文共同描述一个查询，融合后再交给调度层。"""
        count = len(texts) + bool(image)
        if image:
            contents = [{"text": text} for text in texts] + [{"image": image}]
            results = await client.embed_multimodal(contents)
        else:
            results = await client.embed(texts)
        record_embedding_call(texts=count, chars=sum(map(len, texts)))
        if image and len(results) > 1:
            return [[sum(values) / len(results) for values in zip(*results, strict=True)]]
        return results

    async def _gated_call(
        self, texts: list[str], space: _EmbeddingSpace, *, query_key: str = "", image: str = "",
    ) -> list[list[float]]:
        """排队后再核对配置，旧请求只可返回原交互调用方。"""
        priority = bool(query_key)
        await self._gate.acquire(priority=priority)
        try:
            client = self._resolve_client()
            if not client or space is not self._space:
                return []
            results = await self._invoke(client, texts, image)
            if not self._current(space):
                return results if priority else []
            if results:
                space.accept(results)
                if query_key:
                    space.put(query_key, results[0])
            return results
        finally:
            await self._gate.release(priority=priority)

    async def probe(self) -> bool:
        """故障恢复探测仅修改发起时的端点状态。"""
        client = self._resolve_client()
        space = self._space
        if client:
            try:
                result = await client.embed(["ping"])
                if result and self._current(space):
                    space.accept(result)
                    self._available = True
                    return True
            except Exception as exc:
                log(f"Embedding 探测失败: {type(exc).__name__}", "DEBUG", tag="思维")
        if self._current(space):
            self._available = False
        return False


# ----------------------------------------------------------------------
# 分域实例工厂
# ----------------------------------------------------------------------

_embedders: Dict[str, Embedder] = {}


def get_embedder(purpose: str = "text") -> Embedder:
    """按用途域获取共享 Embedder 实例（text=文本域 / vision=视觉域）。"""
    if purpose not in ("text", "vision"):
        purpose = "text"
    embedder = _embedders.get(purpose)
    if embedder is None:
        embedder = Embedder(purpose=purpose)
        _embedders[purpose] = embedder
    return embedder


def invalidate_embedders() -> None:
    """模型/配置变更后重置全部域实例（下次调用重新检测）。"""
    for embedder in _embedders.values():
        embedder.invalidate()
