from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent.judgment import ChoiceAnswer, JudgmentReport, JudgmentSource
from agent.memory import evidence_followup as followup
from agent.memory.memory_types import MemoryEntry, MemorySearchResult, MemoryType
from agent.memory.recall_format import format_recall_line


async def _add(store, content, *, tags=(), sensitivity="normal", memory_type=MemoryType.SEMANTIC, day=None):
    metadata = {"sensitivity": sensitivity}
    if day:
        metadata["activity_date"] = day
    mid = await store.add(MemoryEntry(memory_type=memory_type, content=content, tags=list(tags),
                                      metadata=metadata))
    entry = await store.get(mid)
    assert entry is not None
    return MemorySearchResult.from_entry(entry, .8)


def _select(monkeypatch, term):
    async def judge(state, questions, *, native_only, timeout):
        assert native_only and 0 < timeout <= 1
        options = questions["target"].criteria
        key = next(key for key, value in options.items() if str(value).endswith(" · " + term))
        answer = ChoiceAnswer(choice=key, probabilities={k: float(k == key) for k in options}, confidence=1)
        return JudgmentReport(source=JudgmentSource.TYPESAFE, answers={"target": answer})
    mock = AsyncMock(side_effect=judge)
    monkeypatch.setattr(followup, "get_judgment_engine", lambda: SimpleNamespace(judge=mock))
    return mock


async def _run(store, pool, base):
    return await followup.follow_evidence(store, "Why did checkout fail?", "user_webui:visitor", pool, base,
                                          limit=5, deadline=asyncio.get_running_loop().time() + 5)


@pytest.mark.asyncio
async def test_lookup_corresponds_to_the_source_and_preserves_other_candidates(store, monkeypatch):
    anchor = await _add(store, "Checkout failed because its TLS certificate expired.", tags=["project:checkout"], day="2024-05-03")
    unrelated = await _add(store, "The identity provider certificate is invalid.")
    support = await _add(store, "The TLS certificate expired after the renewal job was disabled.", day="2024-10-28")
    a = await _add(store, "A checkout page redesign was proposed.")
    b = await _add(store, "A team meeting was scheduled.")
    secret = await _add(store, "never-disclose-this", sensitivity="secret")
    pin = await _add(store, "Pinned instruction", memory_type=MemoryType.PERMANENT)
    graph = MemorySearchResult(id="graph:2", source="cognee_graph", snippet="Graph synthesis", score=.6)
    base = [graph, pin, a, b, secret]
    snapshot = [item.model_dump() for item in base]
    judge = _select(monkeypatch, "certificate")
    search = AsyncMock(wraps=store.search_fts)
    monkeypatch.setattr(store, "search_fts", search)

    result = await _run(store, [a, b, secret, pin, graph, anchor], base)
    assert [r.id for r in result] == [graph.id, pin.id, anchor.id, support.id, secret.id]
    assert unrelated.id not in {r.id for r in result}
    line = await format_recall_line(None, result[3])
    assert all(part in line for part in ("沿 " + anchor.id, "2024-05-03", "2024-10-28", "待独立印证"))
    from agent.memory.memory_retriever import MemoryRetriever
    render = MemoryRetriever(store, None)._format_unified_results
    chain = f"原文回查链 {anchor.id} → {support.id}"
    assert chain in " ".join(m["content"] for m in await render(result))
    assert chain not in " ".join(m["content"] for m in await render([result[3]]))
    assert [r.model_dump() for r in base] == snapshot
    state = str(judge.await_args.args)
    assert all(s not in state for s in ("never-disclose-this", "Pinned instruction", "Graph synthesis"))
    search.assert_awaited_once()
    assert "TLS" in search.await_args.args[0] and "certificate" in search.await_args.args[0]
    stored = await store.get(int(support.id.removeprefix("mem:")))
    assert stored.version == support.version and stored.access_count == 0 and "via_memory" not in stored.metadata


@pytest.mark.asyncio
async def test_shared_name_keeps_canonical_people_and_independent_channels(store, monkeypatch):
    anchor = await _add(store, "我姐姐 Hana 在京都任教。", tags=["user:qq:a#thread", "group:qq:g"])
    same = await _add(store, "Hana 在另一个频道说她领养了 Mochi。", tags=["user:webui:alias"])
    await _add(store, "Hana 养了叫 Rex 的小狗。", tags=["user:qq:b", "group:qq:g"])
    await _add(store, "Hana 的私事与其他角色有关。", tags=["user:qq:a"], sensitivity="private")
    await _add(store, "Hana 需要保留的固定纪律。", memory_type=MemoryType.PERMANENT)
    base = [anchor, await _add(store, "海边的活动安排。")]
    async def canonical(kind, name):
        return ("user", "qq:a") if name == "webui:alias" else None
    store.graph.set_alias_resolver(canonical)
    _select(monkeypatch, "Hana")
    found = await _run(store, base, base)
    assert found[0] is anchor and found[1].id == same.id
    assert found[1].tags == ["user:webui:alias"]
    await _add(store, "Hana 在另一次活动提到了 Luma。", tags=["user:qq:a"])
    assert await _run(store, base, base) is base


async def test_existing_pair_precedes_distractors_without_displacing_protected_slots(store, monkeypatch):
    anchor = await _add(store, "A transfer failed at the cobalt lock.")
    support = await _add(store, "The cobalt lock lost power during the relay replacement.")
    first = await _add(store, "The transfer meeting is on Friday.")
    other = await _add(store, "A transfer was proposed for the next quarter.")
    graph = MemorySearchResult(id="graph:1", source="cognee_graph", snippet="Independent graph", score=.9)
    base = [first, graph, anchor, other, support]
    choice = _select(monkeypatch, "cobalt")
    result = await _run(store, [first, anchor, other], base)
    assert [h.id for h in result] == [anchor.id, graph.id, support.id, first.id, other.id]
    assert result[2].provenance["via_memory"] == anchor.id and not support.provenance.get("via_memory")
    choice.assert_awaited_once()


@pytest.mark.parametrize("changed", ["source", "support"])
async def test_revision_changed_while_seeking_evidence_is_not_admitted(store, monkeypatch, changed):
    anchor = await _add(store, "Anelf met Hana in Kyoto.")
    support = await _add(store, "Hana adopted Mochi.")
    base = [await _add(store, "First ordinary result."), await _add(store, "Second ordinary result.")]
    _select(monkeypatch, "Hana")
    resolve = store.resolve_memory_references
    async def update_then_resolve(pair):
        if [item.id for item in pair] != [anchor.id, support.id]:
            return await resolve(pair)
        stale = anchor if changed == "source" else support
        entry = await store.get(int(stale.id.removeprefix("mem:")))
        entry.metadata["sensitivity"] = "private"
        assert await store.update(entry, expected_version=entry.version)
        return await resolve(pair)
    monkeypatch.setattr(store, "resolve_memory_references", update_then_resolve)
    delivered = [base[0], anchor]
    result = await _run(store, [*base, anchor], delivered)
    assert result == ([base[0]] if changed == "source" else delivered)


async def test_archived_candidate_is_removed_before_native_judgment(store, monkeypatch):
    archived = await _add(store, "Archived detail about Zurich.")
    anchor = await _add(store, "Anelf met Hana in Kyoto.")
    support = await _add(store, "Hana adopted Mochi.")
    other = await _add(store, "An independent record.")
    assert await store.archive_memory(int(archived.id.removeprefix("mem:")), expected_version=archived.version)
    judge = _select(monkeypatch, "Hana")

    base = [archived, anchor, other]
    result = await _run(store, base, base)
    assert [item.id for item in result] == [anchor.id, support.id]
    assert "Zurich" not in str(judge.await_args.args)


@pytest.mark.parametrize("reason", ["unavailable", "partial", "invalid", "abstain", "ambiguous"])
async def test_optional_judgment_leaves_original_order_and_skips_search(store, monkeypatch, reason):
    base = [await _add(store, "The first source mentions Hana."), await _add(store, "An independent record.")]
    async def judge(state, questions, *, native_only, timeout):
        assert native_only
        if reason == "unavailable":
            raise ConnectionError()
        options = questions["target"].criteria
        key = "done" if reason == "abstain" else next(k for k in options if k != "done")
        probabilities = {k: float(k == key) for k in options}
        if reason == "invalid":
            probabilities = {key: 1.0}
        if reason == "ambiguous":
            probabilities = {k: 1 / len(options) for k in options}
        return JudgmentReport(source=JudgmentSource.TYPESAFE, answers={} if reason == "partial" else {
            "target": ChoiceAnswer(choice=key, probabilities=probabilities, confidence=1)})
    monkeypatch.setattr(followup, "get_judgment_engine", lambda: SimpleNamespace(judge=judge))
    search = AsyncMock()
    monkeypatch.setattr(store, "search_fts", search)
    assert await _run(store, base, base) is base
    search.assert_not_awaited()


async def test_explicit_note_and_exhausted_budget_skip_judgment_and_cancellation_propagates(store, monkeypatch):
    base = [await _add(store, "Check the Hana record."), await _add(store, "Original evidence.")]
    started = asyncio.Event()
    async def stalled(*args, **kwargs):
        started.set()
        await asyncio.Future()
    monkeypatch.setattr(followup, "_choose", stalled)
    note = MemorySearchResult(id="c1", source="file", snippet="mem:1", score=1, note_references=(1,))
    with_note = [*base, note]
    assert await _run(store, base, with_note) is with_note
    now = asyncio.get_running_loop().time()
    assert await followup.follow_evidence(store, "q", "", base, base, limit=5, deadline=now) is base
    assert not started.is_set()
    timeout_at = asyncio.timeout_at
    guard = None
    def capture(end):
        nonlocal guard
        guard = timeout_at(end)
        return guard
    monkeypatch.setattr(asyncio, "timeout_at", capture)
    task = asyncio.create_task(_run(store, base, base))
    await asyncio.wait_for(started.wait(), 5)
    assert guard is not None
    guard.reschedule(asyncio.get_running_loop().time())
    assert await task is base
    started.clear()
    task = asyncio.create_task(_run(store, base, base))
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
