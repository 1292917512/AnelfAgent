"""文件读取基线：覆盖累计、内容冲突、scope 隔离与缓存配额。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from entities.filesystem import file_state
from entities.filesystem.file_state import FileState, FileStateCache


@pytest.fixture()
def cache_scope(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(file_state, "get_current_scope", lambda: "_test")
    file_state.clear_scope("_test")
    yield
    file_state.clear_scope("_test")


class TestFileStateCache:
    def test_lru_eviction_by_entries(self) -> None:
        cache = FileStateCache(max_entries=3)
        for i in range(3):
            cache.set(f"/f{i}", FileState("x", ((0, 1),)))
        cache.get("/f0")
        cache.set("/f3", FileState("x", ((0, 1),)))
        assert cache.get("/f1") is None
        assert cache.get("/f0") is not None

    def test_lru_eviction_counts_utf8_bytes(self) -> None:
        cache = FileStateCache(max_entries=100, max_bytes=10)
        cache.set("/a", FileState("中文", ((0, 2),)))
        cache.set("/b", FileState("文本", ((0, 2),)))
        assert cache.get("/a") is None
        assert cache.get("/b") is not None
        cache.set("/b", FileState("x", ((0, 1),)))
        cache.set("/c", FileState("中文", ((0, 2),)))
        assert cache.get("/b") is not None

    def test_oversized_replacement_only_discards_its_own_baseline(self) -> None:
        cache = FileStateCache(max_bytes=10)
        cache.record_read("/a", "中文", ((0, 2),))
        cache.record_read("/b", "ok", ((0, 2),))
        cache.record_read("/a", "超过预算", ((0, 1),))
        assert cache.get("/a") is None and cache.get("/b").is_complete
        cache.record_read("/a", "中文", ((0, 1),))
        assert not cache.get("/a").is_complete

    def test_path_normalization(self) -> None:
        cache = FileStateCache()
        cache.set("/a/./b", FileState("x", ((0, 1),)))
        assert cache.get("/a/b") is not None

    def test_concurrent_pages_keep_all_coverage(self) -> None:
        cache = FileStateCache()
        content = "x" * 100
        with ThreadPoolExecutor(max_workers=10) as pool:
            list(pool.map(lambda i: cache.record_read("/a", content, ((i, i + 1),)), range(100)))
        state = cache.get("/a")
        assert state is not None and state.is_complete

    def test_scope_isolation(self) -> None:
        try:
            file_state.record_read("/a", "x", read_ranges=((0, 1),), scope="reader")
            assert file_state.check_writable("/a", "x", scope="reader")[0]
            assert not file_state.check_writable("/a", "x", scope="other")[0]
        finally:
            file_state.clear_scope("reader")
            file_state.clear_scope("other")


@pytest.mark.usefixtures("cache_scope")
class TestRecentPreviews:
    @pytest.mark.parametrize("encoding", ["utf-8", "utf-16", "gbk"])
    def test_preview_uses_visible_range_across_blocks(self, tmp_path: Path, encoding: str) -> None:
        fp = tmp_path / "tail.txt"
        head = "甲" * 131071 + "\r\n" + "旧记录\r\n" * 20
        raw = head + "末尾目标\r\n未阅读"
        fp.write_bytes(raw.encode(encoding))
        start = len(head.replace("\r\n", "\n"))
        text = raw.replace("\r\n", "\n")
        ranges = ((0, 3), (start, start + 4))
        file_state.record_read(str(fp), text, read_ranges=ranges, encoding=encoding)
        block, = file_state.recent_previews("_test", max_files=1, max_chars=5000)
        assert "末尾目标" in block and "未阅读" not in block and "旧记录" not in block
        assert file_state.get_cache().get(str(fp)).read_ranges == ranges
        assert not file_state.check_writable(str(fp), text)[0]
        fp.write_bytes(raw.replace("末尾目标", "外部改动").encode(encoding))
        changed, = file_state.recent_previews("_test", max_files=1, max_chars=5000)
        assert "已变化" in changed and f"offset={start + 1}" in changed
        assert "末尾目标" not in changed and "外部改动" not in changed

    def test_last_read_and_last_edit_update_focus_without_changing_coverage(self, tmp_path: Path) -> None:
        fp = tmp_path / "large.txt"
        text = "首行" + "a" * 200 + "末行"
        fp.write_bytes(text.encode())
        file_state.record_write(str(fp), text)
        file_state.record_read(str(fp), text, read_ranges=((len(text) - 2, len(text)),))
        tail, = file_state.recent_previews("_test", max_files=1, max_chars=10)
        assert "末行" in tail and "首行" not in tail
        new = text.replace("a" * 200, "a" * 80 + "插入" + "a" * 120)
        fp.write_bytes(new.encode())
        file_state.record_write(str(fp), new)
        edited, = file_state.recent_previews("_test", max_files=1, max_chars=10)
        assert "插入" in edited and "末行" not in edited
        assert file_state.check_writable(str(fp), new)[0]
        fp.unlink()
        assert not file_state.recent_previews("_test", max_files=1, max_chars=10)


@pytest.mark.usefixtures("cache_scope")
class TestCheckWritable:
    def test_missing_partial_and_complete_reads(self) -> None:
        assert "尚未读取" in file_state.check_writable("/a", "a\nb\nc")[1]
        file_state.record_read("/a", "a\nb\nc", read_ranges=((4, 5),))
        assert "offset=1" in file_state.check_writable("/a", "a\nb\nc")[1]
        file_state.record_read("/a", "a\nb\nc", read_ranges=((0, 2),))
        gap = file_state.check_writable("/a", "a\nb\nc")[1]
        assert "offset=3" in gap and "3–4 字符" in gap and "limit=4096" not in gap
        file_state.record_read("/a", "a\nb\nc", read_ranges=((2, 5),))
        assert file_state.check_writable("/a", "a\nb\nc")[0]
        file_state.record_read("/a", "a\nb\nc", read_ranges=((2, 4),))
        assert file_state.check_writable("/a", "a\nb\nc")[0]

    def test_changed_content_restarts_coverage(self) -> None:
        file_state.record_read("/a", "a\nb", read_ranges=((0, 3),))
        assert "已被修改" in file_state.check_writable("/a", "a\nc")[1]
        file_state.record_read("/a", "a\nc", read_ranges=((2, 3),))
        assert "offset=1" in file_state.check_writable("/a", "a\nc")[1]
        file_state.record_read("/a", "a\nc", read_ranges=((0, 2),))
        assert file_state.check_writable("/a", "a\nc")[0]

    def test_write_refreshes_normalized_baseline(self) -> None:
        file_state.record_write("/a", "a\r\nb\r\n")
        assert file_state.check_writable("/a", "a\nb\n")[0]

    def test_invalid_or_unseen_range_cannot_authorize_write(self) -> None:
        file_state.record_read("/a", "x", read_ranges=())
        assert not file_state.check_writable("/a", "x")[0]
        with pytest.raises(ValueError):
            file_state.record_read("/a", "x", read_ranges=((0, 2),))
        assert not file_state.check_writable("/a", "x")[0]
