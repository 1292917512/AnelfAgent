"""日期便签必须在完整提炼、取得持久化回执并复核源文件后才可删除。"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agent.heartbeat import engine as engine_mod
from agent.memory import notes
from core.config import ConfigManager


def _summary(*points, day="", quote=""):
    return json.dumps({"points": [{"text": text, **({"activity_date": day, "date_quote": quote} if day else {})}
                                  for text in points]}, ensure_ascii=False)


@pytest.fixture
def distill(monkeypatch):
    model = AsyncMock()
    monkeypatch.setattr("agent.memory.event_archive.light_llm", model)
    return model


@pytest.fixture
def archive(store, tmp_path, monkeypatch, distill):
    monkeypatch.setattr(notes, "_memory_dir", tmp_path / "notes")
    monkeypatch.setattr(engine_mod.hb_log, "append_entry", Mock())
    ConfigManager.set("memory_llm_dedup_enabled", False)
    engine = engine_mod.HeartbeatEngine(SimpleNamespace(), SimpleNamespace(),
                                        memory=SimpleNamespace(memory_store=store, embedder=None), skills=None)
    monkeypatch.setattr(engine, "_resync_file_index", AsyncMock())
    return engine


@pytest.mark.parametrize("archive_first_part", [False, True])
async def test_partial_distillation_retries_only_uncommitted_material(archive, store, archive_first_part, distill):
    from agent.memory.memory_sync import index_single_file
    path = "memory/events/2001-01-01.md"
    notes.write_memory_file(path, "first line\n" * 760 + "important tail")
    await index_single_file(store, archive.memory.embedder, notes.resolve_memory_file(path), path)
    distill.side_effect = [_summary("lasting fact one"), ""]
    await archive._archive_expired_events()
    assert notes.resolve_memory_file(path).exists()
    assert await store.get_file(path)
    first, = await store.list_recent()
    if archive_first_part:
        assert await store.archive_memory(first.id)
    await store.close()
    distill.reset_mock()
    distill.side_effect = [_summary("lasting fact two")]
    await archive._archive_expired_events()
    distill.assert_awaited_once()
    assert "important tail" in distill.await_args.args[0]
    assert not notes.resolve_memory_file(path).exists()
    if archive_first_part:
        assert await store.restore_memory(first.id)
    records = await store.list_recent()
    assert len(records) == 2
    assert {entry.metadata["origins"][0]["part"] for entry in records} == {1, 2}
    assert len({entry.metadata["origins"][0]["file_revision"] for entry in records}) == 1
    assert await store.get_file(path) is None
    archive._resync_file_index.assert_not_awaited()


async def test_archive_preserves_concurrent_append_incomplete_reply_and_missing_store(archive, distill):
    path = "memory/events/2001-01-01.md"
    notes.write_memory_file(path, "original")

    async def append_during_read(*args, **kwargs):
        notes.append_to_memory_file(path, "later")
        return _summary()

    distill.side_effect = append_during_read
    await archive._archive_expired_events()
    assert notes.read_memory_file(path) == "original\nlater"
    distill.side_effect = None
    distill.return_value = "无法判断"
    await archive._archive_expired_events()
    assert notes.resolve_memory_file(path).exists()
    distill.return_value = _summary()
    await archive._archive_expired_events()
    assert not notes.resolve_memory_file(path).exists()
    notes.write_memory_file(path, "still useful")
    archive.memory.memory_store = None
    await archive._archive_expired_events()
    assert notes.read_memory_file(path) == "still useful"


@pytest.mark.parametrize(("summary", "expected"), [
    (_summary("昨天完成交接", day="2000-12-31", quote="昨天完成交接"), "2000-12-31"),
    (_summary("昨天完成交接", day="2000-12-31", quote="昨天签收交接单"), None),
    (_summary("昨天完成交接", "约好明天复查"), None),
    (json.dumps({"points": [{"text": "完成交接", "activity_date": "2000-12-31", "date_quote": "昨天完成交接"},
                            {"text": "约好明天复查"}]}, ensure_ascii=False), None),
    (_summary("已约好稍后复查", day="2001-01-03", quote="约好明天复查"), None),
])
async def test_archive_separates_note_date_from_event_day(archive, store, summary, expected, distill):
    path = "memory/events/2001-01-01.md"
    notes.write_memory_file(path, "昨天完成交接，约好明天复查")
    distill.return_value = _summary("交接", day="2000-02-30")
    await archive._archive_expired_events()
    assert notes.resolve_memory_file(path).exists() and not await store.list_recent()
    distill.return_value = summary
    await archive._archive_expired_events()
    entry, = await store.list_recent()
    assert entry.metadata.get("activity_date") == expected
    assert entry.metadata["origins"][0].get("quote") == ("昨天完成交接" if expected else None)
    assert entry.metadata["origins"][0]["file_path"] == path and "date:2001-01-01" in entry.tags


@pytest.mark.parametrize("new_at_original", [False, True])
def test_external_atomic_replacement_during_archive_is_retained(archive, monkeypatch, new_at_original):
    from pathlib import Path

    key = "memory/events/2001-01-01.md"
    notes.write_memory_file(key, "material already retained")
    note, = notes.list_expired_events(1)
    _, revision = notes.read_note_snapshot(key)
    rename = Path.rename

    def replace_during_claim(source, destination):
        if source == note.abs_path:
            source.write_text("arrived just before rename", encoding="utf-8")
            result = rename(source, destination)
            if new_at_original:
                source.write_text("new file after rename", encoding="utf-8")
            return result
        return rename(source, destination)

    monkeypatch.setattr(Path, "rename", replace_during_claim)
    assert not notes.archive_event_file(note, revision)
    contents = {p.read_text(encoding="utf-8") for p in note.abs_path.parent.rglob("*.md")}
    assert contents == ({"arrived just before rename", "new file after rename"} if new_at_original
                        else {"arrived just before rename"})


def test_interrupted_claim_persists_until_restart_and_preserves_new_file(archive, monkeypatch):
    key = "memory/events/2001-01-01.md"
    notes.write_memory_file(key, "material already retained")
    note, = notes.list_expired_events(1)
    _, revision = notes.read_note_snapshot(key)

    def interrupted(*args):
        raise OSError("interrupted after rename")

    with monkeypatch.context() as patch:
        patch.setattr(notes, "_finish_event_claim", interrupted)
        with pytest.raises(OSError):
            notes.archive_event_file(note, revision)
    claim, = note.abs_path.parent.glob("*.pending")
    assert claim.read_text(encoding="utf-8") == "material already retained"
    notes.write_memory_file(key, "future addition")
    assert notes.finish_interrupted_event_archives()
    assert not claim.exists() and notes.read_memory_file(key) == "future addition"


async def test_failed_oldest_notes_do_not_starve_later_dates(archive, distill):
    for day in ("01", "02", "03"):
        notes.write_memory_file(f"memory/events/2001-01-{day}.md", "entry " + day)
    distill.side_effect = ["", "", _summary(), ""]
    await archive._archive_expired_events()
    await archive._archive_expired_events()
    assert sorted(p.name for p in notes.get_events_dir().glob("*.md")) == ["2001-01-01.md", "2001-01-02.md"]
