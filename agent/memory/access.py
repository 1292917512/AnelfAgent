"""会话级长期记忆读写限制。

模型在动态区获知限制，保留本轮工作上下文，按需决定读写。
受限时增加一条短说明，关闭时省去记忆检索和笔记内容。
不向稳定前缀追加状态，关闭时移除记忆来源。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager

from agent.messages import build_entity_scope
from agent.session_memory import effective_mode, memory_boundary, mode_for, observe_inputs, sessions_port
from core.entity import EntityRegistry

__all__ = [
    "MEMORY_GROUPS", "CapturePaused", "capture_commit", "effective_mode", "memory_boundary", "memory_denial",
    "mode_for", "observe_inputs", "sessions_port",
]

MEMORY_GROUPS = frozenset({"memory", "notes", "graph"})
_READ = frozenset({
    "navigate_memory", "recall", "memory_index", "get_memory", "memory_stats", "memory_deep_search",
    "cognee_status", "list_cognee_datasets", "list_entity_profiles", "get_entity_profile", "recall_tool_errors",
    "read_notes", "list_memory_files", "read_memory_file", "view_memory_outline", "read_section",
    "graph_query", "graph_list_nodes", "graph_path", "graph_curation_agenda", "task_history",
})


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


class CapturePaused(Exception):
    """来源失效或策略收紧，冻结批次留给后续重验。"""


@asynccontextmanager
async def capture_commit(scope_key: str, rows: list[dict]) -> AsyncIterator[None]:
    """只在最终落库阶段持有来源锁，不跨模型请求。"""
    if not sessions_port.bound:
        yield
        return
    sessions = sessions_port.get()
    # 联合画像包含主身份、群聊及别名原文。按固定顺序短暂取得各来源的锁，避免交叉等待。
    keys = {scope_key, *(r["scope_key"] for r in rows if r.get("scope_key"))}
    async with AsyncExitStack() as stack:
        for key in sorted(keys):
            kind, _, sid = key.partition(":")
            scope = build_entity_scope(kind, "", sid)
            await stack.enter_async_context(sessions.commit_lock(scope))
            if sessions.known_mode(scope) != "normal":
                raise CapturePaused
        if not await sessions.valid_sources(rows):
            raise CapturePaused
        yield
