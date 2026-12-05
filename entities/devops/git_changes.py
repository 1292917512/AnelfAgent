"""按字面路径预览和还原项目文件。还原版本同时绑定 HEAD、索引和磁盘内容。"""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Literal

from pydantic import BaseModel

from core.file_utils import file_write_lock

from .project_git import Change, GitError, git, project_operation, status_records, text

RestoreTarget = Literal["index", "head"]
_PATCH_BYTES = 96 * 1024
_PATCH_LINES = 450
_DIFF = ("--no-renames", "--no-ext-diff", "--no-textconv", "--no-color", "--submodule=short")


class Patch(BaseModel):
    diff: str
    binary: bool
    truncated: bool
    additions: int
    removals: int


class Preview(BaseModel):
    change: Change
    version: str
    head: str | None
    staged: Patch | None
    unstaged: Patch | None
    targets: list[RestoreTarget]
    removes_file: bool


class CommitFile(BaseModel):
    path: str
    status: str


class RestoreResult(BaseModel):
    exists: bool
    refresh_dir: str


def _patch(raw: bytes) -> Patch:
    lines = text(raw[:_PATCH_BYTES]).splitlines(keepends=True)
    truncated = len(raw) > _PATCH_BYTES or len(lines) > _PATCH_LINES
    lines = lines[:_PATCH_LINES]
    # Count content only inside hunks, including lines whose content starts with ++ or --.
    in_hunk = False
    added = removed = 0
    for line in lines:
        if line.startswith("@@"):
            in_hunk = True
        elif in_hunk:
            added += line.startswith("+")
            removed += line.startswith("-")
    first_hunk = next((i for i, line in enumerate(lines) if line.startswith("@@")), len(lines))
    modes = [line for line in lines[:first_hunk] if line.startswith(("old mode ", "new mode "))]
    return Patch(diff="".join([*modes, *lines[first_hunk:]]), binary=any(line.startswith("Binary files ") for line in lines),
                 truncated=truncated, additions=added, removals=removed)


@contextmanager
def _regular_file(file: Path, info: os.stat_result) -> Iterator[BinaryIO]:
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(file, flags), "rb") as stream:
        if not stat.S_ISREG(info.st_mode) or not os.path.samestat(info, os.fstat(stream.fileno())):
            raise GitError("changed")
        yield stream


def _untracked(file: Path) -> Patch:
    if file.is_symlink():
        data = os.fsencode(os.readlink(file))
    else:
        with _regular_file(file, file.lstat()) as stream:
            data = stream.read(_PATCH_BYTES + 1)
    if b"\0" in data:
        return Patch(diff="", binary=True, truncated=False, additions=0, removals=0)
    lines = data[:_PATCH_BYTES].splitlines(keepends=True)
    raw = f"@@ -0,0 +1,{len(lines)} @@\n".encode() + b"".join(b"+" + line for line in lines)
    result = _patch(raw if data else b"")
    result.truncated |= len(data) > _PATCH_BYTES
    return result


def _git_patch(root: Path, *args: str) -> Patch:
    return _patch(git(root, *args, limit=_PATCH_BYTES + 1))


def _target(root: Path, path: str) -> Path:
    parts = path.split("/")
    if any(not part or part in {".", ".."} or part.casefold() == ".git" for part in parts):
        raise GitError("invalidPath", 400)
    if "\0" in path or (os.name == "nt" and ("\\" in path or ":" in path)):
        raise GitError("invalidPath", 400)
    return root.joinpath(*parts)


@dataclass
class _FileState:
    change: Change
    head: str | None
    targets: list[RestoreTarget]
    removes_file: bool
    version: str


def _state(root: Path, path: str, file: Path) -> _FileState:
    headers, changes, raw = status_records(root, path)
    change = changes.get(path)
    if change is None:
        raise GitError("changed")
    oid = headers[b"branch.oid"]
    head = None if oid == b"(initial)" else text(oid)
    digest = hashlib.sha256(raw)
    targets: list[RestoreTarget] = []
    intent_to_add = change.index == "." and change.worktree == "A"
    removes_file = change.index == "A" or intent_to_add
    if file.parent.resolve() != file.parent or len(changes) != 1:
        change.special = True
    if not change.special:
        try:
            info = file.lstat()
        except FileNotFoundError:
            info = None
        except NotADirectoryError:
            info = None
            change.special = True
        if info is not None:
            digest.update(str((info.st_mode, info.st_size, info.st_mtime_ns)).encode())
            if stat.S_ISLNK(info.st_mode):
                digest.update(os.fsencode(os.readlink(file)))
            elif stat.S_ISREG(info.st_mode) and (change.worktree != "?" or change.index != "."):
                with _regular_file(file, info) as stream:
                    while block := stream.read(256 * 1024):
                        digest.update(block)
            elif not stat.S_ISREG(info.st_mode):
                change.special = True
        if head and removes_file:
            entry = git(root, "ls-tree", "-z", head, "--", path)
            if entry.startswith(b"040000 "):
                change.special = True
    if not change.special:
        if change.worktree not in {".", "?"} and change.index != "D" and not intent_to_add:
            targets.append("index")
        if head and (change.index != "." or change.worktree != "?"):
            targets.append("head")
    return _FileState(change, head, targets, removes_file, digest.hexdigest())


def preview(root: Path, path: str) -> Preview:
    file = _target(root, path)
    state = _state(root, path, file)
    change = state.change
    staged = unstaged = None
    if not change.special:
        if change.index != ".":
            staged = _git_patch(root, "diff", "--cached", *_DIFF, "--", path)
        if change.worktree == "?":
            unstaged = _untracked(file)
        elif change.worktree != ".":
            unstaged = _git_patch(root, "diff", *_DIFF, "--", path)
    if state.targets and _state(root, path, file).version != state.version:
        raise GitError("changed")
    return Preview(change=change, version=state.version, head=state.head, targets=state.targets,
                   staged=staged, unstaged=unstaged, removes_file=state.removes_file)


def _existing_parent(file: Path) -> Path:
    return next(parent for parent in file.parents if parent.is_dir())


def restore(root: Path, path: str, target: RestoreTarget, version: str) -> RestoreResult:
    file = _target(root, path)
    with project_operation(root), file_write_lock(file):
        state = _state(root, path, file)
        if version != state.version:
            raise GitError("changed")
        if target not in state.targets:
            raise GitError("readOnly")
        before = _existing_parent(file)
        source = (f"--source={state.head}", "--staged") if target == "head" else ()
        git(root, "restore", *source, "--worktree", "--", path)
        after = _existing_parent(file)
        parent = before if after.is_relative_to(before) else after
        return RestoreResult(exists=os.path.lexists(file), refresh_dir="" if parent == root else parent.relative_to(root).as_posix())


def _commit_range(root: Path, oid: str) -> list[str]:
    parents = git(root, "rev-list", "--parents", "-1", oid, "--").split()
    if not parents or text(parents[0]) != oid:
        raise GitError("unknownCommit", 404)
    return [text(parents[1]), oid] if len(parents) > 1 else ["--root", oid]


def commit_files(root: Path, oid: str) -> list[CommitFile]:
    fields = git(root, "diff-tree", "-r", "--no-commit-id", "--no-renames", "--name-status", "-z",
                 *_commit_range(root, oid), "--").split(b"\0")
    return [CommitFile(path=text(fields[i + 1]), status=text(fields[i])) for i in range(0, len(fields) - 1, 2)]


def commit_patch(root: Path, oid: str, path: str) -> Patch:
    _target(root, path)
    return _git_patch(root, "diff-tree", "-r", "-p", "--no-commit-id", *_DIFF, *_commit_range(root, oid), "--", path)
