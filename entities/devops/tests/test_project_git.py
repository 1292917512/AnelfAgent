"""临时真实仓库覆盖索引、工作区、上游和 HTTP 还原契约。"""

import os
import subprocess
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.host_protocol import HostLock
from entities.devops.git_changes import commit_files, commit_patch, preview, restore
from entities.devops.git_router import git_router
from entities.devops.project_git import GitError, fetch_upstream, history, repository


def run(repo: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, encoding="utf-8")
    return result.stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    run(root, "init", "-b", "topic")
    run(root, "config", "user.email", "test@example.invalid")
    run(root, "config", "user.name", "Test")
    run(root, "config", "core.autocrlf", "false")
    (root / ".gitignore").write_text("logs/\n", encoding="utf-8")
    (root / "tracked.txt").write_bytes(b"original\n")
    run(root, "add", ".")
    run(root, "commit", "-m", "base")
    return root


def test_selected_path_and_index_restore_with_optimistic_check(repo: Path) -> None:
    file = repo / "tracked.txt"
    file.write_bytes(b"staged\n")
    run(repo, "add", "tracked.txt")
    file.write_bytes(b"edited\n")
    other = repo / "untouched.md"
    other.write_bytes(b"keep me\n")
    entry = preview(repo, file.name)
    assert entry.staged and "+staged" in entry.staged.diff
    assert entry.unstaged and "+edited" in entry.unstaged.diff
    assert entry.targets == ["index", "head"]
    original_stat = file.stat()
    file.write_bytes(b"newest\n")
    os.utime(file, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
    with pytest.raises(GitError, match="changed"):
        restore(repo, file.name, "head", entry.version)
    assert file.read_bytes() == b"newest\n"
    assert restore(repo, file.name, "index", preview(repo, file.name).version).exists
    assert file.read_bytes() == b"staged\n"
    assert run(repo, "show", ":tracked.txt") == "staged"
    assert restore(repo, file.name, "head", preview(repo, file.name).version).exists
    assert file.read_bytes() == b"original\n"
    assert run(repo, "show", ":tracked.txt") == "original"
    assert other.read_bytes() == b"keep me\n"


def test_literal_names_deletions_and_read_only_untracked(repo: Path) -> None:
    exotic = "-说明 [a] #.txt"
    (repo / exotic).write_bytes(b"literal\n")
    run(repo, "--literal-pathspecs", "add", "--", exotic)
    other = repo / "-说明 a #.txt"
    other.write_bytes(b"do not remove")
    detail = preview(repo, exotic)
    assert detail.removes_file and detail.targets == ["head"]
    assert not restore(repo, exotic, "head", detail.version).exists
    assert other.read_bytes() == b"do not remove"
    readonly = preview(repo, other.name)
    assert readonly.targets == [] and readonly.unstaged and "+do not remove" in readonly.unstaged.diff
    with pytest.raises(GitError, match="readOnly"):
        restore(repo, other.name, "head", readonly.version)
    run(repo, "rm", "tracked.txt")
    (repo / "tracked.txt").write_bytes(b"replacement")
    deleted = preview(repo, "tracked.txt")
    assert deleted.change.index == "D" and deleted.change.worktree == "?"
    assert deleted.staged and "-original" in deleted.staged.diff
    assert deleted.unstaged and "+replacement" in deleted.unstaged.diff
    assert restore(repo, "tracked.txt", "head", deleted.version).exists
    assert (repo / "tracked.txt").read_bytes() == b"original\n"


def test_refresh_diverged_branch_and_inspect_remote_commit(repo: Path, tmp_path: Path) -> None:
    remote = tmp_path / "team.git"
    run(tmp_path, "init", "--bare", str(remote))
    run(repo, "remote", "add", "team", str(remote))
    run(repo, "push", "-u", "team", "topic:release")
    peer = tmp_path / "peer"
    run(tmp_path, "clone", "-b", "release", str(remote), str(peer))
    name = "remote change.txt"
    (peer / name).write_bytes(b"remote version\n")
    run(peer, "add", name)
    run(peer, "-c", "user.name=Peer", "-c", "user.email=peer@example.invalid", "commit", "-m", "upstream edit")
    run(peer, "push")
    run(repo, "commit", "--allow-empty", "-m", "local edit")
    (repo / "tracked.txt").write_bytes(b"keep disk changes\n")
    old = repository(repo)
    assert old.ahead == 1 and old.behind == 0 and old.head
    current = fetch_upstream(repo)
    assert current.head == old.head
    assert (current.branch, current.upstream, current.ahead, current.behind) == ("topic", "team/release", 1, 1)
    assert current.head and current.upstream_oid
    outgoing = history(repo, current.upstream_oid, current.head.oid, 0, 1)
    incoming = history(repo, current.head.oid, current.upstream_oid, 0, 1)
    assert outgoing[0].subject == "local edit" and incoming[0].subject == "upstream edit"
    assert history(repo, current.head.oid, current.upstream_oid, 1, 1) == []
    oid = incoming[0].oid
    assert [(f.path, f.status) for f in commit_files(repo, oid)] == [(name, "A")]
    assert "+remote version" in commit_patch(repo, oid, name).diff
    assert commit_files(repo, current.head.oid) == []
    assert (repo / "tracked.txt").read_bytes() == b"keep disk changes\n"
    run(repo, "merge", "--no-edit", oid)
    merge_oid = run(repo, "rev-parse", "HEAD")
    assert [f.path for f in commit_files(repo, merge_oid)] == [name]
    assert "+remote version" in commit_patch(repo, merge_oid, name).diff


def test_missing_history_and_detached_states(repo: Path, tmp_path: Path) -> None:
    root_commit = run(repo, "rev-parse", "HEAD")
    assert "tracked.txt" in [f.path for f in commit_files(repo, root_commit)]
    assert "+original" in commit_patch(repo, root_commit, "tracked.txt").diff
    assert repository(repo).upstream is None
    run(repo, "branch", "local-base")
    run(repo, "branch", "--set-upstream-to=local-base")
    tracking = repository(repo)
    assert tracking.upstream == "local-base" and tracking.remote is None and tracking.ahead == 0
    with pytest.raises(GitError, match="noRemote"):
        fetch_upstream(repo)
    run(repo, "checkout", "--detach")
    detached = repository(repo)
    assert detached.head and detached.branch is None and detached.behind is None
    run(tmp_path, "init", "-b", "new-branch")
    unborn = repository(tmp_path)
    assert unborn.head is None and unborn.branch == "new-branch" and unborn.ahead is None
    with pytest.raises(GitError, match="noUpstream"):
        fetch_upstream(repo)


def test_http_conflict_guards_and_preview_limits(repo: Path) -> None:
    app = FastAPI()
    app.include_router(git_router(repo))
    with TestClient(app) as client:
        file = repo / "tracked.txt"
        file.write_bytes(b"line\n" * 5000)
        version = client.get("/git/preview", params={"path": file.name}).json()
        assert version["unstaged"]["truncated"]
        assert version["unstaged"]["additions"] < 500
        body = {"path": file.name, "target": "head", "version": version["version"]}
        lock = HostLock(repo / "logs/project-operation.lock")
        assert lock.acquire()
        try:
            assert client.post("/git/restore", json=body).json()["detail"] == "busy"
        finally:
            lock.release()
        file.write_bytes(b"\0binary")
        response = client.post("/git/restore", json=body)
        assert response.status_code == 409 and response.json()["detail"] == "changed"
        assert client.get("/git/preview", params={"path": file.name}).json()["unstaged"]["binary"]
        assert client.get("/git/preview", params={"path": "../outside.txt"}).status_code == 400
        assert client.get("/git/commit/files", params={"oid": "--all"}).status_code == 422
        assert client.post("/git/restore", json={**body, "path": ".git/config"}).status_code == 400
        assert file.read_bytes() == b"\0binary"


def test_recreated_directory_signals_its_surviving_parent(repo: Path) -> None:
    name = "nested/deeper/file.txt"
    file = repo / name
    file.parent.mkdir(parents=True)
    file.write_bytes(b"keep\n")
    run(repo, "add", name)
    run(repo, "commit", "-m", "nested file")
    run(repo, "rm", name)
    assert not (repo / "nested").exists()
    result = restore(repo, name, "head", preview(repo, name).version)
    assert result.exists and result.refresh_dir == "" and file.read_bytes() == b"keep\n"


def test_merge_conflict_and_embedded_checkout_are_read_only(repo: Path) -> None:
    run(repo, "switch", "-c", "other")
    file = repo / "tracked.txt"
    file.write_bytes(b"other\n")
    run(repo, "commit", "-am", "other")
    run(repo, "switch", "topic")
    file.write_bytes(b"topic\n")
    run(repo, "commit", "-am", "topic")
    with pytest.raises(subprocess.CalledProcessError):
        run(repo, "merge", "other")
    conflict = preview(repo, file.name)
    assert conflict.change.special and not conflict.targets
    with pytest.raises(GitError, match="readOnly"):
        restore(repo, file.name, "head", conflict.version)
    assert "<<<<<<<" in file.read_text()
    run(repo, "clone", "--no-local", str(repo), "nested")
    embedded = preview(repo, "nested")
    assert embedded.change.special and not embedded.targets
    assert run(repo / "nested", "status", "--short") == ""


def test_untracked_symlink_previews_the_link_itself(repo: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"external content")
    try:
        (repo / "linked.txt").symlink_to(outside)
    except OSError:
        pytest.skip("This filesystem does not allow symlinks")
    detail = preview(repo, "linked.txt")
    assert detail.unstaged and "outside.txt" in detail.unstaged.diff
    assert "external content" not in detail.unstaged.diff and not detail.targets
