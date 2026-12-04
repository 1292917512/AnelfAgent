"""按便签当前修订核对原生引用，供已有心跳和治理议程消费。

模型通过治理工具看到待复核引用的路径、行号和理由。
每次索引维护只检查一小批，不调用模型。无异常时工具摘要为空。
检查只更新派生索引，运行中会话的上下文和缓存前缀不参与。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from typing import Any

from core.log import log

from .evidence_routes import compatible_subjects
from .evidence_terms import attribute_terms, named_terms
from .graph.verification import current_source
from .memory_types import MemorySearchResult
from .navigation import MemoryNavigation, verified_notes
from .note_references import Reference
from .store.topic_reviews import review_signature


async def _reason(nav: MemoryNavigation, ref: Reference) -> tuple[str, str]:
    key = ref.parts[0]
    if ref.kind == "tag" and key.startswith("skill:"):
        ref = Reference("skill", (key[6:],))
    if ref.kind == "memory":
        result = await nav.store.resolve(int(key), with_embedding=False)
        if result["status"] in ("missing", "archived", "tombstone", "merged"):
            return result["status"], ""
    elif ref.kind == "relation":
        edge = await nav.store.graph.get_relation(int(key))
        if edge is None:
            return "missing", ""
        if edge["sensitivity"] == "normal":
            if edge["archived"]:
                return "archived", edge["revision"]
            if edge["verification"] in ("disputed", "rejected"):
                return edge["verification"], edge["revision"]
            review = edge["metadata"].get("verification", {})
            if edge["source_memory_id"] and isinstance(review, dict) and (review.get("source_changed") or
                    (review.get("status") == "verified" and not current_source(edge))):
                return "source_changed", f"{edge['revision']}:{edge['source_version']}"
    elif ref.kind == "goal_step":
        if await nav.resolve(Reference("goal", (key,)), "") and not await nav.resolve(ref, ""):
            return "missing_step", ""
    elif ref.kind in ("note", "entity", "skill", "file"):
        target = await nav.resolve(ref, "")
        if target is None:
            return "unavailable", ""
        if target.get("file_state") in ("unavailable", "changed", "unverified"):
            return target["file_state"], str(target.get("revision", ""))
        if target.get("archived") or target.get("state") == "archived":
            return "archived", str(target.get("revision", ""))
    # 会话工作回执和受限领域的可见范围由读取方决定，心跳缺少该范围。
    return "", ""


async def _new_evidence(
    nav: MemoryNavigation, mid: int, pins: set[str], through: int | None,
) -> tuple[list[tuple[int, int]], int | None]:
    store = nav.store
    related = await store.references.related([mid], reverse=True, limit=4)
    peers = await store.graph.alternative_sources(mid)
    page_size = 8
    scoped = await store.references.topic_successors(mid, limit=page_size, through=through)
    ids = [i for i in dict.fromkeys((*related, *peers, *scoped)) if i > mid and f"mem:{i}" not in pins]
    facts = await store.references.public_facts({mid, *ids})
    original = facts.get(mid)
    found: list[tuple[int, int]] = []
    if original:
        anchor = MemorySearchResult.from_entry(original, 0)
        for other in ids:
            if entry := facts.get(other):
                hit = MemorySearchResult.from_entry(entry, 0)
                if hit.content_key() != anchor.content_key() and await compatible_subjects(store, anchor, hit):
                    found.append((other, entry.version))
        if not found and (names := named_terms(anchor.snippet)):
            terms = attribute_terms(anchor.snippet) - attribute_terms(" ".join(sorted(names)))
            hits = await store.search_fts(" ".join(sorted(names)), limit=5)
            matches = [e for e, _ in hits if e.id and e.id > mid and f"mem:{e.id}" not in pins
                       and e.metadata.get("sensitivity", "normal") == "normal"
                       and e.content.strip() != original.content.strip()
                       and names & named_terms(e.content) and terms & attribute_terms(e.content)
                       and await compatible_subjects(store, anchor, MemorySearchResult.from_entry(e, 0))]
            if len(matches) == 1 and (candidate_id := matches[0].id):
                if (await store.references.public_fact_versions({candidate_id})).get(candidate_id) == matches[0].version:
                    found.append((candidate_id, matches[0].version))
    return found, scoped[-1] - 1 if len(scoped) == page_size else None


def _signature(row: dict[str, Any], reason: str, version: str) -> str:
    return review_signature(row["path"], row["line"], row["target"], row["revision"], reason, version)


async def review_note_references(nav: MemoryNavigation, limit: int = 16) -> None:
    batch = await nav.store.references.review_batch(limit)
    if not batch:
        return
    verified = await asyncio.to_thread(verified_notes, nav.store.notes_root, batch)
    current = {row["cursor"] for row in verified}
    pinned = {int(row["target"][4:]) for row in verified if row["source_version"] and row["target"].startswith("mem:")}
    if pinned:
        await nav.store.references.sync_topic_scopes(pinned)
    versions = await nav.store.references.public_fact_versions(pinned) if pinned else {}
    updates: list[tuple[dict[str, Any], str | None, str]] = []
    for row in batch:
        ref = Reference.parse(row["target"])
        if row["cursor"] not in current:
            updates.append((row, None, ""))
            continue
        try:
            expected = row["source_version"]
            if expected == 0:
                reason, version = "unverified_conclusion", ""
            elif expected is not None and ref and ref.kind == "memory":
                actual = versions.get(int(ref.parts[0]))
                reason = "" if actual == expected else "conclusion_source_changed"
                version = str(actual or "")
                new: list[tuple[int, int]] = []
                if not reason:
                    new, row["next_through"] = await _new_evidence(
                        nav, int(ref.parts[0]), set(json.loads(row["line_pins"])), row["review_through"])
                if new:
                    reason = "new_topic_evidence"
                    options = {f"{actual}/{key}@{rev}": (key, rev) for key, rev in new}
                    signatures = {v: _signature(row, reason, v) for v in options}
                    exempt = await nav.store.references.review_exemptions(list(signatures.values()))
                    version = next((v for v, sig in signatures.items() if sig not in exempt), next(iter(options)))
                    row["candidate_id"], row["candidate_version"] = options[version]
                    if signatures[version] not in exempt:
                        # 再访当前候选所在的窗口；豁免后继续向前，新增条目不会挤走未决依据。
                        row["next_through"] = row["review_through"] or max(i for i, _ in new)
            else:
                reason, version = await _reason(nav, ref) if ref else ("", "")
        except (sqlite3.Error, OSError) as exc:
            log(f"原件暂不可核对：{type(exc).__name__}", "DEBUG", tag="记忆")
            updates.append((row, None, ""))
            continue
        signature = _signature(row, reason, version) if reason else ""
        updates.append((row, reason, signature))
    await nav.store.references.finish_review(updates)
