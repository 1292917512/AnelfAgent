"""记忆合并的候选选择、版本核验和事实归并，写入与审计由 MemoryStore 在同一事务内完成。"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any

import aiosqlite

from ..memory_types import MemoryEntry
from ..provenance import merge_metadata
from ._shared import MEM_COLUMNS_NO_EMB, compute_effective_score, row_to_entry


class MergeConflict(ValueError):
    """选中的记忆已变更、归档或被合并。"""

    def __init__(self, changed_ids: list[int]) -> None:
        self.changed_ids = changed_ids
        super().__init__("记忆已变化，请核对最新版本后重试")


class MergeRejected(ValueError):
    """合并选择不完整或含有系统独占条目。"""


@dataclass(frozen=True, slots=True)
class MergeReceipt:
    keep_id: int
    merged_from: tuple[int, ...]


@dataclass(slots=True)
class MergePlan:
    keep: MemoryEntry
    drops: list[MemoryEntry]
    content_changed: bool = False

    def combine(self, content: str | None, metadata: dict[str, Any] | None, extra_tags: list[str] | None) -> None:
        """保留主记录本地状态，只从其他条目继承来源、敏感度和一致的时间语义。"""
        keep = self.keep
        sources = [keep.metadata, *(d.metadata for d in self.drops)]
        lineage: list[dict[str, Any]] = [
            {key: m[key] for key in ("origins", "sensitivity") if key in m} for m in sources[1:]
        ]
        keep.metadata = merge_metadata(keep.metadata, *lineage, metadata or {})
        if metadata:
            sources.append(metadata)
        for key in ("activity_date", "temporal_scope"):
            if len({str(m.get(key, "")) for m in sources}) > 1:
                keep.metadata.pop(key, None)
        keep.tags = list(dict.fromkeys(keep.tags + [t for d in self.drops for t in d.tags] + (extra_tags or [])))
        previous = [i for i in keep.metadata.get("merged_from", []) if isinstance(i, int)]
        keep.metadata["merged_from"] = list(dict.fromkeys([*previous, *(d.id for d in self.drops)]))
        keep.access_count += sum(d.access_count for d in self.drops)
        keep.importance = max(e.importance for e in (keep, *self.drops))
        if content and content != keep.content:
            self.content_changed = True
            keep.content = content
            keep.embedding = None


async def select_merge(
    db: aiosqlite.Connection, ids: list[int], *, keep_id: int | None, expected_versions: dict[int, int] | None,
) -> MergePlan | None:
    """在写事务内批量读取候选。指定修订时整组提交，自主筛选时跳过不可合并项。"""
    unique = list(dict.fromkeys(ids))
    if expected_versions is not None and (len(ids) != len(unique) or set(unique) != expected_versions.keys()):
        raise MergeRejected("每条选中记忆必须有且仅有一个版本")
    if len(unique) < 2:
        return None
    rows = await db.execute_fetchall(
        f"SELECT {MEM_COLUMNS_NO_EMB} FROM memories WHERE id IN (SELECT value FROM json_each(?)) "
        "AND importance>0 AND json_extract(metadata_json,'$.merged_into') IS NULL", (json.dumps(unique),),
    )
    entries = {int(r["id"]): row_to_entry(r, with_embedding=False) for r in rows}
    if expected_versions is not None:
        changed = [i for i in unique if i not in entries or entries[i].version != expected_versions[i]]
        if changed:
            raise MergeConflict(changed)
        blocked = [i for i in unique if entries[i].merge_blocked]
        if blocked:
            raise MergeRejected(f"以下记忆由系统独立维护，无法合并：{blocked}")
    candidates = [entries[i] for i in unique if i in entries and not entries[i].merge_blocked]
    if len(candidates) < 2:
        return None
    if keep_id is None:
        now = time.time()
        keep = max(candidates, key=lambda entry: compute_effective_score(entry, now))
    else:
        if keep_id not in entries or entries[keep_id].merge_blocked:
            return None
        keep = entries[keep_id]
    return MergePlan(keep, [e for e in candidates if e.id != keep.id])
