"""全局搜索服务 — 聚合记忆、日志、工作区文件、会话记录的统一搜索。"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable
from typing import Any

from agent.messages import build_entity_scope, parse_scope_id
from core.log import log, query_log_buffer
from core.text_passage import select_passage
from services._runtime import get_runtime
from services.workspace import WorkspaceService

_Hits = list[dict[str, Any]]
_MEMORY_FIELDS = ("id", "source", "reference", "path", "start_line", "snippet", "memory_type", "tags", "score")


class SearchService:
    """聚合独立数据源，区分空结果和检索失败。"""

    async def global_search(self, q: str, limit: int) -> dict[str, Any]:
        unavailable: list[str] = []

        async def collect(source: str, search: Awaitable[_Hits]) -> _Hits:
            try:
                return await search
            except Exception as exc:
                log(f"全局搜索 {source} 不可用: {type(exc).__name__}", "DEBUG")
                unavailable.append(source)
                return []

        memory, conversations, files, logs = await asyncio.gather(
            collect("memory", self._search_memory(q, limit)),
            collect("conversations", self._search_conversations(q, limit)),
            collect("files", asyncio.to_thread(lambda: WorkspaceService().search_files(q, limit)["files"])),
            collect("logs", asyncio.to_thread(query_log_buffer, keyword=q, limit=limit)),
        )
        return {
            "query": q, "memory": memory, "logs": logs, "files": files, "conversations": conversations,
            **({"unavailable": sorted(unavailable)} if unavailable else {}),
        }

    @staticmethod
    async def _search_memory(q: str, limit: int) -> _Hits:
        from services.memory import MemoryService

        results = await MemoryService().search_ltm(query=q, limit=limit)
        return [{key: hit[key] for key in _MEMORY_FIELDS if key in hit} for hit in results]

    @staticmethod
    async def _search_conversations(q: str, limit: int) -> _Hits:
        rt = get_runtime()
        if rt is None:
            return []
        rows = await rt.data_center.sqlite.search_conversation_global(q, limit=limit)
        results: _Hits = []
        for row in rows:
            ts_ns = row.get("ts_ns") or 0
            ts = ts_ns / 1e9 if ts_ns > 1e15 else ts_ns
            results.append({
                "id": row["id"],
                "scope": build_entity_scope(row["scope_type"], *parse_scope_id(row["scope_id"])),
                "role": row["role"],
                "snippet": select_passage(row["content"], (q,), max_chars=200).text,
                "time": time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts else "",
            })
        return results
