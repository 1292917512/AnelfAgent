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
    old = "> A note cites mem:4 and remains ordinary."
    assert mask_conclusions("memory/topics/old.md", old) == (old, ())
    sample = f"# Sample\n~~~md\n{MARKER} mem:4@v2 | example\n~~~\n"
    updated = replace_conclusion(sample, "# Sample", "Review mem:99 in prose.", "mem:4@v2")
    assert sample[9:] in updated
    assert [c.target for c in note_citations(updated, topic=True) if c.target.startswith("mem:")] == ["mem:4"]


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
            previews = {p["reference"]: p["resource"] for p in data["linked_sources"]}
            assert previews[f"mem:{a}"]["version"] == 2 and previews[f"mem:{a}"]["excerpt"] == changed.content
            assert len(previews) == 2
        with pytest.raises(ValueError, match="保留原稿"):
            notes.write_note_snapshot(key, data["content"], expected_revision=data["revision"])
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
