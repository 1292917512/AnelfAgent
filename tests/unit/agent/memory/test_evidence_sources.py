import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agent.judgment import ChoiceAnswer, JudgmentReport, JudgmentSource
from agent.memory import evidence_sources as sources
from agent.memory.memory_retriever import MemoryRetriever
from agent.memory.memory_store import MemoryStore
from agent.memory.memory_types import MemoryEntry, MemorySearchResult, MemoryType
from agent.memory.recall_format import interval_guide
from agent.memory.recall_policy import (
    RecallPolicy,
    apply_adaptive_recall,
    lookup_focus,
    recall_turn,
    set_turn_recall_policy,
)


def test_interval_guidance_is_limited_to_questions_about_frequency():
    guide = interval_guide("How often is the pressure gauge calibrated?")
    assert "动作的周期" in guide and interval_guide("压力表多久校验一次？") == guide
    assert interval_guide("我刚刚记下了压力表的读数。") == ""


async def _add(store: MemoryStore, text: str, *, tags: tuple[str, ...] = (),
               sensitivity: str = "normal") -> MemorySearchResult:
    mid = await store.add(MemoryEntry(memory_type=MemoryType.SEMANTIC, content=text, tags=list(tags),
                                      metadata={"sensitivity": sensitivity}, embedding=[1., .1]))
    entry = await store.get(mid)
    assert entry is not None
    return MemorySearchResult.from_entry(entry, .7)


async def test_evidence_candidates_reuse_filtered_search_without_changing_results(store, monkeypatch):
    match = await _add(store, "Earlier delivery attempt.", tags=("topic:alpha",))
    await _add(store, "Other parcel.", tags=("topic:beta",))
    monkeypatch.setattr("agent.memory.store.search.time_decay", lambda _timestamp, **kwargs: 1.)
    search = AsyncMock(wraps=store._search.search_vector)
    monkeypatch.setattr(store._search, "search_vector", search)
    args = dict(query="parcel", query_vec=[1., 0.], require_tags=["topic:alpha"], limit=1)
    expected = await store.search_unified(**args)
    search.reset_mock()
    candidates = []
    assert await store.search_unified(**args, evidence_candidates=candidates) == expected
    search.assert_awaited_once()
    assert [hit.id for hit in candidates] == [match.id]
    mid = await store.add(MemoryEntry(memory_type=MemoryType.SEMANTIC, content="The gallery opens fortnightly."))
    candidates.clear()
    await store.search_unified("fortnightly", evidence_candidates=candidates)
    assert [hit.id for hit in candidates] == [f"mem:{mid}"]
    search.assert_awaited_once()


async def test_strong_text_match_stays_visible_while_its_vector_is_pending(store, monkeypatch):
    monkeypatch.setattr("agent.memory.store.search.time_decay", lambda _, **kwargs: 1.)
    for index in range(18):
        await _add(store, f"Routine inspection of cabinet {index}.")
    mid = await store.add(MemoryEntry(memory_type=MemoryType.SEMANTIC, content="Kestrel watchdog lost power."))

    async def top():
        return [entry.id for entry, _ in await store.search_hybrid("Kestrel watchdog", [1., 0.], limit=5)]

    assert mid in await top()
    entry = await store.get(mid)
    assert await store.update(entry, new_embedding=[0., 1.], expected_version=entry.version)
    assert mid not in await top()


@pytest.mark.parametrize("outcome", ["direct", "related", "withdrawn", "override", "invalid", "offline"])
async def test_review_uses_current_attributed_evidence_and_keeps_the_original_budget(store, monkeypatch, outcome):
    first = await _add(store, "The west station checks tickets hourly.", tags=("user:qq:7",))
    second = await _add(store, "An unrelated memo.")
    extra = await _add(store, "The east station checks tickets weekly.", tags=("user:webui:8",))
    secret = await _add(store, "private sentinel", sensitivity="private")
    base = [first, second]
    scope = "user_webui:8"

    async def judge(state, questions, *, native_only, timeout):
        assert native_only and 0 < timeout <= 1
        assert "private sentinel" not in str(state) and "user:qq:7" in str(state) and "user:webui:8" in str(state)
        if outcome == "offline":
            raise OSError("offline")
        if outcome == "override":
            set_turn_recall_policy(RecallPolicy(level="fast"), scope)
        if outcome == "withdrawn":
            assert await store.archive_memory(int(extra.id[4:]), expected_version=extra.version)
        answers = {}
        for key, question in questions.items():
            choice = ("related" if outcome == "related" else "direct") if "east" in state["records"][key]["text"] else "none"
            scores = {k: float(k == choice) for k in question.criteria}
            answers[key] = ChoiceAnswer(choice=choice, probabilities=scores, confidence=1.)
        if outcome == "invalid":
            answers.popitem()
        return JudgmentReport(source=JudgmentSource.TYPESAFE, answers=answers)

    call = AsyncMock(side_effect=judge)
    monkeypatch.setattr(sources, "get_judgment_engine", lambda: SimpleNamespace(judge=call))
    async with recall_turn(scope):
        apply_adaptive_recall(scope, RecallPolicy(level="fast"), focus="attribute")
        assert lookup_focus("user_qq:7") is None
        deadlines = asyncio.get_running_loop().time()
        assert await sources.review_sources(store, "cadence?", scope, base, [extra], limit=2, deadline=deadlines) is base
        note = MemorySearchResult(id="c1", source="file", snippet="mem:1", score=1, note_references=(1,))
        linked = [first, note]
        assert await sources.review_sources(store, "cadence?", scope, linked, [extra], limit=2, deadline=None) is linked
        call.assert_not_awaited()
        result = await sources.review_sources(store, "cadence?", scope, base, [secret, extra], limit=2, deadline=None)
    call.assert_awaited_once()
    assert lookup_focus(scope) is None
    assert all("lookup_support" not in hit.provenance for hit in [*base, extra])
    if outcome in {"direct", "related"}:
        expected = [extra.id, first.id] if outcome == "direct" else [first.id, extra.id]
        assert [hit.id for hit in result] == expected
        assert next(hit for hit in result if hit.id == extra.id).provenance["lookup_support"] == outcome
        block = (await MemoryRetriever(store, None)._format_unified_results(result, scope=scope))[0]["content"]
        assert ("取值未知" in block or "该项未知" in block) == (outcome == "related")
    else:
        assert [hit.id for hit in result] == [first.id, second.id]
        assert all("lookup_support" not in hit.provenance for hit in result)


async def test_unconfirmed_pointer_remains_readable_without_consuming_the_evidence_ledger(store, monkeypatch):
    from agent.memory.probe import deep_probe_hub

    first = await _add(store, "An adjacent route.")
    clue = await _add(store, "A different action at the east station.", tags=("user:qq:7",))
    spare = await _add(store, "Unrelated parcel.")
    related = await _add(store, "The west station checks tickets weekly.")
    fresh = {hit.id: hit for hit in (first, clue, spare, related)}
    marked = sources._apply_review([first, clue, spare], fresh, {related.id: ("related", .95)}, "attribute", 3)
    assert [hit.id for hit in marked] == [first.id, clue.id, related.id]
    assert marked[1].provenance["lookup_support"] == "index"
    ledger = Mock()
    monkeypatch.setattr(deep_probe_hub, "prepare_base", ledger)
    render = MemoryRetriever(store, None)._format_unified_results
    text = (await render(marked))[0]["content"]
    pointer = f"get_memory(memory_id={clue.id[4:]})"
    assert pointer in text and "[uid:7]" in text and clue.snippet not in text
    assert clue.id not in [fact.result_id for fact in ledger.call_args.args[1]]
    assert (await store.get(int(clue.id[4:]))).content == clue.snippet
    text = (await render([*marked, clue]))[0]["content"]
    assert pointer not in text and text.count(clue.snippet) == 1
    assert clue.id in [fact.result_id for fact in ledger.call_args.args[1]]


async def test_direct_votes_win_ordinary_slots_and_ties_keep_original_order(store):
    a, b, c, d = [await _add(store, text) for text in ("side issue", "first source", "second source", "new source")]
    pin = MemorySearchResult(id="g", source="cognee_graph", snippet="graph", score=1)
    fresh = {h.id: h for h in (a, b, c, d)}
    votes = {a.id: ("related", .99), b.id: ("direct", .9), c.id: ("direct", .9), d.id: ("direct", .98)}
    ranked = sources._apply_review([a, pin, b, c], fresh, votes, "cue", 4)
    assert [h.id for h in ranked] == [d.id, pin.id, b.id, c.id]
    assert sources._apply_review([a], fresh, votes, "cue", 1)[0].id == d.id


async def test_attribute_review_keeps_visible_evidence_for_the_asked_identifier(store):
    exact = await _add(store, "Lot T7 held five components.")
    prior = await _add(store, "Lot T6 held nine components.")
    extra = await _add(store, "The components were ordered together.")
    fresh = {h.id: h for h in [exact, prior, extra]}
    result = sources._apply_review([prior, exact], fresh, {extra.id: ("related", .97)}, "attribute", 2,
                                   "How many components were in lot T7?")
    assert exact.id in {h.id for h in result}
    assert next(h for h in result if h.id == exact.id).provenance.get("lookup_support") != "index"
