"""从显式编号、小节和已核验关系提取两份可独立回读的原件。

模型看到原件标识和查阅路径。最多补一份支持材料，占用已有召回名额。
所有工作都是有界原生读取，路径只在本轮动态上下文展示。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .evidence_sources import ordinary_source
from .evidence_terms import graph_answers_question
from .graph.verification import current_source
from .memory_types import MemorySearchResult
from .navigation import active_memory, citations
from .note_references import Reference
from .recall_policy import reference_note_dirs
from .store.tokenizer import tokenize_for_query

if TYPE_CHECKING:
    from .memory_store import MemoryStore


@dataclass(frozen=True, slots=True)
class EvidenceRoute:
    note: dict[str, Any] | None = None
    edges: tuple[tuple[int, str, str], ...] = ()

    async def verify(self, store: MemoryStore) -> dict[str, Any] | None:
        provenance: dict[str, Any] = {}
        if self.note:
            n = self.note
            rows = await citations(store, [], path=n["path"], section=n["section"], excluded=reference_note_dirs(), limit=6, evidence_only=True)
            if not any(row["revision"] == n["revision"] and row["target"] == n["target"] for row in rows):
                return None
            provenance["via_note"] = f"{n['path']}:{n['section']}"
        for edge_id, revision, _ in self.edges:
            edge = await store.graph.get_relation(edge_id, active_nodes=True)
            if not edge or not current_source(edge) or edge["revision"] != revision:
                return None
        if self.edges:
            provenance["via_relations"] = [Reference("relation", (str(i),)).key for i, _, _ in self.edges]
            provenance["via_predicates"] = [predicate[:80] for _, _, predicate in self.edges]
        return provenance


async def compatible_subjects(store: MemoryStore, anchor: MemorySearchResult, hit: MemorySearchResult) -> bool:
    left_tags = {tag.replace("environment:", "env:", 1) if tag.startswith("environment:") else tag for tag in anchor.tags}
    right_tags = {tag.replace("environment:", "env:", 1) if tag.startswith("environment:") else tag for tag in hit.tags}
    for prefix in ("user:", "group:", "project:", "env:", "incident:"):
        left = {tag for tag in left_tags if tag.startswith(prefix)}
        right = {tag for tag in right_tags if tag.startswith(prefix)}
        if not left or not right or left & right:
            continue
        if prefix == "project:" and any(a.startswith(b + "/") or b.startswith(a + "/") for a in left for b in right):
            continue
        if prefix not in ("user:", "group:"):
            return False
        a = {await store.graph.normalize_entity_key(key) for key in left}
        b = {await store.graph.normalize_entity_key(key) for key in right}
        if a.isdisjoint(b):
            return False
    return True


async def _routes(store: MemoryStore, mid: int, ids: list[int]) -> dict[int, EvidenceRoute]:
    routes: dict[int, EvidenceRoute] = {}
    for reverse in (False, True):
        targets = await store.references.related(ids if reverse else [mid], reverse=reverse, limit=5)
        if len(targets) <= 4:
            routes.update((target, EvidenceRoute()) for target in targets)
    notes = await citations(store, [f"mem:{i}" for i in ids], excluded=reference_note_dirs(), limit=4)
    for note in notes[:2]:
        if note.get("source_version") is not None:
            continue
        section = await store.references.citations([], path=note["path"], section=note["section"], limit=6, evidence_only=True)
        if len(section) > 5:
            continue
        for link in section:
            ref = Reference.parse(link["target"])
            if not ref or link["revision"] != note["revision"]:
                continue
            if ref.kind == "memory":
                routes.setdefault(int(ref.parts[0]), EvidenceRoute(link))
            elif ref.kind == "relation":
                edge = await store.graph.get_relation(int(ref.parts[0]), active_nodes=True)
                if edge and current_source(edge):
                    routes.setdefault(edge["source_memory_id"], EvidenceRoute(link, ((edge["id"], edge["revision"], edge["predicate"]),)))
    for anchor, other in await store.graph.source_chains(mid):
        path = tuple((edge["id"], edge["revision"], edge["predicate"]) for edge in (anchor, other))
        routes.setdefault(other["source_memory_id"], EvidenceRoute(edges=path))
    return routes


async def explicit_pair(store: MemoryStore, query: str, seeds: list[MemorySearchResult],
                        present: set[str]) -> tuple[MemorySearchResult, MemorySearchResult, EvidenceRoute] | None:
    """选出唯一最相关的当前原件。超出排查预算或候选并列时保留原有召回。"""
    words = {w.casefold() for w in tokenize_for_query(query) if len(w) > 1}
    checked = 0
    for anchor in seeds[:4]:
        mid = int(anchor.id[4:])
        ids = await store.references.origins([mid])
        ranked = []
        routes = await _routes(store, mid, ids)
        if len(routes) > 8:
            continue
        for other, path in routes.items():
            if other in ids or f"mem:{other}" in present:
                continue
            if checked >= 24:
                return None
            checked += 1
            entry = await active_memory(store, other, "")
            if entry is None or not entry.id or entry.importance <= 0:
                continue
            hit = MemorySearchResult.from_entry(entry, anchor.score)
            if (hit.id in present or not ordinary_source(hit) or hit.content_key() == anchor.content_key()
                    or not await compatible_subjects(store, anchor, hit)):
                continue
            if path.edges and not graph_answers_question(query, anchor.snippet, hit.snippet, tuple(p for _, _, p in path.edges)):
                continue
            terms = {w.casefold() for w in tokenize_for_query(hit.snippet)}
            ranked.append((len(words & terms), hit, path))
        ranked.sort(key=lambda item: item[0], reverse=True)
        if ranked and (len(ranked) == 1 or ranked[0][0] > ranked[1][0]):
            _, hit, path = ranked[0]
            return anchor, hit, path
    return None
