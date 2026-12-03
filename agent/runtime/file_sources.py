"""从已有登记、便签、技能和规划中核实工作区文件的来源与版本。

模型只在打开明确引用时看到原件摘录与版本比较。散列与查证均在本机完成。
文件正文和工作回执仅随工具结果返回，所有操作均为只读。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from agent.memory.memory_store import MemoryStore
from agent.memory.navigation import citations
from agent.memory.note_references import Reference, file_reference
from agent.planning.references import citing_steps
from agent.runtime.skill_references import SkillReferences
from agent.task.history import citing_file
from agent.utils.file_snapshot import read_file_snapshot, version_state
from core.path import ConfigPaths, project_root, workspace_root


def artifact_sources(record: dict[str, Any]) -> list[str]:
    """仅从已经完成会话投影的任务记录生成导航入口。"""
    return [ref.key for item in record.get("artifacts", [])
            if (ref := file_reference("workspace", item["path"], item.get("revision", "")))]


class FileSources:
    def __init__(self, store: MemoryStore, skills: SkillReferences) -> None:
        self.store = store
        self.skills = skills

    async def read(self, ref: Reference, scope: str, *, cited: bool = False) -> dict[str, Any] | None:
        kind, path, *versions = ref.parts
        keys = [ref.location]
        info: dict[str, Any] = {"root": kind, "path": path}
        if versions:
            info["requested_revision"] = versions[0]
        if kind == "uploads":
            root = Path(project_root()) / ConfigPaths.UPLOAD_DIR / "docs"
            indexed = None if cited else await self.store.get_file("uploads/docs/" + path)
        else:
            root = Path(workspace_root())
            indexed = None
        # 文件路径本身不是公开读取凭据。按最廉价的显式来源短路。
        if not cited and not indexed and not await citations(self.store, keys, limit=8):
            if not await asyncio.to_thread(self.skills.citing, keys) and not await citing_steps(self.store, keys, scope, 0, 1):
                if kind != "workspace":
                    return None
                if not await asyncio.to_thread(citing_file, path, scope, owner_only=True, limit=1):
                    if await asyncio.to_thread(citing_file, path, scope, limit=1):
                        return {**info, "file_state": "receipt_only"}
                    return None
        snapshot = await asyncio.to_thread(read_file_snapshot, root, path, preview=True)
        if not snapshot:
            return {**info, "file_state": "unavailable"}
        current = snapshot["revision"]
        state = version_state(versions[0] if versions else "", snapshot)
        result = {**info, "size": snapshot["size"], "revision": current, "file_state": state}
        if state in ("changed", "unverified"):
            result["current_reference"] = ref.location
        if state in ("matched", "current"):
            result["excerpt"] = snapshot["excerpt"]
        if not cited and kind == "workspace":
            node = await self.store.graph.get_node("thing:" + path)
            if node and not node["archived"]:
                result["source_references"] = [Reference("entity", (node["node_key"],)).key]
        return result
