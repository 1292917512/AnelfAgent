"""手动检索的记忆联想，按显式链接、同标签和二跳的顺序填充剩余名额。

模型可见：沿用 related 的来源和跳数标记，不把联想混入主命中。
Token 影响：受调用方条数限制，读取链接和标签时不加载向量。
缓存影响：只进入当次工具回执，不改变前缀。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .memory_types import MemorySearchResult
from .store.tag_intel import ASSOC_PREFIXES

if TYPE_CHECKING:
    from .memory_store import MemoryStore


async def recall_associations(
    store: MemoryStore, results: list[MemorySearchResult], *, limit: int, deep: bool,
) -> list[MemorySearchResult]:
    """优先保留记忆之间的显式纠正、补充与依赖；检索范围由调用方控制。"""
    if not results:
        return []
    seen: set[int] = set()
    native: list[tuple[int, MemorySearchResult]] = []
    for hit in results:
        if ref := hit.memory_reference():
            mid = int(ref[4:])
            seen.add(mid)
            if hit.source == "memory":
                native.append((mid, hit))
    related: list[MemorySearchResult] = []
    for mid, hit in native[:5]:
        for linked in hit.linked_ids:
            if linked in seen:
                continue
            target = await store.get(linked, with_embedding=False)
            if target is None or target.importance <= 0 or target.id is None:
                continue
            seen.add(linked)
            related.append(MemorySearchResult.from_entry(target, 0.9, flags={"hop": "link", "linked_from": mid}))
            if len(related) >= limit:
                return related

    seeds = dict.fromkeys(tag for hit in results for tag in hit.tags if tag.startswith(ASSOC_PREFIXES))
    if deep:
        # 高分图谱片段只提供线索，标签回到当前有效的原件获取。
        projected: set[int] = set()
        for hit in results:
            if not hit.source.startswith("cognee") or hit.score < 0.5:
                continue
            try:
                ref_id = int(hit.provenance.get("anelf_memory_id") or 0)
            except (TypeError, ValueError):
                continue
            if ref_id > 0 and ref_id not in projected:
                projected.add(ref_id)
                entry = await store.get(ref_id, with_embedding=False)
                if entry and entry.importance > 0:
                    seeds.update(dict.fromkeys(t for t in entry.tags if t.startswith(ASSOC_PREFIXES)))
    if seeds:
        tags = await store.expand_tag_seeds(list(seeds))
        neighbors = await store.search_associative(tags, exclude_ids=seen, limit=limit - len(related))
        related.extend(MemorySearchResult.from_entry(entry, score) for entry, score in neighbors)
        seen.update(entry.id for entry, _ in neighbors if entry.id is not None)
    if deep and len(related) < limit:
        tags = list(dict.fromkeys(t for item in related for t in item.tags if t.startswith(ASSOC_PREFIXES)))
        if tags:
            neighbors = await store.search_associative(tags, exclude_ids=seen, limit=limit - len(related))
            related.extend(MemorySearchResult.from_entry(entry, score * 0.75, flags={"hop": 2})
                           for entry, score in neighbors)
    return related
