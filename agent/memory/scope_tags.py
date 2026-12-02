"""把当前会话映射到记忆使用的实体标签。

模型可在当前子会话想起该对象的长期事实及本会话记录，沿用事实原有的频道与出处。
匹配只使用本地身份字段，复用召回预算，无额外模型调用。
结果进入既有记忆上下文，不改变稳定前缀。
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .memory_types import MemorySearchResult


def scope_tags_from_entity_scopes(scopes: Iterable[str]) -> set[str]:
    """匹配实体及当前子会话的标签，保留频道和 user/group 的区别。"""
    from agent.messages import build_scope_id, parse_entity_scope

    tags: set[str] = set()
    for scope in scopes:
        kind, adapter, identity, session = parse_entity_scope(scope)
        if kind:
            subject = f"{kind}:{build_scope_id(adapter, identity)}"
            tags.add(subject)
            if session:
                tags.add(f"{subject}#{session}")
    return tags


def boost_scope_matches(results: list[MemorySearchResult], tags: set[str], *, boost: float = 1.15) -> list[MemorySearchResult]:
    """按当前涉及对象加权一次，保留其他来源及候选的原始评分。"""
    if not tags:
        return results
    boosted = [
        hit if tags.isdisjoint(hit.tags) else hit.model_copy(update={"score": hit.score * boost})
        for hit in results
    ]
    return sorted(boosted, key=lambda hit: hit.score, reverse=True)
