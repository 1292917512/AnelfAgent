"""执行会话的模型选择与单次请求快照。

模型看到所属任务的参数与工具，内部模型编号不会进入供应商请求。
Token 预算跟随任务模型的实际窗口，不增加提示文本。
缓存断点按选中的客户端协议装配，其他会话仍使用自己的路由。
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from agent.llm.llm_client import LLMClient
from core.conversation_scope import current_scope
from core.log import log

if TYPE_CHECKING:
    from agent.config import MindConfig
    from agent.llm import ChatModel
    from agent.llm.llm_manager import LLMManager


class ModelRuntime(Protocol):
    """模型调用所需的实时配置与客户端。"""

    config: MindConfig
    llm: ChatModel
    llm_manager: LLMManager | None


_selection: ContextVar[tuple[str, str] | None] = ContextVar("execution_model", default=None)


@contextmanager
def task_model(scope: str, options: dict | None) -> Iterator[None]:
    """预算和媒体处理共享本任务的选择，不改变主模型或嵌套会话。"""
    model_id = (options or {}).get("_model_id")
    token = _selection.set((scope, model_id) if model_id else None)
    try:
        yield
    finally:
        _selection.reset(token)


def execution_client(runtime: ModelRuntime, model_id: str = "", *, warn: bool = False) -> ChatModel:
    """每次请求重新核对启用状态，允许运行中切换主模型。"""
    selected = _selection.get()
    if not model_id and selected and selected[0] == current_scope():
        model_id = selected[1]
    if model_id:
        override = runtime.llm_manager.get_enabled_client(model_id) if runtime.llm_manager else None
        if override is not None:
            return override
        if warn:
            log(f"指定模型 '{model_id}' 不可用，回退到默认模型", "WARNING", tag="思维")
    client = runtime.llm
    if isinstance(client, LLMClient) and not getattr(client.config, "enabled", True) and runtime.llm_manager:
        return runtime.llm_manager.get_default()
    return client


@dataclass(frozen=True, slots=True)
class ModelRequest:
    """一次调用的起始客户端和参数，流式降级沿用同一选择。"""

    client: ChatModel
    options: dict | None

    @classmethod
    def resolve(cls, runtime: ModelRuntime, session_params: dict, options: dict | None) -> ModelRequest:
        params = {**(options or {}), **session_params}
        client = execution_client(runtime, params.pop("_model_id", ""), warn=True)
        return cls(client, params or None)


def context_length(client: ChatModel) -> int:
    return client.input_window if isinstance(client, LLMClient) else 0
