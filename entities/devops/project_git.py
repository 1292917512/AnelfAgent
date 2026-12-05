"""项目检出的 Git 状态、提交与上游跟踪信息。Git 输出以 NUL 分隔保留原始路径。"""

from __future__ import annotations

import os
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from pydantic import BaseModel

from core.host_protocol import HostLock


class GitError(Exception):
    def __init__(self, code: str, status: int = 409) -> None:
        super().__init__(code)
        self.code = code
        self.status = status


class Change(BaseModel):
    path: str
    index: str
    worktree: str
    special: bool = False


class Commit(BaseModel):
    oid: str
    subject: str
    timestamp: int


class Repository(BaseModel):
    branch: str | None
    head: Commit | None
    upstream: str | None
    remote: str | None
    upstream_oid: str | None
    ahead: int | None
    behind: int | None
    changes: list[Change]


def git(root: Path, *args: str, limit: int | None = None, fetch: bool = False) -> bytes:
    """在固定检出目录运行 Git；截断补丁只读入有界字节，抓取使用非交互凭据。"""
    if not (root / ".git").exists():
        raise GitError("notRepository", 404)
    env = os.environ.copy()
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
        env.pop(name, None)
    env.update(GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never", LC_ALL="C")
    try:
        with tempfile.TemporaryFile() as output:
            result = subprocess.run(
                ["git", "--no-optional-locks", "--literal-pathspecs", "-C", str(root), *args],
                stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL,
                env=env, timeout=45 if fetch else 20, check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if result.returncode:
                raise GitError("fetchFailed" if fetch else "gitFailed", 502 if fetch else 409)
            output.seek(0)
            return output.read() if limit is None else output.read(limit)
    except FileNotFoundError as exc:
        raise GitError("gitMissing", 503) from exc
    except subprocess.TimeoutExpired as exc:
        raise GitError("timedOut", 504) from exc


@contextmanager
def project_operation(root: Path) -> Iterator[None]:
    lock = HostLock(root / "logs" / "project-operation.lock")
    if not lock.acquire():
        raise GitError("busy")
    try:
        yield
    finally:
        lock.release()


def text(raw: bytes) -> str:
    return raw.decode("utf-8", errors="replace")


def status_records(root: Path, path: str | None = None) -> tuple[dict[bytes, bytes], dict[str, Change], bytes]:
    args = ("--", path) if path is not None else ()
    raw = git(root, "status", "--porcelain=v2", "--branch", "--no-ahead-behind",
              "--no-renames", "--untracked-files=all", "--ignore-submodules=none", "-z", *args)
    headers: dict[bytes, bytes] = {}
    files: dict[str, Change] = {}
    for record in raw.split(b"\0"):
        if record.startswith(b"# "):
            key, _, value = record[2:].partition(b" ")
            headers[key] = value
        elif record.startswith(b"? "):
            name = text(record[2:]).removesuffix("/")
            if name in files:  # A staged deletion can coexist with an untracked replacement.
                files[name].worktree = "?"
            else:
                files[name] = Change(path=name, index=".", worktree="?", special=record.endswith(b"/"))
        elif record.startswith((b"1 ", b"u ")):
            unmerged = record.startswith(b"u ")
            fields = record.split(b" ", 10 if unmerged else 8)
            name = text(fields[-1])
            xy = text(fields[1])
            files[name] = Change(path=name, index=xy[0], worktree=xy[1],
                                 special=unmerged or fields[2].startswith(b"S") or b"160000" in fields[3:6])
    return headers, files, raw


def _commits(root: Path, revision: str, count: int, offset: int = 0) -> list[Commit]:
    raw = git(root, "log", "--no-show-signature", "-z", "--format=%H%x00%ct%x00%s", "-n", str(count),
              f"--skip={offset}", revision, "--")
    fields = raw.split(b"\0")
    return [Commit(oid=text(fields[i]), timestamp=int(fields[i + 1]), subject=text(fields[i + 2]))
            for i in range(0, len(fields) - 2, 3)]


def history(root: Path, base: str, tip: str, offset: int, limit: int) -> list[Commit]:
    """基于快照中的两个提交分页读取单方独有提交。"""
    return _commits(root, f"{base}..{tip}", limit, offset)


def _tracking(root: Path, branch: str | None) -> tuple[str, str, str, str] | None:
    if not branch:
        return None
    fmt = "%(refname)%00%(upstream)%00%(upstream:short)%00%(upstream:remotename)%00%(upstream:remoteref)"
    ref = f"refs/heads/{branch}"
    # An unborn branch can still have an existing child ref matching the pattern.
    raw = git(root, "for-each-ref", "--format=" + fmt, ref)
    for line in raw.splitlines():
        name, tracking_ref, short, remote, source = map(text, line.split(b"\0"))
        if name == ref and tracking_ref and remote and source:
            return tracking_ref, short, remote, source
    return None


def repository(root: Path) -> Repository:
    headers, files, _ = status_records(root)
    branch = text(headers[b"branch.head"])
    branch_name = None if branch == "(detached)" else branch
    head_oid = headers[b"branch.oid"]
    head = _commits(root, text(head_oid), 1)[0] if head_oid != b"(initial)" else None
    tracking = _tracking(root, branch_name)
    upstream_oid = None
    ahead = behind = None
    if tracking and head:
        tracked = git(root, "for-each-ref", "--format=%(refname)%00%(objectname)", tracking[0])
        for line in tracked.splitlines():
            ref, oid = map(text, line.split(b"\0"))
            if ref == tracking[0]:
                upstream_oid = oid
                break
        if upstream_oid:
            if upstream_oid == head.oid:
                ahead = behind = 0
            else:
                ahead, behind = map(int, git(root, "rev-list", "--left-right", "--count",
                                            f"{head.oid}...{upstream_oid}", "--").split())
    return Repository(branch=branch_name, head=head, upstream=tracking[1] if tracking else None,
                      remote=tracking[2] if tracking and tracking[2] != "." else None,
                      upstream_oid=upstream_oid, ahead=ahead, behind=behind, changes=list(files.values()))


def fetch_upstream(root: Path) -> Repository:
    with project_operation(root):
        headers, _, _ = status_records(root)
        tracking = _tracking(root, text(headers[b"branch.head"]))
        if not tracking:
            raise GitError("noUpstream")
        tracking_ref, _, remote, source = tracking
        if remote == ".":
            raise GitError("noRemote")
        if not tracking_ref.startswith("refs/remotes/"):
            raise GitError("unsupportedRef")
        git(root, "fetch", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head",
            "--", remote, f"+{source}:{tracking_ref}", fetch=True)
        return repository(root)
