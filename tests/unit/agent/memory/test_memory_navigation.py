"""真实便签、原生 SQLite 与领域修订之间的导航契约。"""

import asyncio
from unittest.mock import AsyncMock

import pytest

from agent.memory.evidence_followup import follow_evidence
from agent.memory.memory_store import MemoryStore
from agent.memory.memory_sync import index_single_file
from agent.memory.memory_types import MemoryEntry, MemorySearchResult, MemoryType
from agent.memory.navigation import MemoryNavigation
from agent.memory.note_references import Reference, note_citations


@pytest.fixture
async def library(tmp_path):
    store = MemoryStore(str(tmp_path / "index.db"), notes_root=tmp_path)
    try:
        yield store, MemoryNavigation(store, AsyncMock(return_value=None)), tmp_path
    finally:
        await store.close()


async def add(store, content, *, metadata=None, tags=None):
    return await store.add(MemoryEntry(memory_type=MemoryType.SEMANTIC, content=content, tags=tags or [],
                                      metadata=metadata or {}))


async def note(store, root, name, body):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    await index_single_file(store, AsyncMock(), path, "memory/" + name)
    return Reference("note", ("memory/" + name,))


def test_parser_indexes_all_ids_and_skips_code():
    uri = Reference("note", ("memory/移交 1.md",)).key
    links = note_citations(f"# 同名\nmem:1 mem:2 mem:3 mem:4 mem:5\n~~~md\nmem:6\n~~~~\n# 同名\n[来源]({uri})")
    assert [(r.target, r.line, r.section) for r in links] == [
        *((f"mem:{n}", 2, 1) for n in range(1, 6)), (uri, 7, 6)]
    assert Reference.parse(uri).parts == ("memory/移交 1.md",)
    assert all(Reference.parse(v) is None for v in ("anelf-ref:note/memory%2F..%2Fescape.md", "anelf-ref:skill/%FG",
               "anelf-ref:work/x/0/1", "anelf-ref:message/x/2/short", "https://example.com", "mem:9223372036854775808"))


async def test_backfill_preserves_chunks_and_rechecks_external_edits(library):
    store, nav, root = library
    mid = await add(store, "verified record")
    src = await note(store, root, "topics/project.md", f"# 移交\nmem:{mid}")
    dst = await note(store, root, "other.md", f"[移交]({src.key})")
    db = await store._get_db()
    snapshot = "SELECT id,hash,updated_ns,embedding FROM chunks ORDER BY id"
    before = list(await (await db.execute(snapshot)).fetchall())
    await db.execute("DELETE FROM note_link_files")
    await db.execute("DELETE FROM note_links")
    await db.commit()
    assert (await nav.read(src, ""))["coverage"] == "partial"
    for ref in (src, dst):
        assert await index_single_file(store, AsyncMock(), root / ref.parts[0][7:], ref.parts[0]) == 0
    await store.references.backfill()
    assert list(await (await db.execute(snapshot)).fetchall()) == before
    rows = (await nav.read(src, ""))["citations"]
    assert {(r["path"], r["direction"]) for r in rows} == {(src.parts[0], "outgoing"), (dst.parts[0], "incoming")}
    assert next(r for r in rows if r["direction"] == "outgoing")["resource"]["excerpt"] == "verified record"
    ref = Reference("memory", (str(mid),))
    assert (await nav.read(ref, ""))["citations"][0]["line"] == 2
    path = root / "topics/project.md"
    path.write_text("changed outside Anelf", encoding="utf-8")
    assert not (await nav.read(ref, ""))["citations"]
    path.unlink()
    await index_single_file(store, AsyncMock(), path, src.parts[0], remove_missing=True)
    assert (await nav.read(src, "")) == {"status": "unavailable"}


async def test_redirects_scope_and_graph_sources(library):
    store, nav, root = library
    old = await add(store, "former record")
    new = await add(store, "current record")
    writer = await add(store, "related observation", metadata={"linked_to": [old]})
    private = await add(store, "restricted", metadata={"sensitivity": "private"}, tags=["user:qq:27"])
    source = await note(store, root, "refs.md", f"# 引用\nmem:{old} mem:{private}")
    await store.merge_into_keep(new, [old])
    edge = await store.graph.add_relation("user:qq:27", "reviewed", "topic:trial", source_memory_id=new)
    result = await nav.read(Reference("memory", (str(old),)), "")
    assert result["resource"]["reference"] == f"mem:{new}"
    assert result["linked_from"] == [f"mem:{writer}"]
    assert [r["target"] for r in result["citations"]] == [f"mem:{old}"]
    relation = result["relations"][0]
    assert relation["source"] == f"mem:{new}" and relation["reference"] == f"anelf-ref:relation/{edge['id']}"
    assert (await nav.read(Reference.parse(relation["subject"]), ""))["relations"] == [relation]
    assert all(r["target"] != f"mem:{private}" for r in (await nav.read(source, "user_webui:27"))["citations"])
    assert any(r["target"] == f"mem:{private}" for r in (await nav.read(source, "user_qq:27"))["citations"])
    entry = await store.get(writer)
    entry.metadata = {}
    await store.update(entry)
    assert not (await nav.read(Reference("memory", (str(new),)), ""))["linked_from"]


async def test_explicit_second_step_and_ambiguous_hub(library, monkeypatch):
    store, _, root = library
    ids = [await add(store, text) for text in ("Transfer missed the opening", "The amber gate opens at dawn",
                                               "Independent record", "Separate memo", "Other", "Extra")]
    src = await note(store, root, "work.md", f"# Shift\nmem:{ids[0]} mem:{ids[1]}")
    seeds = [MemorySearchResult.from_entry(await store.get(i), .8) for i in (ids[0], ids[2])]
    choose = AsyncMock(side_effect=AssertionError("unexpected model call"))
    monkeypatch.setattr("agent.memory.evidence_followup._choose", choose)

    async def follow():
        return await follow_evidence(store, "why did the transfer fail", "", seeds, seeds, limit=2,
                                     deadline=asyncio.get_running_loop().time() + 3, explicit_only=True)

    found = await follow()
    assert [r.id for r in found] == [f"mem:{ids[0]}", f"mem:{ids[1]}"]
    assert found[-1].provenance["via_note"] == src.parts[0] + ":1"
    await note(store, root, "work.md", "# Index\n" + " ".join(f"mem:{i}" for i in ids))
    assert await follow() == seeds
    choose.assert_not_called()


async def test_domain_sources_reopen_originals_without_recording_use(library, monkeypatch):
    from agent.memory.memory_utils import hash_text
    from agent.planning.goals import create_goal
    from agent.runtime.memory_sources import DomainSources
    from agent.skills.skill_store import SkillStore
    from agent.storage.data_center import create_data_center
    from agent.storage.sqlite_backend import SqliteBackend
    from agent.storage.work_history import WorkReceipt
    from agent.task import history

    store, _, root = library
    db = SqliteBackend(db_path=str(root / "main.db"))
    try:
        skills = SkillStore(str(root / "skills"))
        skill = skills.create("transfer", "移交复核", "核对交接单")
        reader = DomainSources(store, skills, create_data_center(db))
        scope = "user_qq:7#dock"
        viewed = await reader.read(Reference("skill", (skill.name,)), scope)
        assert viewed["description"] == "移交复核" and skills.get(skill.name).use_count == 0
        goal = await create_goal(store, "验收", steps=["核对封条"])
        step = await reader.read(Reference("goal_step", (goal["goal_id"], goal["steps"][0]["step_id"])), scope)
        assert step["status"] == "pending" and step["content"] == "核对封条"
        await db.set_entity_personality(scope_type="agent", scope_id="self", personality="我重视来源")
        assert (await reader.read(Reference("profile", ("agent:self",)), scope))["excerpt"] == "我重视来源"
        monkeypatch.setattr(history, "_history_path", lambda: root / "tasks.json")
        history.record_execution("handoff", started_at=1, duration_ms=3, status="ok", trigger="test")
        history_ref = Reference("task", ("handoff", history.get_history("handoff", with_ids=True)[0]["record_id"]))
        assert (await reader.read(history_ref, scope))["duration_ms"] == 3
        await db.append_conversation(scope_type="user", scope_id="qq:7#dock", role="user", content="旧原话")
        raw = (await db.fetch_conversation_from_id("user", "qq:7#dock", 1, limit=1))[0]
        msg = Reference("message", (scope, str(raw["id"]), hash_text("user\n旧原话")))
        original = await reader.read(msg, "user_webui:7#dock")
        assert original["excerpt"] == "旧原话" and original["scope"] == scope and original["source"] == "conversation"
        await db.update_conversation_message(raw["id"], "已更正")
        assert await reader.read(msg, scope) is None
        await db.append_conversation(scope_type="user", scope_id="qq:7#dock", role="system",
                                     content="[已执行操作摘要] 检查结束", work=WorkReceipt(scope, "receipt"))
        receipt = (await db.recent_work(scope))[0]
        work = Reference("work", (scope, str(receipt.row_id), str(receipt.ts_ns)))
        assert (await reader.read(work, scope))["excerpt"] == "receipt"
        assert await reader.read(work, "user_webui:7#dock") is None
    finally:
        await db.close()


async def test_explicit_calendar_lookup_respects_scope_and_uses_index(library):
    from datetime import date

    from agent.memory.dated_recall import calendar_guide, dated_evidence, single_event_day
    from agent.memory.store._shared import ACTIVITY_DAY_SQL
    from core.tags import tag_label

    store, _, _ = library
    day = {"activity_date": "2024-02-29"}
    public = await add(store, "the appointment", metadata=day)
    private = await add(store, "private appointment", metadata={**day, "sensitivity": "private"}, tags=["user:qq:7"])
    message = tag_label("time", "2024年03月01日00时00分01秒") + "提问"
    assert 'activity_from="2024-02-29"' in calendar_guide("What did I do yesterday?", message)
    assert 'activity_to="2024-02-25"' in calendar_guide("我上周见了谁？", message)
    assert 'activity_from="2024-02-01"' in calendar_guide("上个月的事", message)
    assert not any(calendar_guide(q, message) for q in ("since yesterday", "昨天和上个月", "上周三", "上上周"))
    assert not calendar_guide("昨天", "正文里的" + message)
    assert single_event_day("2024-02-29，即2024年2月29日。") == date(2024, 2, 29)
    assert single_event_day("2024-02-29 (yesterday relative to 2024-03-01)") == date(2024, 2, 29)
    assert single_event_day("以2024年3月1日为基准，想查2024年2月29日") == date(2024, 2, 29)
    assert single_event_day("yesterday relative to 2024-03-01") is None
    assert all(single_event_day(q) is None for q in ("yesterday", "2023年2月29日", "2024-02-29 / 2024-03-01", "skuX2024-02-29"))
    assert [h.id for h in await dated_evidence(store, "2024年2月29日的记录", "user_webui:7", set())] == [f"mem:{public}"]
    assert [h.id for h in await dated_evidence(store, "2024-02-29", "user_qq:7", {f"mem:{public}"})] == [f"mem:{private}"]
    db = await store._get_db()
    plan = await (await db.execute(f"EXPLAIN QUERY PLAN SELECT id FROM memories WHERE importance>0 "
                                  f"AND ({ACTIVITY_DAY_SQL}) BETWEEN ? AND ?", ("2024-02-29", "2024-02-29"))).fetchall()
    assert any("idx_mem_event_day" in row[3] for row in plan)


async def test_active_note_reads_hydrate_only_shown_and_current_links(library, monkeypatch):
    from agent.memory import notes
    from agent.memory.conversation_tools import _read_scope_id
    from agent.memory.tools import MemoryToolDeps, memory_tools_port

    store, _, root = library
    links = [Reference("skill", (key,)).key for key in ("one", "two", "three")]
    body = "# 交接\n" + "\n".join(f"[原件]({key})" for key in links)
    ref = await note(store, root, "links.md", body)
    reader = AsyncMock(side_effect=lambda key, _: {"name": key.parts[0]})
    nav = MemoryNavigation(store, reader)
    monkeypatch.setattr(memory_tools_port, "_box", [MemoryToolDeps(store, None, nav)])
    monkeypatch.setattr(notes, "get_memory_dir", lambda: root)
    import json
    page = json.loads(await notes._tool_read_memory_file(ref.parts[0], offset=3, limit=1))
    assert [r["resource"] for r in page["linked_sources"]] == [{"name": "two"}]
    section = json.loads(await notes._tool_read_section(ref.parts[0], "# 交接"))
    assert [r["resource"] for r in section["linked_sources"]] == [{"name": "one"}, {"name": "two"}]
    (root / "links.md").write_text(body + "修改", encoding="utf-8")
    updated = json.loads(await notes._tool_read_memory_file(ref.parts[0]))
    assert "linked_sources" not in updated and "修改" in updated["content"]
    assert _read_scope_id("user", "user_qq:x#handoff") == _read_scope_id("user", "qq:x#handoff")
