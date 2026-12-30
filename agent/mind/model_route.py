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
from agent.llm.model_router import ModelRouter, Requirements
from agent.llm.reply_reasoning import ReplyPreference
from agent.llm.routing_policy import PURPOSES, route_purpose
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


@dataclass(slots=True)
class _Selection:
    """工具子任务共享当前回复的选择，退出上下文后不再接受修改。"""

    scope: str
    model_id: str
    purpose: str
    active: bool = True


_selection: ContextVar[_Selection | None] = ContextVar("execution_model", default=None)


def reply_selection(scope: str) -> _Selection | None:
    selected = _selection.get()
    if (selected and selected.active and selected.purpose == "reply"
            and selected.scope == scope == current_scope() and scope != "_global"):
        return selected
    return None


@contextmanager
def task_model(scope: str, options: dict | None, *, purpose: str = "reflect") -> Iterator[None]:
    """预算和媒体处理共享本任务的选择，不改变主模型或嵌套会话。"""
    model_id = (options or {}).get("_model_id", "")
    selected = _Selection(scope, model_id, route_purpose(purpose))
    token = _selection.set(selected)
    try:
        yield
    finally:
        selected.active = False
        _selection.reset(token)


def runtime_router(runtime: ModelRuntime) -> ModelRouter | None:
    router = getattr(getattr(runtime, "llm_manager", None), "router", None)
    return router if isinstance(router, ModelRouter) else None


def execution_client(
    runtime: ModelRuntime, model_id: str = "", *, purpose: str = "", warn: bool = False,
) -> ChatModel:
    """显式任务或会话模型优先，然后使用同用途规则和已有运行时默认。"""
    selected = _selection.get()
    if selected and selected.active and selected.scope == current_scope():
        if not purpose or route_purpose(purpose) == selected.purpose:
            model_id = model_id or selected.model_id
            purpose = selected.purpose
    manager = getattr(runtime, "llm_manager", None)
    needs = Requirements(tools=bool(purpose and PURPOSES[route_purpose(purpose)].requires_tools))
    if model_id:
        override = manager.get_enabled_client(model_id) if manager else None
        if override is not None and (not isinstance(override, LLMClient) or needs.matches(override)):
            return override
        if warn:
            log(f"指定模型 '{model_id}' 不可用，回退到用途默认模型", "WARNING", tag="思维")
    client = runtime.llm
    if isinstance(client, LLMClient) and manager and (
        client.config.name == "_empty" or not getattr(client.config, "active", getattr(client.config, "enabled", True))
    ):
        client = manager.get_default()
    router = runtime_router(runtime)
    if router and purpose and isinstance(client, LLMClient):
        return router.preferred(route_purpose(purpose), client, needs)
    return client


def reply_pin(preference: ReplyPreference | None) -> str:
    """只有显式选择才能固定模型。思考档位和速度的归属模型不参与路由。"""
    return preference.model_id if preference and preference.use_model else ""


@contextmanager
def reply_model(runtime: ModelRuntime, scope: str, preference: ReplyPreference | None) -> Iterator[ChatModel]:
    """显式选择只在当前回复的作用域有效。"""
    model_id = reply_pin(preference)
    with task_model(scope, {"_model_id": model_id}, purpose="reply"):
        yield execution_client(runtime, model_id, purpose="reply", warn=True)


@dataclass(frozen=True, slots=True)
class ModelRequest:
    """一次调用的起始客户端和参数，流式降级沿用同一选择。"""

    client: ChatModel
    options: dict | None
    route_key: str = "reply"

    @classmethod
    def resolve(
        cls, runtime: ModelRuntime, session_params: dict, options: dict | None, purpose: str = "reply",
    ) -> ModelRequest:
        params = {**(options or {}), **session_params}
        key = route_purpose(purpose)
        client = execution_client(runtime, params.pop("_model_id", ""), purpose=key, warn=True)
        router = runtime_router(runtime)
        final = router.policy.rule(key).options(params or None) if router else params or None
        return cls(client, final, key)


def context_length(client: ChatModel) -> int:
    return client.input_window if isinstance(client, LLMClient) else 0
