"""Cognee 适配器的宿主边界：有限重试、生成并发与单次召回向量复用。

模型看到什么：沿用 Cognee 抽取提示词，图谱请求附加字段和关系端点约束。
token 影响：图谱约束约百余 token。失败组不再启动排队的生成，同一召回内相同查询只向量化一次。
缓存影响：查询缓存仅存活于本次调用，不改变稳定提示词前缀。
"""

from __future__ import annotations

import asyncio
import importlib
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import cache, wraps
from typing import Any
from weakref import WeakKeyDictionary

from tenacity import retry_if_exception, stop_after_attempt

from agent.llm.retry import throttle_signal

from .chat_routing import uses_responses
from .errors import OutputLimitError, StructuredOutputError, retryable, safe_output_error
from .extraction import extract_graph
from .graph_validation import extraction_graph_model, graph_instructions
from .model_requests import model_request
from .output_format import bind_instructor

_llm_slots: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = WeakKeyDictionary()


@dataclass(slots=True)
class _ExtractionBatch:
    """同一次原子发布中的抽取共享失败信号，不保留异常栈或任何模型正文。"""

    failure: str = ""
    truncated: bool = False

    def check(self) -> None:
        if self.truncated:
            raise OutputLimitError()
        if self.failure:
            raise StructuredOutputError(self.failure)


_extraction: ContextVar[_ExtractionBatch | None] = ContextVar("cognee_extraction", default=None)


@contextmanager
def extraction_batch() -> Iterator[None]:
    """同组已无法发布时阻止尚未开始的请求，不中断其他发布组或读请求。"""
    token = _extraction.set(_ExtractionBatch())
    try:
        yield
    finally:
        _extraction.reset(token)


QueryCache = dict[tuple[int, tuple[str, ...]], asyncio.Task[list[list[float]]]]
_query_cache: ContextVar[QueryCache | None] = ContextVar(
    "cognee_query_embeddings", default=None,
)


@asynccontextmanager
async def query_embeddings(shared: QueryCache | None = None) -> AsyncIterator[None]:
    """跨并行数据集共享查询向量，退出时取消并回收仍在途的请求。"""
    cache: QueryCache = shared if shared is not None else {}
    token = _query_cache.set(cache)
    try:
        yield
    finally:
        _query_cache.reset(token)
        if shared is None:
            await close_query_cache(cache)


async def close_query_cache(cache: QueryCache) -> None:
    for task in cache.values():
        if not task.done():
            task.cancel()
    await asyncio.gather(*cache.values(), return_exceptions=True)
    cache.clear()


def _wrap_embed(engine: Any) -> None:
    if getattr(engine, "_anelf_query_cache", False):
        return
    original: Callable[[list[str]], Awaitable[list[list[float]]]] = engine.embed_text

    @wraps(original)
    async def embed(text: list[str]) -> list[list[float]]:
        cache = _query_cache.get()
        if cache is None or len(text) != 1:
            return await original(text)
        key = (id(engine), tuple(text))
        task = cache.get(key)
        if task is None:
            async def produce() -> list[list[float]]:
                return await original(text)

            task = asyncio.create_task(produce())
            cache[key] = task
        # 取消一条检索通道不得取消其他通道借用的向量请求。
        return await asyncio.shield(task)

    engine.embed_text = embed
    engine._anelf_query_cache = True


@cache
def install_llm() -> None:
    """正式抽取和隔离测试共用重试、并发与传输策略，不初始化存储适配器。"""
    from cognee.infrastructure.llm.LLMGateway import LLMGateway

    from .native_output import NativeOutputAdapter
    from .sdk_contract import require_parameters

    require_parameters(LLMGateway.acreate_structured_output, {"text_input", "system_prompt", "response_model"},
                       "acreate_structured_output")
    _install_responses_bridge()

    def limit_retries(method: Any) -> None:
        policy = getattr(method, "retry", None)
        if policy is not None:
            policy.stop = stop_after_attempt(3)
            policy.retry = retry_if_exception(lambda exc: throttle_signal(exc) is None and retryable(exc))

    native: Any = importlib.import_module(
        "cognee.infrastructure.llm.structured_output_framework.litellm_native.get_native_client")
    limit_retries(NativeOutputAdapter.acreate_structured_output)
    native.NativeLiteLLMAdapter = NativeOutputAdapter
    legacy: Any = importlib.import_module(
        "cognee.infrastructure.llm.structured_output_framework.litellm_instructor.llm.get_llm_client")
    original_client = legacy.get_llm_client

    @wraps(original_client)
    def get_client(*args: Any, **kwargs: Any) -> Any:
        client = original_client(*args, **kwargs)
        limit_retries(client.acreate_structured_output)
        bind_instructor(client)
        return client

    legacy.get_llm_client = get_client
    original_completion = LLMGateway.acreate_structured_output

    @wraps(original_completion)
    async def completion(text_input: str, system_prompt: str, response_model: type[Any], **kwargs: Any) -> Any:
        from cognee.infrastructure.llm import get_llm_config

        loop = asyncio.get_running_loop()
        slots = _llm_slots.setdefault(loop, asyncio.Semaphore(4))
        async with slots:
            graph = response_model is extraction_graph_model()
            batch = _extraction.get() if graph else None
            if batch:
                batch.check()
            config = get_llm_config()
            if graph:
                system_prompt += graph_instructions()
            client = None
            if uses_responses(config.llm_model):
                from agent.llm.network import ModelHTTPHandler

                # Responses bridge 不使用 LiteLLM 的共享 SDK 会话，显式接回宿主网络策略。
                client = ModelHTTPHandler(lambda: "system", 4, config.llm_args["timeout"])
                kwargs["client"] = client
            async def generate(part: str) -> Any:
                async with model_request("chat"):
                    if batch:
                        batch.check()
                    try:
                        return await original_completion(part, system_prompt, response_model, **kwargs)
                    except Exception as exc:
                        public = safe_output_error(exc)
                        if public is exc:
                            raise
                        raise public from None

            try:
                if graph:
                    return await extract_graph(text_input, generate)
                return await generate(text_input)
            except Exception as exc:
                if batch and not batch.failure and isinstance(exc, (StructuredOutputError, OutputLimitError)):
                    batch.failure = str(exc)
                    batch.truncated = isinstance(exc, OutputLimitError)
                raise
            finally:
                if client is not None:
                    await client.close()

    LLMGateway.acreate_structured_output = staticmethod(completion)


def _schedule_embedding_engine(engine_type: type[Any]) -> None:
    """复用 SDK 每次网络尝试的限速入口。过长输入递归拆分时，父请求已归还名额。"""
    module: Any = importlib.import_module(engine_type.__module__)
    original = getattr(module, "embedding_rate_limiter_context_manager", None)
    if original is None or original.__module__ == __name__:
        return

    @asynccontextmanager
    async def scheduled() -> AsyncIterator[None]:
        async with original(), model_request("embedding"):
            yield

    module.embedding_rate_limiter_context_manager = scheduled
    for name in ("embed_text", "_get_embedding"):
        policy = getattr(getattr(engine_type, name, None), "retry", None)
        if policy is not None:
            policy.retry = policy.retry & retry_if_exception(lambda exc: throttle_signal(exc) is None)
            policy.stop = policy.stop | stop_after_attempt(3)


@cache
def install() -> None:
    """在独立的索引工作进程内安装全部适配器。"""
    from .deletion import install as install_deletion_reads

    install_llm()
    install_deletion_reads()
    factory: Any = importlib.import_module("cognee.infrastructure.databases.vector.embeddings.get_embedding_engine")
    original_factory = factory.create_embedding_engine

    @wraps(original_factory)
    def create_engine(*args: Any, **kwargs: Any) -> Any:
        engine = original_factory(*args, **kwargs)
        _schedule_embedding_engine(type(engine))
        transport = getattr(engine, "_client", None)
        if transport is not None and hasattr(transport, "max_retries"):
            transport.max_retries = 0
        _wrap_embed(engine)
        return engine

    for name in ("cache_clear", "cache_info", "cache_parameters"):
        setattr(create_engine, name, getattr(original_factory, name))
    factory.create_embedding_engine = create_engine
    # drop_params 仅作用于 Cognee embedding，不能改变宿主所有 LLM 请求。
    embedding_module: Any = importlib.import_module(
        "cognee.infrastructure.databases.vector.embeddings.LiteLLMEmbeddingEngine")
    embedding_module.litellm = _EmbeddingTransport(embedding_module.litellm)
    from cognee.infrastructure.databases.vector.lancedb.LanceDBAdapter import LanceDBAdapter

    # 压缩只由宿主空闲窗口调度，防止构图收尾绕过保留期与写盘熔断。
    LanceDBAdapter._compaction_skip_reason = _host_compaction_reason


def _install_responses_bridge() -> None:
    """仅在索引进程内保留 Chat 与 Responses 转换时遗漏的 HTTP 客户端和拒绝信号。"""
    bridge: Any = importlib.import_module("litellm.completion_extras.litellm_responses_transformation.handler")
    transformation: Any = importlib.import_module("litellm.completion_extras.litellm_responses_transformation.transformation")

    active_client: ContextVar[Any] = ContextVar("cognee_responses_client", default=None)
    original_completion = bridge.ResponsesToCompletionBridgeHandler.acompletion
    original_request = transformation.LiteLLMResponsesTransformationHandler.transform_request
    original_response = transformation.LiteLLMResponsesTransformationHandler.transform_response

    @wraps(original_completion)
    async def completion(self: Any, *args: Any, **kwargs: Any) -> Any:
        token = active_client.set(kwargs.get("client"))
        try:
            return await original_completion(self, *args, **kwargs)
        finally:
            active_client.reset(token)

    @wraps(original_request)
    def request(self: Any, *args: Any, **kwargs: Any) -> Any:
        result = original_request(self, *args, **kwargs)
        if result.get("client") is None and active_client.get() is not None:
            result["client"] = active_client.get()
        return result

    @wraps(original_response)
    def response(self: Any, model: str, raw_response: Any, *args: Any, **kwargs: Any) -> Any:
        result = original_response(self, model, raw_response, *args, **kwargs)
        # Responses 可正常结束但返回 refusal。只传递结束原因，不带出拒绝正文。
        if result.choices and any(
            getattr(part, "type", None) == "refusal"
            for item in raw_response.output for part in (getattr(item, "content", None) or ())
        ):
            result.choices[0].finish_reason = "content_filter"
        return result

    bridge.ResponsesToCompletionBridgeHandler.acompletion = completion
    transformation.LiteLLMResponsesTransformationHandler.transform_request = request
    transformation.LiteLLMResponsesTransformationHandler.transform_response = response


def _host_compaction_reason(_adapter: Any) -> str:
    """库内构图收尾压缩统一交给宿主存储维护。"""
    return "host_managed"


class _EmbeddingTransport:
    """保留 LiteLLM 模块接口，仅给此适配器的向量请求设置兼容参数。"""

    def __init__(self, module: Any) -> None:
        self._module = module

    def __getattr__(self, name: str) -> Any:
        return getattr(self._module, name)

    async def aembedding(self, **kwargs: Any) -> Any:
        kwargs.setdefault("drop_params", True)
        kwargs["max_retries"] = 0
        return await self._module.aembedding(**kwargs)
