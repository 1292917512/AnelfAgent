"""对已经部署的记忆卷核对小节索引、工作成果版本及各领域的只读边界。"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from agent import artifacts
from agent.memory.graph import tools as graph_tools
from agent.memory.memory_store import MemoryStore
from agent.memory.memory_sync import index_single_file
from agent.memory.navigation import MemoryNavigation
from agent.memory.note_references import Reference, file_reference, note_citations
from agent.memory.reference_review import review_note_references
from agent.memory.tag_query import TagQuery
from agent.planning.goals import create_goal, find_goal
from agent.runtime import file_sources
from agent.runtime.memory_sources import DomainSources
from agent.skills.skill_store import SkillStore
from agent.task import history


@pytest.fixture
async def library(tmp_path, monkeypatch):
    notes, work = tmp_path / "notes", tmp_path / "work"
    notes.mkdir()
    work.mkdir()
    monkeypatch.setattr(artifacts, "workspace_root", lambda: work)
    monkeypatch.setattr(file_sources, "workspace_root", lambda: work)
    monkeypatch.setattr(history, "_history_path", lambda: tmp_path / "tasks.json")
    store = MemoryStore(str(tmp_path / "memory.db"), notes_root=notes)
    skills = SkillStore(str(tmp_path / "skills"))
    sources = DomainSources(store, skills, AsyncMock(), AsyncMock())
    try:
        yield store, MemoryNavigation(store, sources), notes, work, skills
    finally:
        await store.close()


async def index(store, root: Path, body: str):
    path = root / "handoff.md"
    path.write_text(body, encoding="utf8")
    return await index_single_file(store, AsyncMock(), path, "memory/handoff.md")


def test_explicit_links_and_index_tags():
    file = file_reference("workspace", "资料/甲 1.md")
    assert file and Reference.parse(file.key) == file and Reference.from_input("./资料/甲 1.md") == file
    rows = note_citations("# 资料\n[project:甲] [tag:交接] [time:17] `[project:例]` "
                          "[原件](./资料/甲%201.md) [file:资料/甲 1.md] `[例](./错.md)`")
    assert [row.target for row in rows] == [Reference("tag", (t,)).key for t in ("project:甲", "tag:交接")] + [file.key]
    assert not any(file_reference("workspace", p) for p in ("../secrets", "/a", "a\\b", "aux.txt", "x/.env", "c:/f", "x/../a"))
    assert not note_citations("Example `on\n[project:false] [x](./no.md)\nend` here")
    assert file_reference("elsewhere", "x.md") is None
    assert Reference.parse("anelf-ref:file/workspace/%2E%2E%2Fexample") is None


async def test_sections_filter_revisions_and_rebuild_only_links(library):
    store, nav, notes, work, _ = library
    (work / "source.txt").write_text("原始资料是蓝色", "utf8")
    body = ("# 本项目\n[project:alpha/sub] [tag:handoff]\n[原始资料](./source.txt)\n"
            "# 其他\n[project:else] [报告](./other.txt) `[project:test]`")
    await index(store, notes, body)
    tag = Reference("tag", ("project:alpha/sub",))
    file = file_reference("workspace", "source.txt")
    assert [row["target"] for row in (await nav.read(tag, ""))["section_links"]] == [file.key]
    found = await nav.read(file, "")
    assert found["resource"]["excerpt"] == "原始资料是蓝色"
    assert [row["line"] for row in found["citations"]] == [3]
    assert {row["target"] for row in found["section_links"]} == {tag.key, Reference("tag", ("tag:handoff",)).key}
    selected = await store.search_unified("资料", tag_query=TagQuery(all_of=("project:alpha/*", "tag:handoff"), none_of=("project:else",)))
    assert len(selected) == 1 and "其他" not in selected[0].snippet and selected[0].provenance["file_references"] == [file.key]
    named = "查 ./source.txt 的原文"
    # 用目录限定的查询走同一小节验证；其他目录下的同名文件不能补入上下文。
    evidence = await nav.follow_named_file(named, selected)
    assert evidence[0].provenance["file_evidence"]["excerpt"] == "原始资料是蓝色"
    assert await nav.follow_named_file("查 other/source.txt", selected) == selected
    assert not await store.search_unified("资料", tag_query=TagQuery(all_of=("project:alpha/sub", "project:else")))
    assert not await store.search_unified("资料", tag_query=TagQuery(any_of=("project:test",)))
    assert not await store.search_unified("资料", tag_query=TagQuery(none_of=("project:else",)))
    db = await store._get_db()
    sql = "SELECT id,hash,updated_ns,embedding FROM chunks ORDER BY id"
    before = await db.execute_fetchall(sql)
    await db.execute("UPDATE note_link_files SET parser=1")
    await db.commit()
    pending = await nav.read(tag, "")
    assert pending["coverage"] == "partial" and not pending["citations"] and not pending["section_links"]
    assert await index(store, notes, body) == 0 and await db.execute_fetchall(sql) == before
    (notes / "handoff.md").write_text(body.replace("alpha", "bravo"), encoding="utf8")
    assert not (await nav.read(tag, ""))["section_links"]
    assert not await store.search_unified("资料", tag_query=TagQuery(all_of=("project:alpha/sub",)))
    assert (await nav.read(file, ""))["status"] == "unavailable"


async def test_file_history_scopes_paths_and_no_delivery_inference(library):
    store, nav, notes, work, skills = library
    path = work / "report.md"
    path.write_text("甲", "utf8")
    owner, recipient = "user_webui:7#work", "user_webui:8#other"
    with artifacts.capture_task_files("check", owner) as run:
        data = artifacts.present_file("report.md")
        artifacts.confirm_file_delivery(str(path), recipient, "delivery-88")
        assert history.record_execution("check", started_at=1, duration_ms=1, status="success", trigger="manual",
                                        artifacts=list(run.files.values()), artifact_scope=owner)
    pinned = Reference.parse(data["reference"])
    assert pinned and (await nav.read(pinned, owner))["resource"]["file_state"] == "matched"
    path.write_text("乙", "utf8")
    old = await nav.read(pinned, owner)
    assert old["resource"]["file_state"] == "changed" and "excerpt" not in old["resource"]
    assert old["cited_by"] and (await nav.read(pinned, "user_webui:9"))["status"] == "unavailable"
    assert (await nav.read(Reference.parse(pinned.location), recipient))["resource"]["file_state"] == "receipt_only"
    record = await nav.read(Reference.parse(old["cited_by"][0]), owner)
    evidence = record["resource"]["artifacts"][0]
    assert not evidence["receipts"] and evidence["file_state"] == "changed"
    assert evidence["current_revision"] == old["resource"]["revision"] != evidence["revision"]
    assert record["sources"][0] == {"reference": pinned.key, "resource": None, "status": "referenced"}
    unrelated = work / "private.md"
    unrelated.write_text("私有", "utf8")
    assert (await nav.read(file_reference("workspace", unrelated.name), owner))["status"] == "unavailable"
    await index(store, notes, "[project:example] [定版](" + pinned.key + ")")
    await review_note_references(nav)
    assert [i["reason"] for i in await store.references.issues()] == ["changed"]
    path.unlink()
    assert (await nav.read(pinned, owner))["resource"]["file_state"] == "unavailable"
    legacy = [{"artifacts": [{"path": "report.md", "receipts": [], "size": 3}]}]
    artifacts.describe_artifacts(legacy)
    assert legacy[0]["artifacts"][0]["file_state"] == "unversioned"


async def test_graph_skill_goal_and_upload_share_readonly_sources(library, monkeypatch):
    store, nav, notes, work, skills = library
    file = file_reference("workspace", "report.txt")
    (work / "report.txt").write_text("手写报告", "utf8")
    skill = skills.create("audit", "核验报告", "查 [file:report.txt]")
    skills.set_mcp_servers(skill.name, ["archive"])
    goal = await create_goal(store, "交付", steps=["核对 [file:report.txt]"])
    entry, _ = await find_goal(store, goal["goal_id"])
    await store.graph.upsert_node("agent:self")
    await store.graph.upsert_node("thing:report.txt")
    await store.graph.add_relation("agent:self", "整理", "thing:report.txt")
    nav.sources.profiles.read.return_value = {"personality": "自主核验", "scope_type": "agent", "scope_id": "self", "revision": "1"}
    result = await nav.read(file, "")
    assert result["sources"][0]["reference"] == Reference("entity", ("thing:report.txt",)).key
    assert set(result["cited_by"]) == {Reference("skill", ("audit",)).key,
                                      Reference("goal_step", (goal["goal_id"], goal["steps"][0]["step_id"])).key}
    assert (await nav.read(Reference("entity", ("agent:self",)), ""))["sources"][0]["resource"]["excerpt"] == "自主核验"
    assert (await nav.read(Reference("profile", ("agent:self",)), ""))["sources"][0]["resource"]["node_key"] == "agent:self"
    dep = Reference("mcp", ("archive",))
    assert (await nav.read(dep, ""))["cited_by"] == [Reference("skill", ("audit",)).key]
    skills.set_mcp_servers("audit", ["reports"])
    assert (await nav.read(dep, ""))["status"] == "unavailable" and skills.get("audit").use_count == 0
    assert (await find_goal(store, goal["goal_id"]))[0].version == entry.version
    graph_tools.graph_store_port.set(store)
    try:
        import json
        args = ("agent:self", "thing:report.txt")
        path = json.loads(await graph_tools.graph_path(*args))
        assert path["hops"] == len(path["references"]) == 1
        assert (await nav.read(Reference.parse(path["references"][0]), ""))["resource"]["verification"] == "pending"
        assert json.loads(await graph_tools.graph_path(*args, verified_only=True))["hops"] == 0
    finally:
        graph_tools.graph_store_port.unbind()
    monkeypatch.setattr(file_sources, "project_root", lambda: str(work.parent))
    from core.path import ConfigPaths
    docs = work.parent / ConfigPaths.UPLOAD_DIR / "docs"
    docs.mkdir(parents=True, exist_ok=True)
    uploaded = docs / "report.txt"
    uploaded.write_text("上传资料", encoding="utf8")
    await index_single_file(store, AsyncMock(), uploaded, "uploads/docs/report.txt")
    assert (await nav.read(file_reference("uploads", "report.txt"), ""))["resource"]["excerpt"] == "上传资料"
    assert (await nav.read(file, ""))["resource"]["excerpt"] == "手写报告"
