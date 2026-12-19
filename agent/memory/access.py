"""会话级长期记忆读写限制。

模型在动态区获知限制，保留本轮工作上下文，按需决定读写。
受限时增加一条短说明，关闭时省去记忆检索和笔记内容。
不向稳定前缀追加状态，关闭时移除记忆来源。
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from agent.storage.session_state import MemoryMode, SessionState
from core.entity import EntityRegistry
from core.latebind import LateBinding
from core.tool_context import request_trace

sessions_port: LateBinding[SessionState] = LateBinding("memory.sessions")
MEMORY_GROUPS = frozenset({"memory", "notes", "graph"})
_READ = frozenset({
    "navigate_memory", "recall", "memory_index", "get_memory", "memory_stats", "memory_deep_search",
    "cognee_status", "list_cognee_datasets", "list_entity_profiles", "get_entity_profile", "recall_tool_errors",
    "read_notes", "list_memory_files", "read_memory_file", "view_memory_outline", "read_section",
    "graph_query", "graph_list_nodes", "graph_path", "graph_curation_agenda", "task_history",
})
_rank = {"normal": 0, "read-only": 1, "off": 2}


@dataclass
class MemoryBoundary:
    scope: str
    floor: MemoryMode
    inputs: frozenset[int]


_parents: ContextVar[tuple[MemoryBoundary, ...]] = ContextVar("memory_limits", default=())


def mode_for(scope: str) -> MemoryMode:
    """查询会话实际策略，独立维护任务使用其自身的范围。"""
    return sessions_port.get().known_mode(scope) if sessions_port.bound else "normal"


def effective_mode(scope: str) -> MemoryMode:
    modes = [mode_for(scope), mode_for(request_trace().get("scope", ""))]
    for parent in _parents.get():
        modes.extend((parent.floor, mode_for(parent.scope)))
    return max(modes, key=_rank.__getitem__)


@contextmanager
def memory_boundary(scope: str, inputs: frozenset[int] = frozenset()) -> Iterator[None]:
    token = _parents.set((*_parents.get(), MemoryBoundary(scope, effective_mode(scope), inputs)))
    try:
        yield
    finally:
        _parents.reset(token)


async def observe_inputs(scope: str, ids: frozenset[int], *, private: bool = False) -> None:
    parents = _parents.get()
    if not parents or parents[-1].scope != scope:
        return
    turn = parents[-1]
    new_ids = ids - turn.inputs
    turn.inputs |= ids
    if private and turn.floor == "normal":
        turn.floor = "read-only"
        new_ids = turn.inputs
    if new_ids and turn.floor != "normal" and sessions_port.bound:
        await sessions_port.get().exclude_pending(scope, new_ids)


def memory_denial(name: str, scope: str) -> str:
    mode = effective_mode(scope)
    if mode == "normal" or name == "set_recall_policy":
        return ""
    entity = EntityRegistry.get(name)
    if entity is None or entity.group not in MEMORY_GROUPS:
        return ""
    if mode == "read-only" and name in _READ:
        return ""
    return "本会话已关闭长期记忆" if mode == "off" else "本会话长期记忆只读"
