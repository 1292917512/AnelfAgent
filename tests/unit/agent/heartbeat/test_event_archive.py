"""日期便签必须在完整提炼、取得持久化回执并复核源文件后才可删除。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agent.heartbeat import engine as engine_mod
from agent.memory import notes
from core.config import ConfigManager


@pytest.fixture
def archive(store, tmp_path, monkeypatch):
    monkeypatch.setattr(notes, "_memory_dir", tmp_path / "notes")
    monkeypatch.setattr(engine_mod.hb_log, "append_entry", Mock())
    ConfigManager.set("memory_llm_dedup_enabled", False)
    engine = engine_mod.HeartbeatEngine(SimpleNamespace(reflect=AsyncMock()), SimpleNamespace(),
                                        memory=SimpleNamespace(memory_store=store, embedder=None), skills=None)
    monkeypatch.setattr(engine, "_resync_file_index", AsyncMock())
    return engine


@pytest.mark.parametrize("archive_first_part", [False, True])
async def test_partial_distillation_retries_only_uncommitted_material(archive, store, archive_first_part):
    from agent.memory.memory_sync import index_single_file
    path = "memory/events/2001-01-01.md"
    notes.write_memory_file(path, "first line\n" * 760 + "important tail")
    await index_single_file(store, archive.memory.embedder, notes.resolve_memory_file(path), path)
    archive.mind.reflect.side_effect = ["- lasting fact one", ""]
    await archive._archive_expired_events()
    assert notes.resolve_memory_file(path).exists()
    assert await store.get_file(path)
    first, = await store.list_recent()
    if archive_first_part:
        assert await store.archive_memory(first.id)
    await store.close()
    archive.mind.reflect.reset_mock()
    archive.mind.reflect.side_effect = ["- lasting fact two"]
    await archive._archive_expired_events()
    archive.mind.reflect.assert_awaited_once()
    assert "important tail" in archive.mind.reflect.await_args.args[0][0]["content"]
    assert not notes.resolve_memory_file(path).exists()
    if archive_first_part:
        assert await store.restore_memory(first.id)
    records = await store.list_recent()
    assert len(records) == 2
    assert {entry.metadata["origins"][0]["part"] for entry in records} == {1, 2}
    assert len({entry.metadata["origins"][0]["file_revision"] for entry in records}) == 1
    assert await store.get_file(path) is None
    archive._resync_file_index.assert_not_awaited()


async def test_archive_preserves_concurrent_append_incomplete_reply_and_missing_store(archive):
    path = "memory/events/2001-01-01.md"
    notes.write_memory_file(path, "original")

    async def append_during_read(*args, **kwargs):
        notes.append_to_memory_file(path, "later")
        return "无"

    archive.mind.reflect.side_effect = append_during_read
    await archive._archive_expired_events()
    assert notes.read_memory_file(path) == "original\nlater"
    archive.mind.reflect.side_effect = None
    archive.mind.reflect.return_value = "无法判断"
    await archive._archive_expired_events()
    assert notes.resolve_memory_file(path).exists()
    archive.mind.reflect.return_value = "无"
    await archive._archive_expired_events()
    assert not notes.resolve_memory_file(path).exists()
    notes.write_memory_file(path, "still useful")
    archive.memory.memory_store = None
    await archive._archive_expired_events()
    assert notes.read_memory_file(path) == "still useful"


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


async def test_failed_oldest_notes_do_not_starve_later_dates(archive):
    for day in ("01", "02", "03"):
        notes.write_memory_file(f"memory/events/2001-01-{day}.md", "entry " + day)
    archive.mind.reflect.side_effect = ["", "", "无", ""]
    await archive._archive_expired_events()
    await archive._archive_expired_events()
    assert sorted(p.name for p in notes.get_events_dir().glob("*.md")) == ["2001-01-01.md", "2001-01-02.md"]
