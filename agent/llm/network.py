"""模型网络客户端：统一路由与节点缓存连接亲和。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from threading import Lock
from typing import Any, Callable, Iterator, TypeVar

import httpx
import litellm

from core.network import AsyncNetworkTransport, ProxyMode, async_network_client


class ModelHTTPClient(httpx.AsyncClient):
    """LiteLLM 可共享的网络客户端，不在请求参数深拷贝时复制连接池。"""

    def __init__(self, mode: Callable[[], ProxyMode], timeout: float, pool_size: int = 100) -> None:
        self.network_transport = AsyncNetworkTransport(mode, limits=httpx.Limits(max_connections=pool_size, max_keepalive_connections=pool_size))
        super().__init__(transport=self.network_transport, trust_env=False, timeout=timeout)

    def __deepcopy__(self, memo: dict) -> ModelHTTPClient:
        return self


class ModelHTTPHandler(litellm.AsyncHTTPHandler):
    """原生 HTTP 协议的网络 handler，小连接池保持网关节点缓存亲和。"""

    def __init__(self, mode: Callable[[], ProxyMode], pool_size: int, timeout: float) -> None:
        self._mode, self._pool_size = mode, max(1, pool_size)
        super().__init__(timeout=timeout)

    def create_client(self, timeout: Any, event_hooks: Any = None,
                      ssl_verify: Any = None, shared_session: Any = None) -> httpx.AsyncClient:
        return async_network_client(
            proxy_mode=self._mode, timeout=timeout, follow_redirects=True,
            limits=httpx.Limits(max_connections=self._pool_size, max_keepalive_connections=self._pool_size),
            event_hooks=event_hooks, verify=True if ssl_verify is None else ssl_verify,
        )


_active_client: ContextVar[ModelHTTPClient | None] = ContextVar("model_network", default=None)
_session_lock = Lock()
_shared_slot: tuple[asyncio.AbstractEventLoop, AsyncNetworkTransport] | None = None


def _shared_transport() -> AsyncNetworkTransport:
    """无模型上下文调用方的共享传输：按全局代理策略路由，按事件循环缓存。

    传输的连接池绑定创建它的事件循环，循环更替时整体换新（旧循环已死，
    其池无需也不能跨循环关闭）。
    """
    global _shared_slot
    loop = asyncio.get_running_loop()
    with _session_lock:
        if _shared_slot is None or _shared_slot[0] is not loop:
            _shared_slot = (loop, AsyncNetworkTransport("system"))
        return _shared_slot[1]


class _SessionTransport(httpx.AsyncBaseTransport):
    """把 LiteLLM SDK 的共享 HTTP 会话转接到当前模型持有的连接池。

    SDK 会话是进程级全局：绑定模型上下文的请求走各自的传输（保持策略隔离
    与节点缓存亲和），上下文之外直用 litellm 的组件（记忆投影、后台评审等）
    回退到全局代理策略的共享传输。
    """

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        client = _active_client.get()
        if client is None:
            return await _shared_transport().handle_async_request(request)
        # SDK 直接复用传输，须补上模型客户端自身的请求观察钩子。
        for hook in client.event_hooks["request"]:
            await hook(request)
        return await client.network_transport.handle_async_request(request)


class _SessionClient(httpx.AsyncClient):
    """无连接资源的 SDK 会话入口，连接池由具体模型负责关闭。"""

    def __init__(self) -> None:
        super().__init__(transport=_SessionTransport(), trust_env=False, follow_redirects=True)


@contextmanager
def model_network(client: ModelHTTPClient | None) -> Iterator[_SessionClient | None]:
    """绑定请求级网络上下文，跨 SDK 缓存和并发任务保持模型策略隔离。"""
    if client is None:
        yield None
        return
    with _session_lock:
        if not isinstance(litellm.aclient_session, _SessionClient) or litellm.aclient_session.is_closed:
            litellm.aclient_session = _SessionClient()
        session = litellm.aclient_session
    token = _active_client.set(client)
    try:
        yield session
    finally:
        _active_client.reset(token)


@asynccontextmanager
async def model_request(
    client: ModelHTTPClient | None, api_type: str, *, embedding_timeout: float | None = None,
) -> AsyncIterator[None]:
    """路由首次请求，包括 LiteLLM 忽略 client 参数、固定使用共享 handler 的适配器。"""
    with model_network(client) as session:
        if session is not None:
            handler = _shared_handler(api_type, embedding_timeout)
            if handler is not None and handler.client is not session:
                # 共享 handler 不持有任何模型的连接池。首次使用时替换默认客户端，
                # 在让出事件循环前完成切换，并发请求始终按各自的 ContextVar 路由。
                previous = handler.client
                handler.client = session
                if not isinstance(previous, _SessionClient):
                    await previous.aclose()
        yield


def _shared_handler(api_type: str, embedding_timeout: float | None) -> litellm.AsyncHTTPHandler | None:
    """通过 SDK 的工厂获取实际 handler，沿用其事件循环隔离和缓存淘汰机制。"""
    if api_type not in {"cohere", "gemini", "ollama"}:
        return None
    from litellm.llms.custom_httpx.http_handler import get_async_httpx_client

    if embedding_timeout is None:
        if api_type == "cohere":
            return get_async_httpx_client("cohere_chat", params={"ssl_verify": None})
    elif api_type == "gemini":
        return get_async_httpx_client("vertex_ai", params={"timeout": embedding_timeout})
    elif api_type == "ollama":
        return litellm.module_level_aclient
    return None


_Item = TypeVar("_Item")


async def network_stream(client: ModelHTTPClient | None, stream: AsyncIterator[_Item]) -> AsyncIterator[_Item]:
    """只在读取流事件时绑定网络上下文，不将上下文泄漏给事件消费方。"""
    while True:
        with model_network(client):
            try:
                item = await anext(stream)
            except StopAsyncIteration:
                return
        yield item
