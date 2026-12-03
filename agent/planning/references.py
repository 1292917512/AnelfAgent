"""沿规划原件反查成果。目标版本、归档和步骤标识均由规划存储决定。

模型只在主动打开原件时看到引用它的目标或步骤。反查只返回标识，不重复注入正文。
查询限定在规划来源，先筛文本再核实 Markdown 引用，稳定前缀不参与。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from agent.memory.navigation import accessible
from agent.memory.note_references import Reference, note_citations

from .goals import iter_goals

if TYPE_CHECKING:
    from agent.memory.memory_store import MemoryStore


def step_sources(step: dict[str, Any]) -> list[str]:
    return list(dict.fromkeys(item.target for item in note_citations("\n".join((step["content"], step["note"])))))


async def citing_steps(store: MemoryStore, targets: list[str], scope: str, offset: int, limit: int) -> list[str]:
    keys = set(targets)
    # URI 允许非 ASCII 原文或百分号编码。按语法前缀缩小目标集合，再核对规范化后的引用。
    terms = {key.partition("/")[0] + "/" if key.startswith("anelf-ref:") else key for key in keys}
    if any(key.startswith("anelf-ref:tag/") for key in keys):
        terms.add("[")
    if any(key.startswith("anelf-ref:file/") for key in keys):
        terms.update(("](./", "[file:"))

    def matches(items: list[str]) -> bool:
        return any(key in keys or ((ref := Reference.parse(key)) is not None and ref.location in keys) for key in items)

    page = []
    async for entry, goal in iter_goals(store, include_archived=True, contains_any=tuple(sorted(terms))):
        if not accessible(entry, scope):
            continue
        gid = goal["goal_id"]
        refs = []
        if matches([item.target for item in note_citations(goal.get("description") or "")]):
            refs.append(Reference("goal", (gid,)).key)
        refs.extend(Reference("goal_step", (gid, step["step_id"])).key for step in goal["steps"]
                    if matches(step_sources(step)))
        for ref in refs:
            if offset:
                offset -= 1
            else:
                page.append(ref)
                if len(page) == limit:
                    return page
    return page
