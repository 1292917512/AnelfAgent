from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from agent.judgment import ChoiceAnswer, JudgmentReport, JudgmentSource
from agent.memory import evidence_followup as followup
from agent.memory import evidence_sources as sources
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
    monkeypatch.setattr(sources, "get_judgment_engine", lambda: SimpleNamespace(judge=mock))
    return mock


async def test_named_join_respects_both_ends_and_declines_a_second_employer(store, monkeypatch):
    query = "Where is Hana Rivera's employer headquartered?"
    anchor = await _add(store, "Hana Rivera works for North Quay.")
    other = await _add(store, "North Quay has its headquarters in Delft.")
    decoy = await _add(store, "South Quay has its headquarters in York.")
    spare = await _add(store, "An unconnected diary.")
    base = [anchor, decoy, spare]
    judge = AsyncMock()
    monkeypatch.setattr(sources, "get_judgment_engine", judge)
    async def lookup(pool):
        return await followup.follow_evidence(store, query, "", pool, base, limit=3,
                                              deadline=asyncio.get_running_loop().time() + 2, mode="local")
    assert [h.id for h in await lookup([*base, other])] == [anchor.id, decoy.id, other.id]
    assert await followup.follow_evidence(store, query, "", [*base, other], base, limit=3,
                                          deadline=asyncio.get_running_loop().time() + 2, mode="links") is base
    competitor = await _add(store, "Hana Rivera also worked for South Quay.")
    assert await lookup([*base, other, competitor]) == base
    judge.assert_not_called()


async def test_local_cause_requires_an_asserted_anchor_and_distinct_supported_origin(store):
    seed = await _add(store, "Relay stopped because of a broken phase sensor.", tags=["env:live"])
    cause = await _add(store, "The phase sensor was broken during calibration.", tags=["env:live"])
    await _add(store, "A broken phase sensor was simulated.", tags=["env:test"])
    other = await _add(store, "The relay housing was repainted.")
    spare = await _add(store, "The metering panel was inspected.")
    async def read(anchor):
        entries = [anchor, other, spare]
        return await followup.follow_evidence(store, "Why did the relay stop?", "", entries, entries,
                                              limit=3, deadline=asyncio.get_running_loop().time() + 2, mode="local")
    assert [h.id for h in await read(seed)] == [seed.id, other.id, cause.id]
    denied = await _add(store, "Relay was not stopped because of a broken phase sensor.")
    assert [h.id for h in await read(denied)] == [denied.id, other.id, spare.id]
    query = "Why did the signal relay stop?"
    control = await _add(store, "The signal relay stopped due to a broken phase sensor.")
    decoy = await _add(store, "The signal light stopped due to a loose lamp.")
    assert followup._cause_clue(query, [control, decoy]).source.id == control.id
    rival = await _add(store, "The signal relay stopped due to a loose coupling.")
    assert followup._cause_clue(query, [control, rival]) is None


async def _run(store, pool, base):
    return await followup.follow_evidence(store, "Why did checkout fail?", "user_webui:visitor", pool, base,
                                          limit=5, deadline=asyncio.get_running_loop().time() + 5)


def test_only_undated_cause_questions_can_follow_a_temporal_plan():
    assert followup.undated_followup_question("Why did the signal fail?")
    assert followup.undated_followup_question("水泵停转的原因是什么？")
    for question in ("为什么上周停转？", "Why was it stopped on May 3?", "Which plan was active?", "为何上次停机？"):
        assert not followup.undated_followup_question(question)


def test_causal_paths_require_asserted_evidence_for_the_question():
    from agent.memory.evidence_terms import graph_answers_question

    query, anchor = "Why was Ada promoted?", "Ada was promoted."
    neutral = ("works_for", "located_in")
    assert not graph_answers_question(query, anchor, "Ada travelled because she was curious.", neutral)
    assert not graph_answers_question(query, anchor, "Ada was not promoted because of travel.", neutral)
    assert not graph_answers_question(query, anchor, "A review took place.", ("not_caused_by", "independent_of"))
    assert graph_answers_question(query, anchor, "Ada was promoted because she led the review.", neutral)


async def test_topic_examples_offer_recorded_events_and_respect_reviewed_results(store):
    other = await _add(store, "A timetable for the pier.")
    vague = await _add(store, "Ferry disruption could be caused by high tide.", day="2025-02-07")
    actual = await _add(store, "The crossing was suspended because of a flooded pier.", day="2025-02-03")
    secret = await _add(store, "The crossing was missed due to a private trip.", sensitivity="secret", day="2025-01-01")
    query = "crossing disruption due to flooding"
    base = [other, vague]
    sources = [secret, vague, actual]
    events = await followup._event_examples(store, query, sources, base, 2)
    assert [hit.id for hit in events] == [actual.id, other.id]
    assert events[0].provenance["lookup_support"] == "unconfirmed"
    assert await followup._event_examples(store, query, sources, events, 2) is events
    assert await followup._event_examples(store, "My crossing was cancelled due to flooding.", sources, base, 2) is base


async def test_role_uses_the_original_speaker_and_declines_competing_material(store):
    owner = "user_webui:visitor"
    query = "What was my supervisor's next assignment?"
    seed = await _add(store, "My supervisor Lia leads the survey.", tags=["user:webui:visitor"])
    report = await _add(store, "Lia will survey the western shore.")
    other = await _add(store, "My supervisor Pia leads the other team.", tags=["user:qq:different"])
    pair = await followup._role_pair(store, query, owner, [seed])
    assert pair and tuple(h.id for h in pair) == (seed.id, report.id)
    assert await followup._role_pair(store, query, owner, [other]) is None
    group_note = seed.model_copy(update={"tags": [], "provenance": {
        "origins": [{"kind": "agent_note", "scope": "group_qq:survey"}]}})
    assert await followup._role_pair(store, query, owner, [group_note]) is None
    quote = {"kind": "conversation_summary", "scope": owner, "quote": seed.snippet, "role": "assistant"}
    def attributed(**updates):
        return seed.model_copy(update={"provenance": {"origins": [{**quote, **updates}]}})
    assert await followup._role_pair(store, query, owner, [attributed()]) is None
    assert await followup._role_pair(store, query, owner, [
        attributed(scope="group_qq:survey", role="user", speaker_scope="user_qq:other")]) is None
    assert await followup._role_pair(store, query, owner, [
        attributed(scope="group_webui:survey", role="user", speaker_scope=owner)])
    await _add(store, "Lia collects orchids.")
    await store.graph.add_relation("person:lia", "member_of", "thing:team", source_memory_id=int(seed.id[4:]))
    filler = await _add(store, "Today's meeting agenda.")
    for mode in ("local", "judgment"):
        hits = await followup.follow_evidence(store, query, owner, [seed, filler], [seed, filler],
                                              limit=2, deadline=asyncio.get_running_loop().time() + 3, mode=mode)
        assert [h.id for h in hits] == [seed.id, report.id]
    await _add(store, "Lia will inspect the northern pier.")
    assert await followup._role_pair(store, query, owner, [seed]) is None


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
    # 固定在截止时间相减会向上舍入的时钟刻度，判断仍须遵守一秒上限。
    loop = asyncio.get_running_loop()
    with patch.object(loop, "time", return_value=511.7):
        result = await _run(store, [first, anchor, other], base)
    assert [h.id for h in result] == [anchor.id, graph.id, support.id, first.id, other.id]
    assert result[2].provenance["via_memory"] == anchor.id and not support.provenance.get("via_memory")
    choice.assert_awaited_once()


@pytest.mark.parametrize("step", ["followup", "review"])
async def test_preparation_exhausting_budget_never_dispatches_a_model(step, monkeypatch):
    hit = MemorySearchResult(id="mem:1", snippet="The cobalt lock failed.", score=.8)
    judge = AsyncMock(return_value=JudgmentReport(source=JudgmentSource.TYPESAFE, answers={}))
    loop = asyncio.get_running_loop()
    with patch.object(loop, "time", return_value=loop.time()) as clock:
        deadline = clock.return_value + 1

        def load_budget() -> int:
            clock.return_value = deadline
            return 8000

        monkeypatch.setattr(sources, "auto_input_budget", load_budget)
        monkeypatch.setattr(sources, "get_judgment_engine", lambda: SimpleNamespace(judge=judge))
        if step == "followup":
            assert await followup._choose("Why?", "", [hit], deadline) is None
        else:
            assert await sources._assess("Why?", "", {hit.id: hit}, deadline) == {}
    judge.assert_not_awaited()


async def test_judgment_receives_only_remaining_time_and_late_choice_is_ignored(monkeypatch):
    hit = MemorySearchResult(id="mem:1", snippet="The cobalt lock failed.", score=.8)
    choice = _select(monkeypatch, "cobalt")
    decide = choice.side_effect
    loop = asyncio.get_running_loop()
    with patch.object(loop, "time", return_value=loop.time()) as clock:
        deadline = clock.return_value + 1

        def load_budget() -> int:
            clock.return_value += .25
            return 8000

        async def late(*args, **kwargs):
            clock.return_value = deadline
            return await decide(*args, **kwargs)

        choice.side_effect = late
        monkeypatch.setattr(sources, "auto_input_budget", load_budget)
        assert await followup._choose("Why?", "", [hit], deadline) is None
    assert choice.await_args.kwargs["timeout"] == pytest.approx(.75)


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
    monkeypatch.setattr(sources, "get_judgment_engine", lambda: SimpleNamespace(judge=judge))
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
