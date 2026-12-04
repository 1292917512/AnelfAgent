"""Anelf 在便签、记忆及领域原件之间的只读导航。

模型看到显式引用的方向、原件行号和核验状态。
主动查询按页返回，自动追证只占有界的原文名额，不调用模型。
导航既不写长期事实，也不改变前缀、会话投递或已读水位。
"""

from __future__ import annotations

import asyncio
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from core.log import log

from .graph.verification import current_source
from .memory_types import MemoryEntry, MemorySearchResult
from .note_references import Reference, file_reference, has_domain_links, note_citations
from .note_snapshots import snapshot
from .provenance import visible_provenance
from .scope_tags import scope_tags_from_entity_scopes
from .topic_conclusions import read_topic_evidence

if TYPE_CHECKING:
    from .memory_store import MemoryStore
    from .ports import NavigationSources


def accessible(entry: MemoryEntry, scope: str) -> bool:
    sensitivity = entry.metadata.get("sensitivity", "normal")
    if sensitivity == "normal":
        return True
    subjects = {t for t in entry.tags if t.startswith("user:")} or set(entry.tags)
    return sensitivity in ("private", "secret") and bool(subjects.intersection(scope_tags_from_entity_scopes([scope])))


def verified_notes(root: Path | None, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    revisions = {}
    for path in dict.fromkeys(row["path"] for row in rows):
        found = snapshot(root, path)
        revisions[path] = found.revision if found else None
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
            found = await asyncio.to_thread(snapshot, self.store.notes_root, key)
            if found:
                excerpt = found.excerpt
                if found.conclusion:
                    evidence = await read_topic_evidence(self.store.references, found.conclusion.claims)
                    excerpt = found.conclusion.render(evidence)
                return {"path": key, "revision": found.revision, "excerpt": excerpt}
        elif ref.kind == "entity":
            node = await self.store.graph.get_node(key)
            if node:
                result = {k: node[k] for k in ("node_key", "label", "archived")}
                if with_links:
                    from agent.messages import build_entity_scope

                    result["tags"] = [node["node_key"]]
                    if key == "agent:self":
                        result["source_references"] = [Reference("profile", (key,)).key]
                    elif node["node_type"] == "thing" and (file := file_reference("workspace", key.partition(":")[2])):
                        result["source_references"] = [file.key]
                    elif node["node_type"] in ("user", "group"):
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
                resource.pop("dependencies", None)
            return resource
        return None

    async def follow_named_file(self, text: str, hits: list[MemorySearchResult]) -> list[MemorySearchResult]:
        """只补齐问题点名且命中小节确有引用的一份文件，仍占用原摘录名额。"""
        if "/" not in text:
            return hits
        for index, hit in enumerate(hits[:4]):
            if not hit.note_signature or not (section := hit.provenance.get("note_section_line")):
                continue
            rows = await self.store.references.citations([], path=hit.path, section=section, files_only=True, limit=5)
            named = []
            for row in rows:
                ref = Reference.parse(row["target"])
                if not ref or ref.kind != "file":
                    continue
                name = ("uploads/docs/" if ref.parts[0] == "uploads" else "") + ref.parts[1]
                if re.search(r"(?<![a-zA-Z0-9_./\\:-])(?:\./)?" + re.escape(name) + r"(?![a-zA-Z0-9_./-])", text):
                    named.append((row, ref))
            if len({ref.key for _, ref in named}) != 1:
                continue
            row, ref = named[0]
            if not await asyncio.to_thread(verified_notes, self.store.notes_root, [row]):
                continue
            file = await self.sources.read_cited_file(ref)
            if file and file.get("excerpt") and file["file_state"] in ("current", "matched"):
                evidence = {"reference": ref.key, "path": file["path"], "excerpt": file["excerpt"][:220], "line": row["line"]}
                enriched = hit.model_copy(update={"provenance": {**hit.provenance, "file_evidence": evidence}})
                return [*hits[:index], enriched, *hits[index + 1:]]
        return hits

    async def _public_fact(self, ref: Reference, version: int | None, *, with_links: bool = False) -> dict[str, Any] | None:
        """专题中只展开刚核准的同一公开原件；改属、跳转和并发修订均留待下次查阅。"""
        if version is None:
            return None
        fact = await self.resolve(ref, "", with_links=with_links)
        return fact if fact and fact["reference"] == ref.key and fact["version"] == version else None

    async def note_window(self, path: str, content: str, start: int, end: int, scope: str, *,
                          public_pins: dict[int, tuple[int, int]] | None = None) -> list[dict[str, Any]]:
        """只回读刚交付的 Markdown 窗口中的显式领域引用，最多两个不同原件。"""
        resources = []
        for mid, (line, version) in (public_pins or {}).items():
            ref = Reference("memory", (str(mid),))
            if fact := await self._public_fact(ref, version, with_links=True):
                fact["excerpt"] = fact["excerpt"][:200]
                resources.append({"reference": ref.key, "line": line, "resource": fact})
                if len(resources) == 2:
                    return resources
        if not has_domain_links(content):
            return resources
        shown = {r.target for r in await asyncio.to_thread(note_citations, content)}
        rows = await self.store.references.citations([], path=path, typed_window=(start, end), limit=8)
        verified = await asyncio.to_thread(verified_notes, self.store.notes_root, rows) if rows else []
        for row in verified:
            key = row["target"]
            if key not in shown:
                continue
            shown.remove(key)
            target = Reference.parse(key)
            if target and target.kind == "tag" and target.parts[0].startswith("skill:"):
                target = Reference("skill", (target.parts[0][6:],))
                key = target.key
            if not target:
                continue
            resource = (await self.sources.read_cited_file(target) if target.kind == "file"
                        else await self.resolve(target, scope, with_links=target.kind == "relation"))
            if resource and target.kind == "relation":
                keys = resource.pop("source_references", [])
                if keys and resource["verification"] == "verified" and not resource["archived"]:
                    msg = Reference.parse(keys[0])
                    if msg and (original := await self.sources.read(msg, scope)):
                        resource["original"] = {"reference": msg.key, **original}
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
        pins = {int(row["target"][4:]) for row in rows if row.get("source_version") and row["target"].startswith("mem:")}
        versions = await self.store.references.public_fact_versions(pins) if pins else {}
        reviews = await self.store.references.topic_reviews([(r["path"], r["line"], r["target"]) for r in rows if r.get("source_version")])
        edges = []
        for row in rows:
            expected = row.pop("source_version", None)
            if expected is not None:
                matched = expected > 0 and versions.get(int(row["target"][4:])) == expected
                row.update(source_version=expected, source_state="current" if matched else "needs_review")
                if matched and (candidate := reviews.get((row["path"], row["line"], row["target"]))):
                    row.update(source_state="new_evidence", review_reference=f"mem:{candidate}")
            if row["path"] != path:
                edges.append({**row, "direction": "incoming"})
            elif row["revision"] == note_revision and (target := Reference.parse(row["target"])):
                if target.kind == "file":
                    edges.append({**row, "direction": "outgoing"})
                elif expected and target.kind == "memory":
                    if fact := await self._public_fact(target, versions.get(int(target.parts[0]))):
                        edges.append({**row, "direction": "outgoing", "resource": fact})
                    else:
                        edges.append({**row, "direction": "outgoing", "source_state": "needs_review"})
                elif source := await self.resolve(target, scope):
                    edges.append({**row, "direction": "outgoing", "resource": source})
                elif expected is not None:
                    edges.append({**row, "direction": "outgoing"})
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

    async def _open_sources(self, keys: list[str], scope: str, *, defer_files: bool) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for key in keys:
            target = Reference.parse(key)
            if target is None or (target.kind == "work" and target.parts[0] != scope):
                continue
            if defer_files and target.kind == "file":
                result.append({"reference": key, "resource": None, "status": "referenced"})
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
        if deps := resource.get("dependencies"):
            resource["dependencies"] = window.take(deps[offset:])
        keys = [ref.key]
        mid = 0
        if ref.kind == "memory":
            mid = int(resource["reference"][4:])
            origins = await self.store.references.origins([mid])
            keys = [f"mem:{i}" for i in origins]
            result.update(await self._memory_links(mid, origins, scope, window))
        elif ref.kind in ("skill", "goal"):
            keys.append(Reference("tag", (f"{ref.kind}:{ref.parts[0]}",)).key)
        elif ref.kind == "file" and ref.location != ref.key:
            keys.append(ref.location)
        if ref.kind in ("file", "tag"):
            sections = await self.store.references.section_neighbors(ref, window.size + 1, offset)
            result["section_links"] = await asyncio.to_thread(verified_notes, self.store.notes_root, window.take(sections)) if sections else []
        result["citations"] = await self._citations(ref, keys, scope, window, resource.get("revision"))
        incoming = await self.sources.backlinks(keys, scope, offset, window.size + 1)
        result["cited_by"] = [key for key in window.take(incoming) if key != ref.key]
        if tags := resource.pop("tags", []):
            result["tags"] = [Reference("tag", (tag,)).key for tag in window.take(tags[offset:])]
        sources = list(dict.fromkeys(resource.pop("source_references", [])))
        if ref.kind == "tag":
            sources.extend(await self._tag_links(ref.parts[0], scope, window, result))
        if sources:
            result["sources"] = await self._open_sources(window.take(sources[offset:]), scope, defer_files=ref.kind != "entity")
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
