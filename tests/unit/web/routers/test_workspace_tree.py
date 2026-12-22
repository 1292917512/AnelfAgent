"""工作区目录树与文件操作接口（web.routers.workspace）单元测试。

覆盖：目录优先排序、隐藏/跳过目录过滤、binary 标记、has_children 标记、
顶层不受全局配额限制（深层可逐层展开）、递归配额截断标记、单层上限截断、
子路径懒加载、目录不存在 404、move（重命名/移动）、upload（上传）。
"""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from fastapi import HTTPException, UploadFile

from core.config import ConfigManager
from services import workspace as ws_mod
from web.routers.workspace import MoveRequest, get_tree, move_entry, read_file, search_files, upload_file


@pytest.fixture
def ws(tmp_path):
    root = tmp_path / "ws"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "a.txt").write_text("hello")
    (root / "b.txt").write_text("hi")
    (root / "bin.dat").write_bytes(b"\x00\x01")
    (root / ".hidden").write_text("h")
    (root / "__pycache__").mkdir()
    (root / "__pycache__" / "c.pyc").write_bytes(b"x")
    ConfigManager.set("workspace_root", str(root))
    return root


class TestGetTree:
    async def test_lists_children_dirs_first(self, ws) -> None:
        result = await get_tree(path="", depth=1, root="workspace")
        names = [c["name"] for c in result["children"]]
        assert names[0] == "sub"
        assert "b.txt" in names
        assert result["truncated"] is False

    async def test_skips_hidden_and_skip_dirs(self, ws) -> None:
        result = await get_tree(path="", depth=2, root="workspace")
        names = [c["name"] for c in result["children"]]
        assert ".hidden" not in names
        assert "__pycache__" not in names

    async def test_binary_flag_detected(self, ws) -> None:
        result = await get_tree(path="", depth=1, root="workspace")
        by_name = {c["name"]: c for c in result["children"]}
        assert by_name["b.txt"]["binary"] is False
        assert by_name["bin.dat"]["binary"] is True

    async def test_has_children_flag(self, ws) -> None:
        result = await get_tree(path="", depth=1, root="workspace")
        by_name = {c["name"]: c for c in result["children"]}
        assert by_name["sub"]["has_children"] is True
        (ws / "empty").mkdir()
        result = await get_tree(path="", depth=1, root="workspace")
        by_name = {c["name"]: c for c in result["children"]}
        assert by_name["empty"]["has_children"] is False

    async def test_depth_expands_children(self, ws) -> None:
        result = await get_tree(path="", depth=2, root="workspace")
        sub = next(c for c in result["children"] if c["name"] == "sub")
        assert [c["name"] for c in sub["children"]] == ["a.txt"]

    async def test_subdir_lazy_load(self, ws) -> None:
        result = await get_tree(path="sub", depth=1, root="workspace")
        assert result["path"] == "sub"
        assert [c["name"] for c in result["children"]] == ["a.txt"]

    async def test_skipped_directories_do_not_consume_prefetch_budget(
        self, ws: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        (ws / "sub" / "node_modules").mkdir()
        monkeypatch.setattr(ws_mod, "_TREE_MAX_ENTRIES", 1)
        result = await get_tree(path="", depth=1, root="workspace")
        sub = next(item for item in result["children"] if item["name"] == "sub")
        assert result["truncated"] is False
        assert [child["path"] for child in sub["children"]] == ["sub/a.txt"]

    async def test_subdir_named_like_workspace_keeps_its_path(self, ws: Path) -> None:
        nested = ws / ws.name
        nested.mkdir()
        (nested / "b.txt").write_text("nested", encoding="utf-8")
        result = await get_tree(path=ws.name, depth=1, root="workspace")
        assert result["path"] == ws.name
        assert [c["path"] for c in result["children"]] == [f"{ws.name}/b.txt"]
        opened = await read_file(path=result["children"][0]["path"], root="workspace")
        assert opened["content"] == "nested"

    async def test_top_level_not_limited_by_global_budget(self, tmp_path, monkeypatch) -> None:
        """请求目标的直接子级不受全局配额限制——浅层兄弟再多也不会吞掉深层分支。"""
        root = tmp_path / "ws2"
        root.mkdir()
        for i in range(10):
            (root / f"d{i}").mkdir()
            (root / f"d{i}" / "f.txt").write_text("x")
        ConfigManager.set("workspace_root", str(root))
        monkeypatch.setattr(ws_mod, "_TREE_MAX_ENTRIES", 3)
        result = await get_tree(path="", depth=2, root="workspace")
        # 10 个顶层目录全部可见（free 层），递归预取受配额截断
        assert len(result["children"]) == 10
        assert result["truncated"] is True

    async def test_single_dir_cap(self, tmp_path, monkeypatch) -> None:
        """单层目录超过 _DIR_MAX_CHILDREN 时截断并标记。"""
        root = tmp_path / "ws3"
        root.mkdir()
        for i in range(5):
            (root / f"f{i}.txt").write_text("x")
        ConfigManager.set("workspace_root", str(root))
        monkeypatch.setattr(ws_mod, "_DIR_MAX_CHILDREN", 3)
        result = await get_tree(path="", depth=1, root="workspace")
        assert len(result["children"]) == 3
        assert result["truncated"] is True

    async def test_not_found_returns_404(self, ws: Path) -> None:
        for path in ("nope", ws.name):
            with pytest.raises(HTTPException) as exc_info:
                await get_tree(path=path, depth=1, root="workspace")
            assert exc_info.value.status_code == 404


class TestMove:
    async def test_rename_file(self, ws) -> None:
        result = await move_entry(MoveRequest(src="b.txt", dst="b2.txt"))
        assert result["path"] == "b2.txt"
        assert (ws / "b2.txt").read_text() == "hi"
        assert not (ws / "b.txt").exists()

    async def test_move_into_dir(self, ws) -> None:
        result = await move_entry(MoveRequest(src="b.txt", dst="sub/b.txt"))
        assert result["path"] == "sub/b.txt"
        assert (ws / "sub" / "b.txt").exists()

    async def test_move_dir(self, ws) -> None:
        (ws / "target").mkdir()
        result = await move_entry(MoveRequest(src="sub", dst="target/sub"))
        assert result["path"] == "target/sub"
        assert (ws / "target" / "sub" / "a.txt").exists()

    async def test_dst_exists_conflict(self, ws) -> None:
        with pytest.raises(HTTPException) as exc_info:
            await move_entry(MoveRequest(src="b.txt", dst="bin.dat"))
        assert exc_info.value.status_code == 409

    async def test_src_missing_404(self, ws) -> None:
        with pytest.raises(HTTPException) as exc_info:
            await move_entry(MoveRequest(src="nope.txt", dst="x.txt"))
        assert exc_info.value.status_code == 404

    async def test_move_dir_into_itself_rejected(self, ws) -> None:
        with pytest.raises(HTTPException) as exc_info:
            await move_entry(MoveRequest(src="sub", dst="sub/inner"))
        assert exc_info.value.status_code == 400

    async def test_dst_parent_missing_404(self, ws) -> None:
        with pytest.raises(HTTPException) as exc_info:
            await move_entry(MoveRequest(src="b.txt", dst="ghost/b.txt"))
        assert exc_info.value.status_code == 404


class TestUpload:
    async def test_upload_file(self, ws) -> None:
        upload = UploadFile(file=io.BytesIO(b"hello upload"), filename="up.txt")
        result = await upload_file(file=upload, dir="", root="workspace")
        assert result["path"] == "up.txt"
        assert (ws / "up.txt").read_bytes() == b"hello upload"

    async def test_upload_into_subdir(self, ws) -> None:
        upload = UploadFile(file=io.BytesIO(b"x"), filename="n.bin")
        result = await upload_file(file=upload, dir="sub", root="workspace")
        assert result["path"] == "sub/n.bin"

    async def test_upload_conflict_409(self, ws) -> None:
        upload = UploadFile(file=io.BytesIO(b"x"), filename="b.txt")
        with pytest.raises(HTTPException) as exc_info:
            await upload_file(file=upload, dir="", root="workspace")
        assert exc_info.value.status_code == 409

    async def test_upload_oversize_413(self, ws, monkeypatch) -> None:
        monkeypatch.setattr(ws_mod, "_MAX_UPLOAD_BYTES", 4)
        upload = UploadFile(file=io.BytesIO(b"0123456789"), filename="big.bin")
        with pytest.raises(HTTPException) as exc_info:
            await upload_file(file=upload, dir="", root="workspace")
        assert exc_info.value.status_code == 413
        assert not (ws / "big.bin").exists()

    async def test_upload_bad_name_400(self, ws) -> None:
        upload = UploadFile(file=io.BytesIO(b"x"), filename=".secret")
        with pytest.raises(HTTPException) as exc_info:
            await upload_file(file=upload, dir="", root="workspace")
        assert exc_info.value.status_code == 400


class TestSearchFiles:
    """/workspace/search：文件名 + 内容匹配，root=project 时搜索项目根。"""

    async def test_name_and_content_hits(self, ws) -> None:
        (ws / "notes.md").write_text("包含关鍵词 anelf 的笔记", encoding="utf-8")
        (ws / "other.txt").write_text("无关内容", encoding="utf-8")
        result = await search_files(q="anelf", limit=30, root="workspace")
        hits = {h["path"]: h["match"] for h in result["files"]}
        assert hits["notes.md"] == "content"

    async def test_name_hit(self, ws) -> None:
        (ws / "anelf-report.txt").write_text("x")
        result = await search_files(q="anelf", limit=30, root="workspace")
        assert any(h["path"] == "anelf-report.txt" and h["match"] == "name" for h in result["files"])

    async def test_each_path_has_one_place_and_exact_names_beat_early_substrings(self, ws: Path) -> None:
        (ws / "old-budget.md.bak").write_text("x")
        (ws / "sub" / "budget.md").write_text("budget.md")
        (ws / "notes.txt").write_text("See budget.md")
        result = await search_files(q="budget.md", limit=3, root="workspace")
        assert [(hit["path"], hit["match"]) for hit in result["files"]] == [
            ("sub/budget.md", "name"), ("old-budget.md.bak", "name"), ("notes.txt", "content"),
        ]
        assert result["files"][-1]["snippet"] == "See budget.md"
        limited = await search_files(q="budget.md", limit=1, root="workspace")
        assert limited["files"] == result["files"][:1]

    async def test_relative_path_disambiguates_same_filename_without_content_reads(
        self, ws: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        (ws / "budget.md").write_text("old")
        (ws / "sub" / "budget.md").write_text("new")
        reads: list[Path] = []
        read = Path.read_text

        def tracked(path: Path, encoding: str, errors: str) -> str:
            reads.append(path)
            return read(path, encoding, errors)

        monkeypatch.setattr(Path, "read_text", tracked)
        for term in ("sub/budget", r"sub\budget.md", "./sub/BUDGET.md"):
            result = await search_files(q=term, limit=1, root="workspace")
            assert [hit["path"] for hit in result["files"]] == ["sub/budget.md"]
        assert reads == []

    async def test_project_root(self, ws, tmp_path, monkeypatch) -> None:
        proot = tmp_path / "proj"
        (proot / "pkg").mkdir(parents=True)
        (proot / "pkg" / "mod.py").write_text("raise SystemExit  # anelf-marker")
        monkeypatch.setattr(ws_mod, "project_root", lambda: str(proot))
        result = await search_files(q="anelf-marker", limit=30, root="project")
        assert any(h["path"] == "pkg/mod.py" for h in result["files"])
        # 项目根命中不应混入工作区文件
        assert all(not h["path"].startswith("sub") for h in result["files"])
