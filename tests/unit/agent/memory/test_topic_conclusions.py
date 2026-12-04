import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent.memory import notes, tools
from agent.memory.memory_store import MemoryStore
from agent.memory.memory_sync import index_single_file
from agent.memory.memory_types import MemoryEntry, MemoryType
from agent.memory.navigation import MemoryNavigation
from agent.memory.note_navigation import recheck_note_hits
from agent.memory.note_references import Reference, note_citations
from agent.memory.ports import NavigationSources
from agent.memory.reference_review import review_note_references
from agent.memory.tag_query import TagQuery
from agent.memory.topic_conclusions import MARKER, mask_conclusions, parse_pins, replace_conclusion
from agent.messages import build_entity_scope


async def test_scope_index_resumes_after_restart_and_invalidates_retagged_sources(tmp_path):
    db_path = str(tmp_path / "scope.db")
    store = MemoryStore(db_path)
    tags = ["project:port", "topic:dock"]

    async def add(index):
        return await store.add(MemoryEntry(memory_type=MemoryType.SEMANTIC, content=f"Dock {index}", tags=list(tags)))

    try:
        ids = [await add(i) for i in range(8)]
        db = await store._get_db()
        assert not await db.execute_fetchall("SELECT mid FROM topic_scope_dirty")
        await store.references.sync_topic_scopes({ids[3]}, limit=2)
        assert await store.references.topic_successors(ids[3]) == ids[-1:-3:-1]
        changed = await store.get(ids[1])
        changed.tags = ["project:wharf", "topic:dock"]
        assert await store.update(changed, expected_version=changed.version)
        assert not await store.references.topic_successors(ids[1])
        await store.close()
        store = MemoryStore(db_path)
        for _ in range(4):
            await store.references.sync_topic_scopes({ids[0]}, limit=2)
        assert await store.references.topic_successors(ids[0], limit=8) == ids[:1:-1]
        assert not await store.references.topic_successors(ids[1])
    finally:
        await store.close()


@pytest.mark.parametrize("route", ["tags", "graph", "backlink", "named"])
async def test_new_independent_fact_is_an_attributed_review_not_a_rewrite(tmp_path, route):
    from agent.memory.topic_conclusions import read_topic_evidence

    root = tmp_path / "memory"
    path = root / "topics" / "office.md"
    key = "memory/topics/office.md"
    path.parent.mkdir(parents=True)
    store = MemoryStore(str(tmp_path / "library.db"), notes_root=root)
    nav = MemoryNavigation(store, AsyncMock(spec=NavigationSources))
    tags = ["project:falcon", "topic:office"] if route == "tags" else []

    async def add(text, extra_tags=(), **meta):
        return await store.add(MemoryEntry(memory_type=MemoryType.SEMANTIC, content=text,
                                           tags=[*tags, *extra_tags], metadata=meta))

    async def status():
        _, (claim,) = mask_conclusions(key, path.read_text("utf8"))
        return claim.evidence_status(await read_topic_evidence(store.references, [claim]))

    try:
        subject = "Falcon Harbor" if route == "named" else "Falcon"
        old = await add(f"{subject} had an office in Nantes.", ["env:live"])
        raw = replace_conclusion("# Office\n", "# Office", "Nantes office.", f"mem:{old}@v1")
        path.write_text(raw, encoding="utf8")
        await index_single_file(store, AsyncMock(), path, key)
        new = await add(f"{subject} moved its office to Lyon.", ["env:live"], **({"linked_to": [old]} if route == "backlink" else {}))
        await add("Office simulation.", ["env:test"])
        await add("Restricted office.", sensitivity="private")
        if route == "graph":
            edges = [await store.graph.add_relation("thing:falcon", "office", target, source_memory_id=mid)
                     for target, mid in (("thing:nantes", old), ("thing:lyon", new))]
            await review_note_references(nav)
            assert (await status())["can_reuse_conclusion"]
            for edge in edges:
                await store.graph.update_relation(edge["id"], verification="verified", verification_reason="checked",
                                                  expected_revision=edge["revision"])
        await review_note_references(nav)
        issue, = await store.references.issues()
        assert issue["review_reference"] == f"mem:{new}"
        result = await status()
        assert result["review_references"] == [f"mem:{new}"] and not result["can_reuse_conclusion"]
        ref = Reference("note", (key,))
        page = await nav.read(ref, "")
        assert "Nantes office." not in page["resource"]["excerpt"] and f"mem:{new}" in page["resource"]["excerpt"]
        assert next(row for row in page["citations"] if row["target"] == f"mem:{old}")["review_reference"] == f"mem:{new}"
        await review_note_references(nav)
        assert await store.references.issues() == [issue]
        await store.graph.set_exemption("note_reference", issue["exempt_signature"], "independent locations")
        assert not await store.references.issues() and (await status())["can_reuse_conclusion"]
        await store.graph.revoke_exemption("note_reference", issue["exempt_signature"])
        assert not (await status())["can_reuse_conclusion"]
        entry = await store.get(new)
        entry.metadata["sensitivity"] = "secret"
        assert await store.update(entry, expected_version=entry.version)
        assert (await status())["can_reuse_conclusion"] and not await store.references.issues()
        assert path.read_text("utf8") == raw
    finally:
        await store.close()


def test_section_editor_changes_only_the_named_line_and_rejects_ambiguous_proof():
    raw = "# Port\n## Berth\nManual log.\n### Report\nUntouched.\n## Other\nOther notes.\n"
    value = replace_conclusion(raw, "## Berth", "A single finding.", "mem:4@v2")
    assert replace_conclusion(value, "## Berth", "A single finding.", "mem:4@v2") == value
    assert replace_conclusion(value, "## Berth", "", "") == raw
    assert not parse_pins("mem:4@v2 mem:4@v3") and not parse_pins("mem:9223372036854775808@v2")
    with pytest.raises(ValueError):
        replace_conclusion(raw + "## Berth\n", "## Berth", "Finding", "mem:4@v2")
    with pytest.raises(ValueError):
        replace_conclusion(raw, "## Berth", "Finding", "mem:4@v2\nmem:5@v1")
    old = f"# History\n{MARKER} A handwritten finding cites mem:4.\n{MARKER} mem:5@v1 was read.\n"
    assert mask_conclusions("memory/topics/old.md", old) == (old, ())
    entered = replace_conclusion(old, "# History", "A current finding.", "mem:4@v2")
    assert replace_conclusion(entered, "# History", "", "") == old
    broken = f"{MARKER} mem:4@v2 mem:4@v3 | ambiguous"
    masked, (claim,) = mask_conclusions("memory/projects/port.md", broken)
    assert "ambiguous" not in masked and not claim.current({4: 3})
    sample = f"# Sample\n~~~md\n{MARKER} mem:4@v2 | example\n~~~\n"
    updated = replace_conclusion(sample, "# Sample", "Review mem:99 in prose.", "mem:4@v2")
    assert sample[9:] in updated
    assert [c.target for c in note_citations(updated, topic=True) if c.target.startswith("mem:")] == ["mem:4"]


@pytest.mark.parametrize("previous_schema", [False, True])
async def test_review_reaches_older_matching_environment_and_follows_the_claim_across_edits(tmp_path, previous_schema):
    root = tmp_path / "memory"
    path = root / "topics" / "dock.md"
    key = "memory/topics/dock.md"
    path.parent.mkdir(parents=True)
    db = str(tmp_path / "memory.db")
    store = MemoryStore(db, notes_root=root)

    async def add(text, env):
        return await store.add(MemoryEntry(memory_type=MemoryType.SEMANTIC, content=text,
                                           tags=["project:port", "topic:berth", f"env:{env}"]))

    async def view():
        return (await nav.read(Reference("note", (key,)), ""))["resource"]["excerpt"]

    try:
        anchor = await add("The office is in Nantes.", "prod")
        raw = replace_conclusion("# Office\n", "# Office", "Current office: Nantes.", f"mem:{anchor}@v1")
        path.write_text(raw, encoding="utf8")
        await index_single_file(store, AsyncMock(), path, key)
        moved = await add("The office moved to Lyon.", "prod")
        for i in range(18):
            await add(f"Office drill number {i}.", "test")
        nav = MemoryNavigation(store, AsyncMock(spec=NavigationSources))
        await review_note_references(nav)
        assert not await store.references.issues()
        await store.close()
        store = MemoryStore(db, notes_root=root)
        nav = MemoryNavigation(store, AsyncMock(spec=NavigationSources))
        for _ in range(2):
            await review_note_references(nav)
        issue, = await store.references.issues()
        assert issue["review_reference"] == f"mem:{moved}"
        if previous_schema:
            conn = await store._get_db()
            await conn.execute("DELETE FROM schema_meta WHERE key='topic_claim_identity'")
            await conn.execute("ALTER TABLE note_links DROP COLUMN claim_key")
            await conn.execute("ALTER TABLE note_links DROP COLUMN review_through")
            await conn.commit()
            await store.close()
            store = MemoryStore(db, notes_root=root)
            nav = MemoryNavigation(store, AsyncMock(spec=NavigationSources))
        path.write_text("# Intro\n\n" + raw, encoding="utf8")
        assert "Current office: Nantes." not in await view()
        await index_single_file(store, AsyncMock(), path, key)
        for _ in range(2):
            assert f"mem:{moved}" in await view() and "Current office: Nantes." not in await view()
            await review_note_references(nav)
        relocated, = await store.references.issues()
        assert relocated["line"] == issue["line"] + 2 and relocated["exempt_signature"] != issue["exempt_signature"]
        updated = replace_conclusion(raw, "# Office", "Current office: Lyon.", f"mem:{anchor}@v1 mem:{moved}@v1")
        path.write_text(updated, encoding="utf8")
        assert "Current office: Lyon." in await view()
        await index_single_file(store, AsyncMock(), path, key)
        assert not await store.references.issues()
    finally:
        await store.close()


@pytest.mark.parametrize("column_present", [False, True])
async def test_handwritten_conclusion_tag_recovers_its_ordinary_links_once(tmp_path, column_present):
    key = "memory/topics/log.md"
    path = tmp_path / key
    path.parent.mkdir(parents=True)
    text = f"# Log\n{MARKER} My handwritten finding cites mem:17.\n"
    path.write_text(text, encoding="utf8")
    db_path = str(tmp_path / "memory.db")
    embedder = AsyncMock()
    store = MemoryStore(db_path)
    try:
        await index_single_file(store, embedder, path, key)
        db = await store._get_db()
        await db.execute("DELETE FROM schema_meta WHERE key='versioned_topic_links'")
        if column_present:
            await db.execute("DELETE FROM note_links WHERE target='mem:17'")
            await db.execute("UPDATE note_links SET source_version=0 WHERE path=?", (key,))
        else:
            await db.execute("ALTER TABLE note_links DROP COLUMN source_version")
        await db.commit()
        await store.close()
        store = MemoryStore(db_path)
        assert (await store.get_file(key))["link_revision"] is None
        assert await index_single_file(store, embedder, path, key) == 0
        links = await store.references.citations([], path=key)
        assert {r["target"] for r in links} == {"mem:17", Reference("tag", ("type:conclusion",)).key}
        assert all("source_version" not in r for r in links)
        await store.close()
        store = MemoryStore(db_path)
        assert (await store.get_file(key))["link_revision"]
        assert path.read_text(encoding="utf8") == text and not embedder.mock_calls
    finally:
        await store.close()


async def test_live_topic_reads_upgrade_restart_and_heartbeat_share_current_evidence(tmp_path, monkeypatch):
    root = tmp_path / "memory"
    key = "memory/topics/harbor.md"
    path = root / "topics" / "harbor.md"
    nav_ref = Reference("note", (key,))
    db = tmp_path / "memory.db"
    monkeypatch.setattr(notes, "_memory_dir", root)
    monkeypatch.setattr(notes, "_schedule_file_resync", lambda *_: None)
    sources = AsyncMock(spec=NavigationSources)
    sources.backlinks.return_value = []
    store = MemoryStore(str(db), notes_root=root)
    try:
        async def add(text, sensitivity="normal"):
            return await store.add(MemoryEntry(memory_type=MemoryType.EPISODIC, content=text,
                                               metadata={"sensitivity": sensitivity}))
        a = await add("Harbor gate.")
        b = await add("The dock relay.")
        private = await add("Private detail.", "private")
        original = "# Harbor\n## Dock\n[project:quay] handwritten\n### Log\nretained\n## Radio\nuntouched\n"
        revision = notes.write_note_snapshot(key, original)
        port = SimpleNamespace(bound=True, get=lambda: tools.MemoryToolDeps(store, None, MemoryNavigation(store, sources)))
        monkeypatch.setattr(tools, "memory_tools_port", port)
        async def write(text, pins, rev, heading="## Dock"):
            return json.loads(await notes._tool_write_section(key, heading, text, evidence=pins, expected_revision=rev))
        first = await write("Harbor approval was amber.", f"mem:{a}@v1 mem:{b}@v1", revision)
        assert first["ok"] and first["changed"]
        assert "error" in await write("Overwrite.", f"mem:{a}@v1", revision)
        assert "error" in await write("Private summary.", f"mem:{private}@v1", first["revision"])
        second = await write("Radio finding.", f"mem:{b}@v1", first["revision"], "## Radio")
        assert second["ok"] and "### Log\nretained" in path.read_text(encoding="utf8")
        assert not (await write("Radio finding.", f"mem:{b}@v1", second["revision"], "## Radio"))["changed"]
        await index_single_file(store, AsyncMock(), path, key)
        await store.close()
        store = MemoryStore(str(db), notes_root=root)
        nav = MemoryNavigation(store, sources)
        clean = await nav.read(nav_ref, "", limit=16)
        assert "approval was amber" in clean["resource"]["excerpt"]
        assert all(r.get("source_state", "current") == "current" for r in clean["citations"])
        by_tag = await store.search_unified("quay", tag_query=TagQuery(all_of=("project:quay",)))
        auto = await store.search_unified("Harbor approval amber")
        visible = await recheck_note_hits(store, [*auto, *by_tag])
        assert any("approval was amber" in h.snippet for h in visible if h.source == "file")
        changed = await store.get(a)
        changed.content = "Harbor decision withdrawn."
        assert await store.update(changed, expected_version=changed.version)
        await review_note_references(nav)
        issues = await store.references.issues()
        assert [(i["target"], i["reason"]) for i in issues] == [(f"mem:{a}", "conclusion_source_changed")]
        stale = await nav.read(nav_ref, "", limit=16)
        assert "approval was amber" not in stale["resource"]["excerpt"] and "Radio finding" in stale["resource"]["excerpt"]
        assert next(r for r in stale["citations"] if r["target"] == f"mem:{a}")["source_state"] == "needs_review"
        assert all("approval was amber" not in h.snippet for h in await recheck_note_hits(store, visible))
        for read in (notes._tool_read_section(key, "## Dock"), notes._tool_read_memory_file(key, offset=3, limit=1),
                     notes._tool_read_memory_file(key.replace("/", "\\"))):
            data = json.loads(await read)
            assert "approval was amber" not in str(data) and data["conclusions"][0]["status"] == "needs_review"
            assert data["conclusions"][0]["can_reuse_conclusion"] is False
            previews = {p["reference"]: p["resource"] for p in data["linked_sources"]}
            assert previews[f"mem:{a}"]["version"] == 2 and previews[f"mem:{a}"]["excerpt"] == changed.content
            assert len(previews) == 2
        with pytest.raises(ValueError, match="保留原稿"):
            notes.write_note_snapshot(key, data["content"], expected_revision=data["revision"])
        history = json.loads(await tools.get_memory(a))
        event = next(row for row in history["audit"] if row["action"] == "update")
        assert (event["detail_version"], event["detail"], event["version_after"]) == (1, "Harbor gate.", 2)
        assert "error" in await write("Old evidence.", f"mem:{a}@v1", second["revision"])
        repaired = await write("Harbor decision withdrawn.", f"mem:{a}@v2", second["revision"])
        assert repaired["ok"]
        await index_single_file(store, AsyncMock(), path, key)
        await review_note_references(nav)
        assert not await store.references.issues()
        assert (await nav.read(nav_ref, ""))["resource"]["excerpt"].count("Harbor decision withdrawn.") == 1
        changed = await store.get(a)
        changed.metadata["sensitivity"] = "secret"
        changed.tags.append("user:qq:7")
        changed.content = "Private replacement."
        assert await store.update(changed, expected_version=changed.version)
        owner = build_entity_scope("user", "qq", "7")
        assert (await nav.resolve(Reference("memory", (str(a),)), owner))["excerpt"] == changed.content
        # 模拟查询公开版本后、读取原件前来源恰好转为受限。
        with monkeypatch.context() as timing:
            timing.setattr(store.references, "public_fact_versions", AsyncMock(return_value={a: 2, b: 1}))
            raced = await nav.read(nav_ref, owner, limit=16)
        edge = next(row for row in raced["citations"] if row["target"] == f"mem:{a}")
        assert edge["source_state"] == "needs_review" and "resource" not in edge
        assert "Harbor decision withdrawn." not in (await nav.read(nav_ref, ""))["resource"]["excerpt"]
        note_read = json.loads(await notes._tool_read_section(key, "## Dock"))
        assert "linked_sources" not in note_read
        restricted = note_read["conclusions"][0]
        assert restricted["evidence"] == [{"reference": f"mem:{a}", "recorded_version": 2,
                                            "status": "unavailable_for_public_conclusion"}]
        assert (await write("", "", repaired["revision"]))["ok"]
        assert path.read_text(encoding="utf8").count(MARKER) == 1
    finally:
        await store.close()
