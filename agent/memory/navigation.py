"""Anelf 在便签、记忆及领域原件之间的只读导航。

模型看到显式引用的方向、原件行号和核验状态。
主动查询按页返回，自动追证只占有界的原文名额，不调用模型。
导航既不写长期事实，也不改变前缀、会话投递或已读水位。
"""

from __future__ import annotations

import asyncio
import sqlite3
from dataclasses import dataclass
from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from core.log import log

from .graph.verification import current_source
from .memory_types import MemoryEntry
from .memory_utils import file_index_hash, is_indexable_file
from .note_references import Reference, note_citations
from .provenance import visible_provenance
from .scope_tags import scope_tags_from_entity_scopes

if TYPE_CHECKING:
    from .memory_store import MemoryStore
    from .ports import NavigationSources


def accessible(entry: MemoryEntry, scope: str) -> bool:
    sensitivity = entry.metadata.get("sensitivity", "normal")
    if sensitivity == "normal":
        return True
    subjects = {t for t in entry.tags if t.startswith("user:")} or set(entry.tags)
    return sensitivity in ("private", "secret") and bool(subjects.intersection(scope_tags_from_entity_scopes([scope])))


def _note_snapshot(root: Path | None, key: str) -> dict[str, str] | None:
    if root is None or not key.startswith("memory/"):
        return None
    rel = Path(key.removeprefix("memory/"))
    if rel.anchor or ".." in rel.parts:
        return None
    path = root / rel
    try:
        if not is_indexable_file(path, root):
            return None
        before = path.stat()
        with path.open(encoding="utf-8") as stream:
            first = stream.read(65536)
            revision = file_index_hash(chain((first,), iter(lambda: stream.read(65536), "")))
        after = path.stat()
        if (before.st_ino, before.st_mtime_ns, before.st_ctime_ns, before.st_size) != (
                after.st_ino, after.st_mtime_ns, after.st_ctime_ns, after.st_size):
            return None
        return {"path": key, "revision": revision, "excerpt": first[:500]}
    except (OSError, UnicodeError, ValueError, RuntimeError):
        return None


def verified_notes(root: Path | None, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    revisions = {}
    for path in dict.fromkeys(row["path"] for row in rows):
        snapshot = _note_snapshot(root, path)
        revisions[path] = snapshot["revision"] if snapshot else None
    return [row for row in rows if row["revision"] == revisions.get(row["path"])]


async def citations(store: MemoryStore, targets: list[str], *, path: str = "", section: int = 0,
                    excluded: tuple[str, ...] = (), limit: int = 24, offset: int = 0,
                    evidence_only: bool = False) -> list[dict[str, Any]]:
    rows = await store.references.citations(targets, path=path, section=section,
                                            excluded=excluded, limit=limit, offset=offset, evidence_only=evidence_only)
    return await asyncio.to_thread(verified_notes, store.notes_root, rows) if rows else []


async def active_memory(store: MemoryStore, mid: int, scope: str) -> MemoryEntry | None:
    resolution = await store.resolve(mid, with_embedding=False)
    entry = resolution.get("entry")
    if resolution["status"] != "active" or not isinstance(entry, MemoryEntry) or not accessible(entry, scope):
        return None
    return entry


async def memory_neighbors(store: MemoryStore, entry: MemoryEntry, scope: str, *, limit: int = 4,
                           excluded: tuple[str, ...] = ()) -> dict[str, Any]:
    """原记忆及其可解析的旧编号共用入边，候选在交付时服从各自当前状态。"""
    if not entry.id or not accessible(entry, scope):
        return {}
    try:
        return await _neighbors(store, entry.id, scope, limit, excluded)
    except (OSError, sqlite3.Error) as exc:
        log(f"记忆反查暂不可读：{type(exc).__name__}", "DEBUG", tag="记忆")
        return {}


async def _neighbors(store: MemoryStore, memory_id: int, scope: str, limit: int,
                     excluded: tuple[str, ...]) -> dict[str, Any]:
    origins = await store.references.origins([memory_id])
    rows = await citations(store, [f"mem:{mid}" for mid in origins], excluded=excluded, limit=limit * 2)
    notes = list({(row["path"], row["line"]): row for row in rows}.values())[:limit]
    links = []
    for mid in await store.references.related(origins, reverse=True, limit=limit * 2):
        other = await active_memory(store, mid, scope)
        if other is None or other.id != mid or other.id == memory_id or other.importance <= 0:
            continue
        links.append(f"mem:{mid}")
        if len(links) == limit:
            break
    return {"citing_notes": notes, "linked_from": links}


def _relation(edge: dict[str, Any]) -> dict[str, Any]:
    return {"reference": Reference("relation", (str(edge["id"]),)).key,
            "subject": Reference("entity", (edge["subject"]["node_key"],)).key, "predicate": edge["predicate"],
            "object": Reference("entity", (edge["object"]["node_key"],)).key, "verification": edge["verification"],
            "evidence": edge["evidence"][:500], "source_current": current_source(edge) if edge["source_memory_id"] else None,
            "archived": edge["archived"], "revision": edge["revision"],
            "source": f"mem:{edge['source_memory_id']}" if edge["source_memory_id"] else None}


_T = TypeVar("_T")


@dataclass(slots=True)
class _Page:
    offset: int
    size: int
    more: bool = False

    def take(self, rows: list[_T]) -> list[_T]:
        self.more |= len(rows) > self.size
        return rows[:self.size]


class MemoryNavigation:
    """把原生引用和注入的跨域读取接口组合成 AI 与 Web 共用的主动查阅入口。"""

    def __init__(self, store: MemoryStore, sources: NavigationSources) -> None:
        self.store = store
        self.sources = sources

    async def resolve(self, ref: Reference, scope: str, *, with_links: bool = False) -> dict[str, Any] | None:
        key = ref.parts[0]
        if ref.kind == "memory":
            entry = await active_memory(self.store, int(key), scope)
            if entry and entry.id:
                return {"reference": f"mem:{entry.id}", "version": entry.version, "excerpt": entry.content[:500],
                        "provenance": visible_provenance(entry.metadata), **({"tags": entry.tags} if with_links else {})}
        elif ref.kind == "tag":
            return {"label": key}
        elif ref.kind == "note":
            return await asyncio.to_thread(_note_snapshot, self.store.notes_root, key)
        elif ref.kind == "entity":
            node = await self.store.graph.get_node(key)
            if node:
                result = {k: node[k] for k in ("node_key", "label", "archived")}
                if with_links:
                    from agent.messages import build_entity_scope

                    result["tags"] = [node["node_key"]]
                    if node["node_type"] in ("user", "group"):
                        name = node["node_key"].split(":", 1)[1]
                        scope_id = build_entity_scope(node["node_type"], "", name)
                        result["source_references"] = [Reference("profile", (scope_id,)).key]
                return result
        elif ref.kind == "relation":
            edge = await self.store.graph.get_relation(int(key))
            if edge and edge["sensitivity"] == "normal":
                relation = _relation(edge)
                claims = edge["metadata"].get("evidence_sources")
                if with_links and isinstance(claims, list) and claims:
                    relation["source_references"] = await self.sources.relation_messages(claims)
                return relation
        else:
            resource = await self.sources.read(ref, scope)
            if resource is not None and not with_links:
                resource.pop("source_references", None)
            return resource
        return None

    async def note_window(self, path: str, content: str, start: int, end: int, scope: str) -> list[dict[str, Any]]:
        """只回读刚交付的 Markdown 窗口中的显式领域引用，最多两个不同原件。"""
        shown = {r.target for r in await asyncio.to_thread(note_citations, content)}
        rows = await self.store.references.citations([], path=path, typed_window=(start, end), limit=8)
        verified = await asyncio.to_thread(verified_notes, self.store.notes_root, rows) if rows else []
        resources = []
        for row in verified:
            key = row["target"]
            if key not in shown:
                continue
            shown.remove(key)
            target = Reference.parse(key)
            if target and target.kind == "tag" and target.parts[0].startswith("skill:"):
                target = Reference("skill", (target.parts[0][6:],))
                key = target.key
            resource = await self.resolve(target, scope) if target else None
            if resource is not None:
                resources.append({"reference": key, "line": row["line"], "resource": resource})
                if len(resources) == 2:
                    break
        return resources

    async def _tag_links(self, tag: str, scope: str, window: _Page, result: dict[str, Any]) -> list[str]:
        kind, _, value = tag.partition(":")
        refs = [Reference(kind, (value,)).key] if kind in ("skill", "goal") and value else []
        if kind.isidentifier() and kind.isascii() and value:
            try:
                node = await self.store.graph.get_node(tag)
            except ValueError:
                node = None
            if node and not node["archived"]:
                refs.append(Reference("entity", (node["node_key"],)).key)
        members = await self.store.references.tag_members(tag, scope_tags_from_entity_scopes([scope]), window.size + 1, window.offset)
        visible = []
        for mid in window.take(members):
            entry = await active_memory(self.store, mid, scope)
            if entry and entry.id == mid and tag in entry.tags:
                visible.append(f"mem:{mid}")
        result["members"] = visible
        return refs

    async def _citations(self, ref: Reference, keys: list[str], scope: str, window: _Page,
                         note_revision: str | None) -> list[dict[str, Any]]:
        path = ref.parts[0] if ref.kind == "note" else ""
        raw = await self.store.references.citations(keys, path=path, limit=window.size + 1, offset=window.offset)
        rows = await asyncio.to_thread(verified_notes, self.store.notes_root, window.take(raw)) if raw else []
        edges = []
        for row in rows:
            if row["path"] != path:
                edges.append({**row, "direction": "incoming"})
            elif (row["revision"] == note_revision and (target := Reference.parse(row["target"]))
                  and (source := await self.resolve(target, scope))):
                edges.append({**row, "direction": "outgoing", "resource": source})
        return edges

    async def _memory_links(self, mid: int, origins: list[int], scope: str, window: _Page) -> dict[str, Any]:
        result: dict[str, Any] = {}
        mapping = await self.store.get_cognee_mapping(mid)
        if mapping:
            result["projection"] = {key: mapping[key] for key in ("dataset_name", "data_id", "synced_ns", "content_hash")}
        for reverse, name in ((False, "linked_to"), (True, "linked_from")):
            targets = await self.store.references.related(origins if reverse else [mid], reverse=reverse,
                                                          limit=window.size + 1, offset=window.offset)
            visible = []
            for target_id in window.take(targets):
                entry = await active_memory(self.store, target_id, scope)
                if entry and entry.importance > 0 and entry.id != mid and (not reverse or target_id == entry.id):
                    visible.append(f"mem:{entry.id}")
            result[name] = list(dict.fromkeys(visible))
        return result

    async def _open_sources(self, keys: list[str], scope: str) -> list[dict[str, Any]]:
        result = []
        for key in keys:
            target = Reference.parse(key)
            if target is None or (target.kind == "work" and target.parts[0] != scope):
                continue
            found = await self.resolve(target, scope)
            if found or target.kind == "work":
                result.append({"reference": key, "resource": found, "status": "available" if found else "unavailable"})
        return result

    async def read(self, ref: Reference, scope: str, *, offset: int = 0, limit: int = 8) -> dict[str, Any]:
        window = _Page(offset, max(1, min(limit, 16)))
        resource = await self.resolve(ref, scope, with_links=True)
        if resource is None:
            return {"status": "unavailable"}
        result: dict[str, Any] = {"status": "available", "reference": ref.key, "resource": resource}
        keys = [ref.key]
        mid = 0
        if ref.kind == "memory":
            mid = int(resource["reference"][4:])
            origins = await self.store.references.origins([mid])
            keys = [f"mem:{i}" for i in origins]
            result.update(await self._memory_links(mid, origins, scope, window))
        elif ref.kind == "skill":
            keys.append(Reference("tag", (f"skill:{ref.parts[0]}",)).key)
        result["citations"] = await self._citations(ref, keys, scope, window, resource.get("revision"))
        incoming = await self.sources.backlinks(keys, scope, offset, window.size + 1)
        result["cited_by"] = [key for key in window.take(incoming) if key != ref.key]
        if tags := resource.pop("tags", []):
            result["tags"] = [Reference("tag", (tag,)).key for tag in window.take(tags[offset:])]
        sources = list(dict.fromkeys(resource.pop("source_references", [])))
        if ref.kind == "tag":
            sources.extend(await self._tag_links(ref.parts[0], scope, window, result))
        if sources:
            result["sources"] = await self._open_sources(window.take(sources[offset:]), scope)
        if ref.kind in ("entity", "memory"):
            relations = await self.store.graph.navigation_relations(memory_id=mid, node_key=ref.parts[0] if not mid else "",
                                                                   limit=window.size + 1, offset=offset)
            result["relations"] = [_relation(edge) for edge in window.take(relations)]
        pending = False
        if ref.kind == "note":
            file = await self.store.get_file(ref.parts[0])
            pending = not file or file.get("link_revision") != resource["revision"]
        result.update(coverage="partial" if pending or await self.store.references.pending() else "indexed",
                      next_offset=offset + window.size if window.more else None)
        return result
