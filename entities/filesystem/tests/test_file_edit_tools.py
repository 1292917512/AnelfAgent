"""filesystem 工具集成测试：edit/read/write 校验语义 + search_files 检索与工具 prompt。"""

from __future__ import annotations

import codecs
import json
import os
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from core.tool_results import PresentedToolResult
from entities.filesystem import file_state, tools


@pytest.fixture()
def workspace(tmp_path, monkeypatch):
    """把沙箱 workspace 指向临时目录，并隔离文件状态缓存。"""
    monkeypatch.setattr(tools, "_load_config", lambda: None)
    monkeypatch.setattr(tools, "_ws_root", lambda: str(tmp_path))
    monkeypatch.setattr(tools, "_SANDBOX", True)
    file_state.clear_scope("_global")
    yield tmp_path
    file_state.clear_scope("_global")


def _read(fp, **kwargs):
    output = tools.read_file(str(fp), **kwargs)
    if isinstance(output, PresentedToolResult):
        output.acknowledge(output)
    return output


def _edit(fp, old, new, replace_all=False):
    return json.loads(tools.edit_file(str(fp), old, new, replace_all))


# ------------------------------------------------------------------
# edit_file
# ------------------------------------------------------------------

class TestEditFile:
    def test_same_strings_rejected(self, workspace):
        result = _edit(workspace / "a.txt", "x", "x")
        assert result["code"] == 1

    def test_create_file_with_empty_old(self, workspace):
        result = _edit(workspace / "sub/a.txt", "", "hello")
        assert result["ok"]
        assert (workspace / "sub/a.txt").read_text() == "hello"

    def test_missing_file_suggests_similar(self, workspace):
        (workspace / "readme.txt").write_text("x")
        result = _edit(workspace / "readm.txt", "x", "y")
        assert result["code"] == 4
        assert "readme.txt" in result["error"]

    def test_empty_old_on_existing_rejected(self, workspace):
        fp = workspace / "a.txt"
        fp.write_text("content")
        result = _edit(fp, "", "x")
        assert result["code"] == 3

    def test_edit_without_read_rejected(self, workspace):
        fp = workspace / "a.txt"
        fp.write_text("hello world")
        result = _edit(fp, "world", "there")
        assert result["code"] == 6
        assert "尚未读取" in result["error"]

    def test_edit_after_read_succeeds(self, workspace):
        fp = workspace / "a.txt"
        fp.write_text("hello world")
        _read(fp)
        result = _edit(fp, "world", "there")
        assert result["ok"]
        assert fp.read_text() == "hello there"

    def test_edit_after_partial_read_rejected(self, workspace):
        fp = workspace / "a.txt"
        fp.write_text("l1\nl2\nl3\nl4\nl5")
        _read(fp, offset=1, limit=2)
        result = _edit(fp, "l3", "x")
        assert result["code"] == 6
        assert "部分读取" in result["error"]

    def test_uniqueness_failure_teaches(self, workspace):
        fp = workspace / "a.txt"
        fp.write_text("foo bar foo")
        _read(fp)
        result = _edit(fp, "foo", "baz")
        assert result["code"] == 9
        assert "2 处匹配" in result["error"]
        assert "replace_all" in result["error"]

    def test_replace_all(self, workspace):
        fp = workspace / "a.txt"
        fp.write_text("foo bar foo")
        _read(fp)
        result = _edit(fp, "foo", "baz", replace_all=True)
        assert result["ok"]
        assert result["replaced"] == 2
        assert fp.read_text() == "baz bar baz"

    def test_replace_all_string_bool_tolerated(self, workspace):
        fp = workspace / "a.txt"
        fp.write_text("foo foo")
        _read(fp)
        result = _edit(fp, "foo", "baz", replace_all="true")
        assert result["ok"] and result["replaced"] == 2

    def test_string_not_found(self, workspace):
        fp = workspace / "a.txt"
        fp.write_text("hello")
        _read(fp)
        result = _edit(fp, "missing", "x")
        assert result["code"] == 8

    def test_curly_quotes_matched_and_preserved(self, workspace):
        fp = workspace / "a.txt"
        fp.write_text("say “hello” loudly", encoding="utf-8")
        _read(fp)
        result = _edit(fp, '"hello"', '"hi"')
        assert result["ok"]
        assert fp.read_text(encoding="utf-8") == "say “hi” loudly"

    def test_crlf_roundtrip(self, workspace):
        fp = workspace / "a.txt"
        fp.write_bytes(b"line1\r\nline2\r\n")
        _read(fp)
        result = _edit(fp, "line2", "changed")
        assert result["ok"]
        assert fp.read_bytes() == b"line1\r\nchanged\r\n"

    @pytest.mark.parametrize(("signature", "codec"), [
        (codecs.BOM_UTF8, "utf-8"), (codecs.BOM_UTF16_LE, "utf-16-le"),
        (codecs.BOM_UTF16_BE, "utf-16-be"), (codecs.BOM_UTF32_LE, "utf-32-le"),
        (codecs.BOM_UTF32_BE, "utf-32-be"), (b"", "gbk"),
    ])
    def test_write_chain_preserves_encoding_and_untouched_bytes(
        self, workspace: Path, signature: bytes, codec: str,
    ) -> None:
        fp = workspace / "跨平台.txt"
        original = "甲\n乙\r\n丙\r\r\n丁"
        fp.write_bytes(signature + original.encode(codec))
        encoding = "utf-8" if signature else codec
        assert "甲" in _read(fp, encoding=encoding, offset_unit="char")
        assert _edit(fp, "乙\n丙", "新\n行")["ok"]
        assert fp.read_bytes() == signature + "甲\n新\r\n行\r\r\n丁".encode(codec)
        assert json.loads(tools.append_file(str(fp), "\n末"))["ok"]
        assert fp.read_bytes() == signature + "甲\n新\r\n行\r\r\n丁\r\n末".encode(codec)
        assert json.loads(tools.write_file(str(fp), "再\n见"))["ok"]
        assert fp.read_bytes() == signature + "再\r\n见".encode(codec)

    @pytest.mark.parametrize("data", [b"old\xff", codecs.BOM_UTF16_LE + b"o\0l\0d\0?"])
    def test_lossy_preview_is_never_written_back(self, workspace: Path, data: bytes) -> None:
        fp = workspace / "damaged.txt"
        fp.write_bytes(data)
        assert "old\ufffd" in _read(fp)
        for result in (_edit(fp, "old", "new"), json.loads(tools.append_file(str(fp), "!")),
                       json.loads(tools.write_file(str(fp), "new"))):
            assert result["cause"] == "state" and "encoding" in result["hint"]
        assert fp.read_bytes() == data

    def test_unencodable_replacement_keeps_baseline(self, workspace: Path) -> None:
        fp = workspace / "gbk.txt"
        initial = "中文".encode("gbk")
        fp.write_bytes(initial)
        _read(fp, encoding="gbk")
        assert _edit(fp, "中文", "\U0001f3b5")["cause"] == "param"
        assert fp.read_bytes() == initial
        assert _edit(fp, "中文", "新文")["ok"]
        assert fp.read_bytes() == "新文".encode("gbk")

    def test_non_default_encoding_follows_the_next_position(self, workspace: Path) -> None:
        fp = workspace / "gbk.txt"
        fp.write_bytes("正确首行\r\n准确末行".encode("gbk"))
        first = _read(fp, encoding="gbk", limit=1)
        assert 'offset=2, encoding="gbk"' in first
        partial = _edit(fp, "首行", "替换")
        assert 'offset=6, encoding="gbk"' in partial["error"]
        page = _read(fp, offset_unit="char", offset=6, limit=2, encoding="gbk")
        assert 'offset=8, encoding="gbk"' in page
        assert "末行" in _read(fp, offset_unit="char", offset=8, encoding="gbk")
        assert _edit(fp, "末行", "尾部")["ok"]
        assert fp.read_bytes() == "正确首行\r\n准确尾部".encode("gbk")

    def test_distinct_fuzzy_matches_require_replace_all(self, workspace: Path) -> None:
        fp = workspace / "variants.txt"
        initial = b"x  \ny\nx\t\r\ny\r\n"
        fp.write_bytes(initial)
        _read(fp)
        assert _edit(fp, "x\ny", "z")["code"] == 9
        assert fp.read_bytes() == initial
        assert _edit(fp, "x\ny", "z", replace_all=True)["replaced"] == 2
        assert fp.read_bytes() == b"z\nz\r\n"

    def test_stale_file_rejected(self, workspace):
        fp = workspace / "a.txt"
        fp.write_text("original")
        _read(fp)
        fp.write_text("externally modified")
        os.utime(fp, (time.time() + 2, time.time() + 2))
        result = _edit(fp, "externally", "x")
        assert result["code"] == 6
        assert "已被修改" in result["error"]

    def test_delete_line_cleanly(self, workspace):
        fp = workspace / "a.txt"
        fp.write_text("x\ny\nz")
        _read(fp)
        result = _edit(fp, "y", "")
        assert result["ok"]
        assert fp.read_text() == "x\nz"

    def test_delete_all_counts_inline_and_whole_line_matches(self, workspace: Path) -> None:
        fp = workspace / "mixed.txt"
        fp.write_bytes(b"A!\n!\r\nx!y\n!")
        _read(fp)
        assert _edit(fp, "!", "", replace_all=True)["replaced"] == 4
        assert fp.read_bytes() == b"A\nxy\n"

    def test_trailing_whitespace_stripped(self, workspace):
        fp = workspace / "a.py"
        fp.write_text("a = 1")
        _read(fp)
        result = _edit(fp, "a = 1", "a = 2   \n")
        assert result["ok"]
        assert fp.read_text() == "a = 2\n"

    def test_markdown_trailing_spaces_preserved(self, workspace):
        fp = workspace / "a.md"
        fp.write_text("line")
        _read(fp)
        result = _edit(fp, "line", "line  \nnext")
        assert result["ok"]
        assert fp.read_text() == "line  \nnext"

    def test_consecutive_edits_without_reread(self, workspace):
        fp = workspace / "a.txt"
        fp.write_text("a b c")
        _read(fp)
        assert _edit(fp, "a", "x")["ok"]
        assert _edit(fp, "c", "z")["ok"]
        assert fp.read_text() == "x b z"


# ------------------------------------------------------------------
# read_file
# ------------------------------------------------------------------

class TestReadFileDocuments:
    """文档扩展路由：PDF/Word/Excel/PPT 提取纯文本，旧版二进制给转换指引。"""

    def test_xlsx_returns_extracted_text(self, workspace):
        from openpyxl import Workbook

        wb = Workbook()
        ws = wb.active
        ws.title = "数据"
        ws.append(["名称", "数量"])
        ws.append(["苹果", 3])
        fp = workspace / "t.xlsx"
        wb.save(str(fp))

        result = json.loads(_read(fp))
        assert result["type"] == "document"
        assert result["ext"] == ".xlsx"
        assert "[数据]" in result["content"]
        assert "苹果\t3" in result["content"]

    def test_docx_returns_extracted_text(self, workspace):
        import docx

        document = docx.Document()
        document.add_paragraph("Word 文档内容")
        fp = workspace / "t.docx"
        document.save(str(fp))

        result = json.loads(_read(fp))
        assert result["type"] == "document"
        assert "Word 文档内容" in result["content"]

    def test_legacy_binary_hints_conversion(self, workspace):
        fp = workspace / "old.xls"
        fp.write_bytes(b"\xd0\xcf\x11\xe0fake")
        result = json.loads(_read(fp))
        assert result["type"] == "binary"
        assert ".docx/.xlsx/.pptx" in result["hint"]

    def test_corrupt_document_returns_structured_error(self, workspace):
        fp = workspace / "bad.xlsx"
        fp.write_bytes(b"not a zip")
        result = json.loads(_read(fp))
        assert "error" in result


class TestReadFile:
    def test_line_numbers_present(self, workspace):
        fp = workspace / "a.txt"
        fp.write_text("alpha\nbeta")
        out = _read(fp)
        assert "1→alpha" in out and "2→beta" in out

    def test_offset_limit(self, workspace):
        fp = workspace / "a.txt"
        fp.write_text("\n".join(f"line{i}" for i in range(1, 11)))
        out = _read(fp, offset=3, limit=2)
        assert "3→line3" in out and "4→line4" in out
        assert "5→line5" not in out
        assert "offset=5" in out  # 继续读取指引

    def test_explicit_reread_returns_content(self, workspace):
        fp = workspace / "a.txt"
        fp.write_text("hello")
        _read(fp)
        assert _read(fp) == "1→hello"

    def test_reread_after_change_returns_content(self, workspace):
        fp = workspace / "a.txt"
        fp.write_text("hello")
        _read(fp)
        time.sleep(0.01)
        fp.write_text("changed")
        os.utime(fp, None)
        out = _read(fp)
        assert "changed" in out

    def test_empty_file_note(self, workspace):
        fp = workspace / "a.txt"
        fp.write_text("")
        out = _read(fp)
        assert "内容为空" in out

    def test_oversize_file_returns_resumable_window(self, workspace):
        fp = workspace / "big.txt"
        fp.write_text("x" * (300 * 1024))
        result = _read(fp)
        assert result.startswith("1→" + "x" * 4096 + "\n")
        assert 'offset_unit="char", offset=4097' in result
        assert not file_state.get_cache().get(str(fp)).is_complete

    def test_binary_returns_metadata(self, workspace):
        fp = workspace / "a.png"
        fp.write_bytes(b"\x89PNG")
        result = json.loads(_read(fp))
        assert result["type"] == "binary"


class TestReadProtection:
    @pytest.mark.parametrize("kind", ["json", "svg"])
    def test_persisted_long_line_round_trips_through_real_pipeline(self, workspace: Path, kind: str) -> None:
        from agent.mind.execution.result_pipeline import ToolResultPipeline
        from core.config import ConfigManager

        text = "汉字😀→" * 14000
        content = json.dumps({"text": text}, ensure_ascii=False) if kind == "json" else f"<svg>{text}</svg>"
        ConfigManager.set("workspace_root", str(workspace))
        pipeline = ToolResultPipeline(0)
        preview = pipeline.process("list_directory", "{}", content)
        assert "persisted-output" in preview
        fp = next((workspace / ".tool-results").glob("*.txt"))
        recovered = ""
        while len(recovered) < len(content):
            pipeline.begin_turn()
            output = (tools.read_file(str(fp)) if not recovered else
                      tools.read_file(str(fp), offset_unit="char", offset=len(recovered) + 1, limit=4096))
            visible = pipeline.process("read_file", "{}", output)
            assert "persisted-output" not in visible
            page = visible.split("\n", 1)[0].split("→", 1)[1]
            assert 0 < len(page) <= 4096
            recovered += page
            assert content.startswith(recovered)
            state = file_state.get_cache().get(str(fp))
            assert state is not None and state.is_complete == (recovered == content)
            if recovered != content:
                assert "部分读取" in _edit(fp, "汉字", "text", replace_all=True)["error"]
        assert recovered == content
        assert fp.read_text(encoding="utf-8") == content
        assert _edit(fp, "汉字", "text", replace_all=True)["ok"]

    def test_line_and_character_windows_share_coverage(self, workspace: Path) -> None:
        fp = workspace / "mixed.txt"
        fp.write_bytes("head\r\nβ😀tail\r\nend".encode("utf-8"))
        _read(fp, offset=1, limit=1)
        _read(fp, offset_unit="char", offset=6, limit=3)
        assert "offset=9" in _edit(fp, "tail", "done")["error"]
        _read(fp, offset_unit="char", offset=9)
        assert _edit(fp, "tail", "done")["ok"]
        assert fp.read_bytes().decode("utf-8") == "head\r\nβ😀done\r\nend"

    def test_paginated_default_read_and_local_reread(self, workspace: Path) -> None:
        fp = workspace / "large.txt"
        fp.write_text("\n".join(f"line{i}" for i in range(2105)), encoding="utf-8")
        first = _read(fp)
        assert "offset=2001" in first and "line2104" not in first
        assert "部分读取" in _edit(fp, "line2104", "changed")["error"]
        _read(fp, offset=2001)
        _read(fp, offset=1, limit=1)
        assert _edit(fp, "line2104", "changed")["ok"]

    @pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
    def test_paging_rechecks_each_block_even_when_size_and_timestamp_match(
        self, workspace: Path, monkeypatch: pytest.MonkeyPatch, encoding: str,
    ) -> None:
        from entities.filesystem import text_reader

        monkeypatch.setattr(text_reader, "_BLOCK", 8)
        fp = workspace / "boundary.txt"
        rows = ["七个字符在这里", "正文🍊", "保留\r单回车", "最后原行", ""]
        fp.write_bytes("\r\n".join(rows).encode(encoding))
        _read(fp, limit=2)
        current = file_state.previous_read(str(fp))
        assert current.content == "\n".join(rows)
        assert "3→保留\r单回车" in _read(fp, offset=3)
        assert file_state.previous_read(str(fp)).is_complete
        stamp = fp.stat()
        rows[3] = "最后新行"
        fp.write_bytes("\r\n".join(rows).encode(encoding))
        os.utime(fp, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        assert "4→最后新行" in _read(fp, offset=4, limit=1)
        assert "部分读取" in _edit(fp, "正文", "覆盖")["error"]
        assert file_state.previous_read(str(fp)).content == "\n".join(rows)

    @pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
    def test_multibyte_initial_read_and_changed_prefix_keep_line_endings(
        self, workspace: Path, monkeypatch: pytest.MonkeyPatch, encoding: str,
    ) -> None:
        from entities.filesystem import text_reader

        monkeypatch.setattr(text_reader, "_BLOCK", 4)
        monkeypatch.setattr(text_reader, "BINARY_SAMPLE_BYTES", 6)
        fp = workspace / "mixed.txt"
        before = "开头🍊\r\n中\r间\r\n结束\r"
        fp.write_bytes(before.encode(encoding))
        content, codec, ending = text_reader.read_text_with_metadata(str(fp))
        assert (content, codec, ending) == (before.replace("\r\n", "\n"), encoding, "CRLF")
        after = "前" + before[1:] + "\n末尾\r"
        fp.write_bytes(after.encode(encoding))
        updated = text_reader.read_text_with_metadata(str(fp), previous=content, check_binary=True)
        assert updated == (after.replace("\r\n", "\n"), encoding, "CRLF")

    def test_line_position_across_dense_rows_and_a_long_row(self, workspace):
        fp = workspace / "density.txt"
        rows = ["", "甲", "乙", ""] * 160 + ["x" * 20000] + [str(i) for i in range(140)] + [""]
        fp.write_bytes("\n".join(rows).encode("utf-8"))
        for number in [1, 66, 403, 640, 642, 736, len(rows)]:
            page = _read(fp, offset=number, limit=1)
            assert page.split("\n", 1)[0] == f"{number}→{rows[number - 1]}"
        assert "字符窗口" in _read(fp, offset=641)
        assert not file_state.previous_read(str(fp)).is_complete

    @pytest.mark.parametrize("budget", ["chars", "bytes"])
    def test_window_budget_keeps_complete_lines_and_resumable_offset(
        self, workspace: Path, monkeypatch: pytest.MonkeyPatch, budget: str,
    ) -> None:
        fp = workspace / "window.txt"
        fp.write_text("甲乙丙丁\n戊己庚辛\n末行", encoding="utf-8")
        monkeypatch.setattr(tools, "_READ_MAX_TOKENS", 2 if budget == "chars" else 25000)
        monkeypatch.setattr(tools, "_READ_MAX_BYTES", 13 if budget == "bytes" else 256 * 1024)
        first = _read(fp, offset=1, limit=100)
        assert "1→甲乙丙丁" in first and "offset=2" in first and "戊己" not in first
        assert "部分读取" in _edit(fp, "末行", "完成")["error"]
        _read(fp, offset=2, limit=1)
        _read(fp, offset=3, limit=1)
        assert _edit(fp, "末行", "完成")["ok"]

    def test_partial_line_and_invalid_window_do_not_authorize_write(
        self, workspace: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        fp = workspace / "single.txt"
        fp.write_text("x" * 50, encoding="utf-8")
        monkeypatch.setattr(tools, "_READ_MAX_TOKENS", 10)
        assert 'offset_unit="char", offset=41' in _read(fp, limit=1)
        for window in ({"offset": -1}, {"limit": -1}, {"offset": 2},
                       {"offset_unit": "byte"}, {"offset_unit": "char", "offset": 52}):
            assert json.loads(_read(fp, **window))["cause"] == "param"
        assert "部分读取" in _edit(fp, "x", "y", replace_all=True)["error"]
        _read(fp, offset_unit="char", offset=41)
        assert _edit(fp, "x", "y", replace_all=True)["ok"]

    @pytest.mark.parametrize("writer", ["edit", "write", "append"])
    @pytest.mark.parametrize("mtime_delta", [-10, 0, 10])
    def test_every_writer_rejects_changed_content_independently_of_mtime(
        self, workspace: Path, writer: str, mtime_delta: int,
    ) -> None:
        fp = workspace / "conflict.txt"
        fp.write_text("original", encoding="utf-8")
        _read(fp)
        stamp = fp.stat().st_mtime
        fp.write_text("external", encoding="utf-8")
        os.utime(fp, (stamp + mtime_delta, stamp + mtime_delta))
        if writer == "edit":
            result = _edit(fp, "external", "lost")
        elif writer == "write":
            result = json.loads(tools.write_file(str(fp), "lost"))
        else:
            result = json.loads(tools.append_file(str(fp), "lost"))
        assert result["cause"] == "state" and "已被修改" in result["error"]
        assert fp.read_text(encoding="utf-8") == "external"

    @pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
    def test_timestamp_touch_preserves_encoding_and_line_endings(self, workspace: Path, encoding: str) -> None:
        fp = workspace / "touch.txt"
        fp.write_bytes("alpha\r\nbeta\r\n".encode(encoding))
        _read(fp)
        stamp = fp.stat().st_mtime + 10
        os.utime(fp, (stamp, stamp))
        assert _edit(fp, "beta", "gamma")["ok"]
        assert fp.read_bytes().decode(encoding) == "alpha\r\ngamma\r\n"

    @pytest.mark.parametrize("mode", ["truncate", "persist", "omit", "sanitize"])
    def test_pipeline_only_authorizes_presented_lines(
        self, workspace: Path, monkeypatch: pytest.MonkeyPatch, mode: str,
    ) -> None:
        from agent.mind.execution.result_pipeline import ToolResultPipeline, shell_persist_port
        from agent.mind.result_budget import ResultBudget

        fp = workspace / "visible.txt"
        content = "\n".join(f"line{i}: " + "x" * 100 for i in range(600))
        fp.write_text(content, encoding="utf-8")
        pipeline = ToolResultPipeline(0)
        monkeypatch.setattr(pipeline, "_sanitize", lambda value, **kwargs: value)
        monkeypatch.setattr(pipeline, "_threat_warning", lambda *args: "")
        monkeypatch.setattr(shell_persist_port, "_box", [])
        if mode == "persist":
            shell_persist_port.set(lambda *_: str(workspace / "preview.txt"))
        if mode == "omit":
            pipeline._budget = ResultBudget(8000, 1)
            pipeline._turn_used_chars = 1
        if mode == "sanitize":
            pipeline = ToolResultPipeline(1_000_000)
            monkeypatch.setattr(pipeline, "_sanitize", lambda value, **kwargs: value.replace("line300:", "[hidden]:"))
            monkeypatch.setattr(pipeline, "_threat_warning", lambda *args: "")
        output = tools.read_file(str(fp))
        assert "尚未读取" in _edit(fp, "line300:", "changed:")["error"]
        visible = pipeline.process("read_file", "{}", output)
        assert not _edit(fp, "line300:", "changed:").get("ok")
        if mode == "omit":
            assert file_state.get_cache().get(str(fp)) is None
        else:
            state = file_state.get_cache().get(str(fp))
            assert state is not None and not state.is_complete
        if mode == "persist":
            assert "persisted-output" in visible
        # 显式重读的实际正文可继续建立完整基线，不会收到旧读取存根。
        _read(fp)
        assert _edit(fp, "line300:", "changed:")["ok"]

    @pytest.mark.parametrize(("unit", "single"), [("line", False), ("char", False), ("char", True)])
    def test_reflow_acknowledges_only_visible_range_then_resumes(self, workspace, unit, single):
        from agent.mind.execution.result_pipeline import ToolResultPipeline

        text = ("" if single else "\n").join(f"证据{i:04d}" for i in range(1800))
        fp = workspace / "partial.txt"
        fp.write_bytes(text.encode("gbk"))
        offset = 9
        start = offset - 1 if unit == "char" else len("证据0000\n") * (offset - 1)
        raw = tools.read_file(str(fp), offset=offset, offset_unit=unit, encoding="gbk")
        pipeline = ToolResultPipeline(0)
        message = {"role": "tool"}
        message["content"] = pipeline.process("read_file", "{}", raw, message=message)
        pipeline.finish_batch()
        pipeline.fit_request([message], len(message["content"]) - 470, len)
        assert file_state.get_cache().get(str(fp)) is None
        rows = message["content"].splitlines()
        assert 'encoding="gbk"' in rows[-1]
        shown = "\n".join(row.partition("→")[2] for row in rows[:-1]) + ("" if single else "\n")
        assert text[start:].startswith(shown) and 100 < len(shown) < 470
        end = start + len(shown)
        resume = end + 1 if unit == "char" else offset + len(rows) - 1
        assert f"offset={resume}," in rows[-1]
        pipeline.acknowledge([message])
        assert file_state.get_cache().get(str(fp)).read_ranges == ((start, end),)
        assert not _edit(fp, "证据1500", "未展示").get("ok")
        next_page = _read(fp, offset=resume, offset_unit=unit, encoding="gbk")
        assert text[end:].startswith(next_page.splitlines()[0].partition("→")[2])
        assert file_state.get_cache().get(str(fp)).read_ranges[0][0] == start

    @pytest.mark.parametrize("offset_unit", ["line", "char"])
    async def test_registry_preserves_receipt_until_pipeline_and_scope(self, workspace: Path, offset_unit: str) -> None:
        from agent.mind.execution.result_pipeline import ToolResultPipeline
        from core.conversation_scope import bind_scope, reset_scope
        from core.entity import EntityRegistry

        fp = workspace / "receipt.txt"
        fp.write_text('return {"error": "env 必须是合法 JSON 对象"}\nbeta', encoding="utf-8")
        output = await EntityRegistry.execute_tool("read_file", json.dumps({"file_path": str(fp), "offset_unit": offset_unit}))
        assert isinstance(output, PresentedToolResult)
        assert "尚未读取" in _edit(fp, "beta", "gamma")["error"]
        token = bind_scope("receipt-other")
        try:
            visible = ToolResultPipeline(128_000).process("read_file", "{}", output)
            assert '1→return {"error": "env 必须是合法 JSON 对象"}' in visible and "2→beta" in visible
            assert "尚未读取" in _edit(fp, "beta", "gamma")["error"]
        finally:
            reset_scope(token)
            file_state.clear_scope("receipt-other")
        assert _edit(fp, "beta", "gamma")["ok"]


# ------------------------------------------------------------------
# write_file
# ------------------------------------------------------------------

class TestWriteFile:
    def test_new_file_writes_directly(self, workspace):
        result = json.loads(tools.write_file(str(workspace / "new.txt"), "data"))
        assert result["ok"]

    def test_existing_file_requires_read(self, workspace):
        fp = workspace / "a.txt"
        fp.write_text("old")
        result = json.loads(tools.write_file(str(fp), "new"))
        assert "尚未读取" in result["error"]

    def test_write_after_read_then_edit(self, workspace):
        fp = workspace / "a.txt"
        fp.write_text("old")
        _read(fp)
        assert json.loads(tools.write_file(str(fp), "new content"))["ok"]
        # write 更新了缓存，可直接 edit 无需重读
        assert _edit(fp, "new", "newer")["ok"]
        assert fp.read_text() == "newer content"


# ------------------------------------------------------------------
# append_file
# ------------------------------------------------------------------

class TestAppendFile:
    def test_append_refreshes_state(self, workspace):
        fp = workspace / "a.txt"
        fp.write_text("hello")
        _read(fp)
        assert json.loads(tools.append_file(str(fp), " world"))["ok"]
        # 追加后缓存已刷新，edit 不应报过期
        assert _edit(fp, "world", "there")["ok"]

    def test_new_file_appends_directly(self, workspace):
        result = json.loads(tools.append_file(str(workspace / "new.txt"), "data"))
        assert result["ok"]

    def test_existing_file_requires_read(self, workspace):
        """追加同样受 read-before-write 门约束（与 write_file 一致，防盲追加）。"""
        fp = workspace / "a.txt"
        fp.write_text("old")
        result = json.loads(tools.append_file(str(fp), " more"))
        assert "尚未读取" in result["error"]
        assert result.get("cause") == "state"

    def test_append_preserves_crlf(self, workspace):
        """追加已读取的 CRLF 文件：行尾风格保留（与 write/edit 对齐）。"""
        fp = workspace / "a.txt"
        fp.write_bytes(b"line1\r\nline2\r\n")
        _read(fp)
        assert json.loads(tools.append_file(str(fp), "line3\n"))["ok"]
        assert fp.read_bytes() == b"line1\r\nline2\r\nline3\r\n"

    def test_concurrent_appends_match_acknowledged_lines(self, workspace: Path) -> None:
        fp = workspace / "shared.txt"
        fp.write_bytes(b"start\n")
        _read(fp)
        barrier = Barrier(6, timeout=15)

        def append(i: int) -> str:
            barrier.wait()
            return tools.append_file(str(fp), f"{i}\n")

        with ThreadPoolExecutor(6) as pool:
            results = list(pool.map(append, range(6)))
        assert all(json.loads(result)["ok"] for result in results)
        body = fp.read_text(encoding="utf-8")
        assert sorted(body.splitlines()) == ["0", "1", "2", "3", "4", "5", "start"]
        assert file_state.check_writable(str(fp), body)[0]


# ------------------------------------------------------------------
# 原子写（write_file/append_file/edit_file 共用文件发布流程）
# ------------------------------------------------------------------

class TestAtomicWrite:
    def test_write_no_leftover_tmp(self, workspace):
        fp = workspace / "a.txt"
        fp.write_text("old")
        _read(fp)
        assert json.loads(tools.write_file(str(fp), "new content"))["ok"]
        leftovers = [p.name for p in workspace.iterdir() if p.name.endswith(".tmp")]
        assert leftovers == []

    def test_write_failure_leaves_original(self, workspace, monkeypatch):
        """原子写中途失败（fsync 抛错）时：原文件不被破坏、临时文件被清理。"""
        fp = workspace / "a.txt"
        fp.write_text("original")
        _read(fp)

        def _boom(fd):
            raise OSError("disk full")
        monkeypatch.setattr(os, "fsync", _boom)
        result = json.loads(tools.write_file(str(fp), "new content"))
        assert "error" in result
        assert fp.read_text() == "original"
        leftovers = [p.name for p in workspace.iterdir() if p.name.endswith(".tmp")]
        assert leftovers == []

    def test_write_preserves_crlf(self, workspace):
        """整体覆盖已读取的 CRLF 文件：行尾风格保留（git 不显示全文件变更）。"""
        fp = workspace / "a.txt"
        fp.write_bytes(b"one\r\ntwo\r\n")
        _read(fp)
        assert json.loads(tools.write_file(str(fp), "three\nfour\n"))["ok"]
        assert fp.read_bytes() == b"three\r\nfour\r\n"


# ------------------------------------------------------------------
# search_files：glob/内容检索
# ------------------------------------------------------------------

class TestSearchFiles:
    @pytest.mark.parametrize(("pattern", "content_pattern", "expected"), [
        ("*.md", "", ["root.md"]), ("*.md", "needle", ["root.md"]), ("absent.md", "", []),
    ])
    async def test_search_budget_returns_partial_results(
        self, workspace: Path, monkeypatch: pytest.MonkeyPatch,
        pattern: str, content_pattern: str, expected: list[str],
    ) -> None:
        from core.cancellation import current_tool_deadline
        from core.entity import EntityRegistry
        from entities.filesystem import scan

        (workspace / "root.md").write_text("needle")
        nested = workspace / "nested"
        nested.mkdir()
        (nested / "later.md").write_text("needle")
        walk = scan.os.walk
        now = scan.monotonic()

        def walk_until_deadline(
            root: str, *, onerror: Callable[[OSError], None] | None,
        ) -> Iterator[tuple[str, list[str], list[str]]]:
            nonlocal now
            for directory in walk(root, onerror=onerror):
                if Path(directory[0]) == nested:
                    deadline = current_tool_deadline.get()
                    assert deadline is not None
                    now = deadline - 0.05
                yield directory

        monkeypatch.setattr(scan, "monotonic", lambda: now)
        monkeypatch.setattr(scan.os, "walk", walk_until_deadline)
        args = {"path": str(workspace), "pattern": pattern, "content_pattern": content_pattern, "_timeout": 5}
        result = json.loads(await EntityRegistry.execute_tool("search_files", json.dumps(args)))
        assert result["timed_out"] and result["truncated"]
        assert [Path(item["path"]).name for item in result["results"]] == expected
        if content_pattern:
            assert not result["coverage"]["complete"] and result["results"][0]["matches"] == ["1:needle"]
        assert current_tool_deadline.get() is None

    @pytest.mark.parametrize("content_pattern", ["", "mood-chip|ceremony"])
    def test_explicit_file_stays_within_target(self, workspace: Path, content_pattern: str) -> None:
        target = workspace / "v10-browser-test.mjs"
        target.write_text("// ceremony\n// mood-chip\n", encoding="utf-8")
        (workspace / "other.mjs").write_text("// ceremony", encoding="utf-8")
        result = json.loads(tools.search_files(str(target), "**/*.mjs", content_pattern))
        assert result["root"] == str(target)
        assert result["count"] == 1 and not result["truncated"]
        assert result["results"][0]["path"] == str(target)
        if content_pattern:
            assert result["results"][0]["matches"] == ["1:// ceremony", "2:// mood-chip"]
            assert result["coverage"]["scanned_files"] == 1
            assert result["coverage"]["complete"]
        assert json.loads(tools.search_files(str(target), "*.py", content_pattern))["count"] == 0
        assert _edit(target, "ceremony", "next")["code"] == 6

    def test_recover_moved_directory_from_verified_parent(self, workspace: Path) -> None:
        """错误路径的回执可接到发现工具，最终读到真实文件，无需猜替代路径。"""
        actual = workspace / "agent" / "memory" / "graph"
        actual.mkdir(parents=True)
        (actual / "tools.py").write_text("graph tools", encoding="utf-8")
        failure = json.loads(tools.list_directory("agent/graph"))
        assert failure["cause"] == "not_found" and failure["retryable"] is False
        assert failure["existing_parent"] == str(workspace / "agent")
        result = json.loads(tools.search_files(failure["existing_parent"], "graph"))
        assert result["root"] == failure["existing_parent"]
        assert result["count"] == 1 and result["truncated"] is False
        found = json.loads(tools.list_directory(result["results"][0]["path"]))
        assert "graph tools" in tools.read_file(found["items"][0]["path"])

    @pytest.mark.parametrize("content_pattern", ["", "needle"])
    def test_exact_filename_at_depth_and_truncation(
        self, workspace: Path, content_pattern: str,
    ) -> None:
        for directory in ("one", "two"):
            (workspace / directory).mkdir()
            (workspace / directory / "tools.py").write_text("needle", encoding="utf-8")
        result = json.loads(tools.search_files(".", "tools.py", content_pattern, max_results=1))
        assert result["count"] == len(result["results"]) == 1
        assert result["truncated"] is True
        result = json.loads(tools.search_files(".", "tools.py", content_pattern, max_results=2))
        assert result["count"] == 2 and result["truncated"] is False

    def test_empty_search_is_success_for_guardrails(self, workspace: Path) -> None:
        from agent.mind.guardrails import classify_tool_failure

        result = tools.search_files(".", "missing.py")
        assert not classify_tool_failure(result)
        assert json.loads(result)["count"] == 0
        assert json.loads(result)["truncated"] is False

    @pytest.mark.parametrize("operation", [tools.read_file, tools.list_directory, tools.search_files])
    def test_missing_path_has_recovery_context(
        self, workspace: Path, operation: Callable[[str], str],
    ) -> None:
        result = json.loads(operation("gone/nested/target"))
        assert result["cause"] == "not_found"
        assert result["resolved"] == str(workspace / "gone/nested/target")
        assert result["existing_parent"] == str(workspace)
        assert "list_directory" in result["hint"]

    def test_wrong_type_is_not_reported_as_missing(self, workspace: Path) -> None:
        (workspace / "file.txt").write_text("x", encoding="utf-8")
        result = json.loads(tools.list_directory("file.txt"))
        assert result["cause"] == "param"
        assert result["existing_parent"] == str(workspace)
        assert json.loads(tools.read_file("."))["cause"] == "param"

    def test_path_feedback_does_not_probe_outside_sandbox(self, workspace: Path) -> None:
        from entities.filesystem.path_feedback import path_error

        outside = workspace.parent / "outside-missing"
        result = json.loads(path_error(str(outside), str(outside), str(workspace),
                                       sandbox=True, expected="directory"))
        assert "existing_parent" not in result

    async def test_file_workflow_available_without_discovery(self) -> None:
        from agent.mind.tool_assembly import ToolAssembly

        schemas = await ToolAssembly().get_active_tool_schemas()
        names = {schema["function"]["name"] for schema in schemas}
        assert {"run_shell_command", "search_files", "list_directory", "read_file", "edit_file"} <= names

    def test_glob_mode_sorted_by_mtime(self, workspace):
        old = workspace / "old.txt"
        new = workspace / "new.txt"
        old.write_text("x")
        time.sleep(0.01)
        new.write_text("x")
        result = json.loads(tools.search_files(str(workspace), "*.txt"))
        assert result["results"][0]["name"] == "new.txt"

    def test_content_pattern_finds_hits(self, workspace):
        (workspace / "a.py").write_text("def foo():\n    pass\n# TODO: fix\n")
        (workspace / "b.py").write_text("def bar():\n    pass\n")
        result = json.loads(tools.search_files(str(workspace), "**/*.py", content_pattern="TODO"))
        assert result["count"] == 1
        assert result["results"][0]["matches"] == ["3:# TODO: fix"]

    def test_content_pattern_invalid_regex(self, workspace):
        result = json.loads(tools.search_files(str(workspace), "*", content_pattern="(["))
        assert "正则" in result["error"]

    def test_content_pattern_no_duplicates_dirs(self, workspace):
        (workspace / "sub").mkdir()
        (workspace / "sub/x.txt").write_text("needle\n")
        result = json.loads(tools.search_files(str(workspace), "**/*", content_pattern="needle"))
        assert result["count"] == 1
        assert result["results"][0]["path"].endswith("x.txt")


class TestLocationAnnotation:
    """写操作成功结果的位置标注（inside_workspace / outside_workspace）。"""

    @pytest.fixture()
    def ws_root(self, workspace, monkeypatch):
        """把 paths 层工作区根对齐到测试 workspace（location 判定与沙箱同源）。"""
        from entities.filesystem import paths
        monkeypatch.setattr(paths, "get_workspace_root", lambda: str(workspace))
        return workspace

    def test_write_and_edit_annotate_inside(self, ws_root):
        result = json.loads(tools.write_file(str(ws_root / "new.txt"), "data"))
        assert result["ok"] and result["location"] == "inside_workspace"

        result = _edit(ws_root / "sub/b.txt", "", "hello")
        assert result["ok"] and result["location"] == "inside_workspace"

    def test_copy_move_delete_annotate_and_resolve(self, ws_root):
        src = ws_root / "src.txt"
        src.write_text("x")

        result = json.loads(tools.copy_file(str(src), "copy.txt"))
        assert result["ok"] and result["location"] == "inside_workspace"
        # 回显为解析后的绝对路径（可直接喂 read_file）
        assert result["dst"] == str(ws_root / "copy.txt")

        result = json.loads(tools.move_file("copy.txt", "moved.txt"))
        assert result["ok"] and result["dst"] == str(ws_root / "moved.txt")
        assert result["location"] == "inside_workspace"

        result = json.loads(tools.delete_file("moved.txt"))
        assert result["ok"] and result["deleted"] == str(ws_root / "moved.txt")
        assert result["location"] == "inside_workspace"

    def test_outside_workspace_annotated(self, workspace, monkeypatch, tmp_path):
        # 沙箱关闭时区外写合法，结果必须明确标注 outside_workspace
        from entities.filesystem import paths
        ws_dir = tmp_path / "ws"
        monkeypatch.setattr(paths, "get_workspace_root", lambda: str(ws_dir))
        monkeypatch.setattr(tools, "_ws_root", lambda: str(ws_dir))
        monkeypatch.setattr(tools, "_SANDBOX", False)
        outside = tmp_path / "outside.txt"
        result = json.loads(tools.write_file(str(outside), "data"))
        assert result["ok"] and result["location"] == "outside_workspace"

        result = json.loads(tools.delete_file(str(outside)))
        assert result["ok"] and result["location"] == "outside_workspace"


class TestDirectoryView:
    def test_recursive_budget_is_shared_and_noise_remains_discoverable(
        self, workspace: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from entities.filesystem import scan

        monkeypatch.setattr(scan, "resolve_exclude_dirs", lambda: frozenset({"node_modules", "generated"}))
        for folder in ("node_modules", "generated", "src"):
            directory = workspace / folder
            directory.mkdir()
            for index in range(210):
                (directory / f"file{index:03}.ts").write_text("text", encoding="utf-8")
        result = json.loads(tools.list_directory(str(workspace), recursive=True, max_depth=1000))
        assert result["truncated"] and result["count"] == 200
        roots = {item["name"]: item for item in result["tree"]}
        assert roots["node_modules"]["children"] == roots["generated"]["children"] == "..."
        assert len(roots["src"]["children"]) == 197
        assert "search_files" in result["hint"]
        # 明确指定排除目录仍可浏览，排除只控制递归展开。
        direct = json.loads(tools.list_directory(str(workspace / "generated")))
        assert direct["count"] == 210 and len(direct["items"]) == 200

    def test_small_recursive_tree_reports_complete(self, workspace: Path) -> None:
        (workspace / "src").mkdir()
        (workspace / "src" / "app.ts").write_text("text", encoding="utf-8")
        result = json.loads(tools.list_directory(str(workspace), recursive=True))
        assert result["count"] == 2 and not result["truncated"]
        assert result["tree"][0]["children"][0]["name"] == "app.ts"


class TestLongPrompts:
    def test_schema_description_contains_usage_rules(self):
        import entities.filesystem.tools  # noqa: F401
        from core.entity import EntityRegistry

        schemas = {s["function"]["name"]: s["function"]["description"]
                   for s in EntityRegistry.get_tool_schemas()}
        assert "行号前缀" in schemas["read_file"]
        assert "replace_all" in schemas["edit_file"]
        assert "search_files" in schemas["run_shell_command"]  # 工具偏好表
        assert "零匹配" in schemas["search_files"]  # 多行描述须完整进入模型 schema
        assert "truncated" in schemas["list_directory"]
        assert "edit_file" in schemas["write_file"]  # 优先用 edit 的引导


async def test_file_changes_cover_mutations_and_keep_thread_turn_identity(workspace, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from core.activity import current_activity_id
    from entities.filesystem import change_events

    frames = []
    arrived = asyncio.Event()

    async def collect(event, payload):
        frames.append(payload)
        arrived.set()

    monkeypatch.setattr(change_events.event_bus, "emit", collect)
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(change_events, "get_background_registry", lambda: SimpleNamespace(_loop=loop))
    token = current_activity_id.set("file-turn")
    try:
        first, second, third = [workspace / name for name in ("a.txt", "b.txt", "c.txt")]
        assert json.loads(tools.write_file(str(first), "first"))["ok"]
        assert _edit(first, "first", "second")["ok"]
        assert json.loads(tools.append_file(str(first), "\nthird"))["ok"]
        assert json.loads(tools.copy_file(str(first), str(second)))["ok"]
        assert json.loads(tools.move_file(str(second), str(third)))["ok"]
        await asyncio.to_thread(tools.delete_file, str(third))
        while len(frames) < 6:
            arrived.clear()
            await asyncio.wait_for(arrived.wait(), timeout=2)
        assert [frame["operation"] for frame in frames] == ["created", "modified", "modified", "created", "renamed", "deleted"]
        assert all(frame["turn_id"] == "file-turn" for frame in frames)
        assert frames[1]["diff"].count("No newline at end of file") == 2
        assert (frames[-1]["additions"], frames[-1]["removals"]) == (0, 2)
        assert frames[-2]["move_from"] == str(second)
        assert _edit(first, "missing", "ignored").get("error")
        assert json.loads(tools.write_file(str(first), "second\nthird"))["ok"]
        await asyncio.sleep(0)
        assert len(frames) == 6
    finally:
        current_activity_id.reset(token)


def test_text_change_snapshot_uses_verified_text_and_encoded_size(
    workspace: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from entities.filesystem.change_events import MAX_CAPTURE_BYTES, FileSnapshot

    changes: list[tuple[FileSnapshot, FileSnapshot]] = []

    def collect(path: str, before: FileSnapshot, after: FileSnapshot) -> None:
        changes.append((before, after))

    monkeypatch.setattr(tools, "emit_file_change", collect)
    fp = workspace / "wide.txt"
    fp.write_bytes(codecs.BOM_UTF16_BE + "旧\r\n".encode("utf-16-be"))
    _read(fp)
    assert _edit(fp, "旧", "新")["ok"]
    assert changes == [(FileSnapshot("旧\n"), FileSnapshot("新\n"))]
    assert json.loads(tools.write_file(str(fp), "宽" * (MAX_CAPTURE_BYTES // 2)))["ok"]
    assert changes[-1][1] == FileSnapshot(truncated=True)


async def test_file_change_capture_bounds_large_and_binary_files(workspace, monkeypatch):
    import asyncio

    from entities.filesystem import change_events

    frames = []

    async def collect(event, payload):
        frames.append(payload)

    monkeypatch.setattr(change_events.event_bus, "emit", collect)
    large = workspace / "large.txt"
    binary = workspace / "data.bin"
    large.write_bytes(b"x" * (change_events.MAX_CAPTURE_BYTES + 1))
    binary.write_bytes(b"bin\x00data")
    assert json.loads(tools.delete_file(str(large)))["ok"]
    assert json.loads(tools.delete_file(str(binary)))["ok"]
    await asyncio.sleep(0)
    assert frames[0]["truncated"] is True
    assert frames[1]["binary"] is True
    assert all(frame["diff"] == "" and frame["operation"] == "deleted" for frame in frames)


async def test_copy_change_points_to_actual_file_when_destination_is_directory(workspace, monkeypatch):
    import asyncio

    from entities.filesystem import change_events

    frames = []

    async def collect(event, payload):
        frames.append(payload)

    monkeypatch.setattr(change_events.event_bus, "emit", collect)
    source = workspace / "source.txt"
    source.write_text("text\n", encoding="utf-8")
    destination = workspace / "folder"
    destination.mkdir()
    assert json.loads(tools.copy_file(str(source), str(destination)))["ok"]
    await asyncio.sleep(0)
    assert frames[0]["path"] == str(destination / source.name)
    assert frames[0]["operation"] == "created"
    assert "+text" in frames[0]["diff"]
