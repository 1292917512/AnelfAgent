"""记忆文件 API 的索引路径与数据目录契约。"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from web.server import create_app


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("agent.memory.notes._memory_dir", tmp_path)
    (tmp_path / "heartbeat.md").write_text("### 心跳\n- 已执行检查\n", encoding="utf-8")
    with TestClient(create_app()) as client:
        yield client


def test_heartbeat_log_uses_memory_index_path(client: TestClient) -> None:
    response = client.get("/api/memory/files/content", params={"path": "memory/heartbeat.md"})
    assert response.status_code == 200
    assert "已执行检查" in response.json()["content"]


@pytest.mark.parametrize("path", ["config/memory/heartbeat.md", "memory/../outside.md", "memory/data.db"])
def test_invalid_paths_are_client_errors(client: TestClient, path: str) -> None:
    response = client.get("/api/memory/files/content", params={"path": path})
    assert response.status_code == 400
    response = client.put("/api/memory/files/content", json={"path": path, "content": "invalid", "expected_revision": "invalid"})
    assert response.status_code == 400


def test_missing_log_has_empty_content(client: TestClient) -> None:
    response = client.get("/api/memory/files/content", params={"path": "memory/missing.md"})
    assert response.status_code == 200
    assert response.json()["content"] == "" and response.json()["revision"]


def test_document_index_failure_is_reported_and_upload_removed(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    docs = tmp_path / "docs"
    monkeypatch.setattr("services.memory.require_runtime", lambda: SimpleNamespace(
        memory_store=SimpleNamespace(docs_root=docs), embedder=None,
    ))
    monkeypatch.setattr("agent.memory.memory_sync.index_single_file", AsyncMock(side_effect=RuntimeError("write failed")))
    response = client.post("/api/memory/documents/upload", files={"file": ("test.pdf", b"invalid", "application/pdf")})
    assert response.status_code == 200
    assert "error" in response.json()
    assert not list(docs.iterdir())


def test_document_upload_enforces_limits_before_indexing(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    docs = tmp_path / "docs"
    index = AsyncMock(return_value=1)
    monkeypatch.setattr("services.memory._DOC_MAX_SIZE", 300_000)
    monkeypatch.setattr("services.memory.require_runtime", lambda: SimpleNamespace(
        memory_store=SimpleNamespace(docs_root=docs), embedder=None,
    ))
    monkeypatch.setattr("agent.memory.memory_sync.index_single_file", index)
    url = "/api/memory/documents/upload"
    for data in (b"", b"x" * 300_001):
        assert "error" in client.post(url, files={"file": ("file.txt", data)}).json()
    file = ("file", ("file.txt", b"x"))
    for extra in (file, ("extra", (None, "unused"))):
        assert client.post(url, files=[file, extra]).status_code == 400
    assert not list(docs.iterdir())
    index.assert_not_awaited()
    data = b"x" * 300_000
    result = client.post(url, files={"file": ("file.txt", data)}).json()
    assert result["size"] == len(data) and result["chunks"] == 1
    assert (docs / Path(result["path"]).name).read_bytes() == data
    index.assert_awaited_once()


def test_document_lifecycle_uses_one_bound_directory(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent.memory.memory_store import MemoryStore
    from core.path import ConfigPaths

    other = tmp_path / "unrelated"
    monkeypatch.setattr(ConfigPaths, "UPLOAD_DIR", str(other))
    notes = tmp_path / "notes"
    notes.mkdir()
    (notes / "bound.md").write_text("boundnotebook", encoding="utf-8")
    store = MemoryStore(str(tmp_path / "library.sqlite"), notes_root=notes, uploads_root=tmp_path / "owned")
    monkeypatch.setattr("services.memory.require_runtime", lambda: SimpleNamespace(memory_store=store, embedder=None))
    assert client.portal is not None
    docs = "/api/memory/documents"
    try:
        response = client.post(docs + "/upload", files={"file": ("sample.txt", b"blueharbor")})
        result = response.json()
        assert result["ok"] and result["chunks"] == 1
        name = Path(result["path"]).name
        file = tmp_path / "owned" / "docs" / name
        assert file.is_file() and not other.exists()
        assert client.get(docs + "/content", params={"name": name}).content == b"blueharbor"
        assert client.portal.call(store.search_unified, "blueharbor")
        file.write_bytes(b"\xff")
        assert client.post("/api/memory/index/resync").json()["failed"] == 1
        status = client.get("/api/memory/index/status").json()
        assert status["stale_files"] == 1 and status["files"] == 2
        assert client.portal.call(store.search_unified, "boundnotebook")[0].path == "memory/bound.md"
        assert client.get(docs).json()[0]["stale"]
        assert not client.portal.call(store.search_unified, "blueharbor")
        file.write_bytes(b"jadecoil")
        assert client.post("/api/memory/index/resync").json()["failed"] == 0
        assert not client.get(docs).json()[0]["stale"]
        assert client.portal.call(store.search_unified, "jadecoil")
        assert client.delete(docs, params={"path": result["path"]}).json()["ok"]
        assert not file.exists() and not other.exists() and not client.get(docs).json()
        assert client.get(docs + "/content", params={"name": name}).status_code == 404
    finally:
        client.portal.call(store.close)


def test_goal_terminal_cleanup_exposes_auditable_destination(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent.memory.memory_store import MemoryStore

    store = MemoryStore(str(tmp_path / "goals.sqlite3"))
    monkeypatch.setattr("services.memory.require_runtime", lambda: SimpleNamespace(memory_store=store))
    assert client.portal is not None
    try:
        created = client.post("/api/memory/goals", json={"title": "API 目标", "steps": ["执行"]})
        assert created.status_code == 200
        goal = created.json()
        path = f"/api/memory/goals/{goal['goal_id']}"
        assert client.put(path, json={"title": "缺版本"}).status_code == 422
        edited_steps = [{**goal["steps"][0], "status": "in_progress", "note": "已准备"}]
        edited = client.put(path, json={"steps": edited_steps, "expected_version": goal["version"]})
        assert edited.status_code == 200
        assert edited.json()["steps"][0]["content"] == "执行"
        assert edited.json()["steps"][0]["step_id"] == goal["steps"][0]["step_id"]
        assert client.put(path, json={"title": "过期编辑", "expected_version": goal["version"]}).status_code == 409
        goal = edited.json()
        response = client.put(f"/api/memory/goals/{goal['goal_id']}", json={"status": "completed", "expected_version": goal["version"]})
        assert response.status_code == 200 and response.json()["status"] == "completed"
        assert client.get("/api/memory/goals").json()["total"] == 0
        archived = client.get("/api/memory/goals", params={"include_archived": True}).json()["goals"]
        assert archived == [response.json()] and archived[0]["archive_reason"] == "explicit_completed"
        timeline = client.get("/api/memory/timeline", params={"memory_id": goal["memory_id"]})
        assert timeline.status_code == 200
        events = timeline.json()["items"]
        archive = next(item for item in events if item["action"] == "archive")
        assert archive["data"]["goal_id"] == goal["goal_id"]
        assert archive["data"]["destination"] == "archived"
        assert archive["data"]["reason"] == "explicit_completed"
        receipt = client.get(path)
        assert receipt.status_code == 200 and receipt.json()["archived"]
        assert receipt.json()["steps"] == edited_steps
        assert client.post(path + "/restore", json={"expected_version": goal["version"]}).status_code == 409
        assert client.post(path + "/restore", json={"expected_version": archived[0]["version"]}).status_code == 200
        restored = client.get(path).json()
        assert not restored["archived"] and restored["steps"] == edited_steps
        assert client.delete(path).status_code == 428
        assert client.delete(path, params={"expected_version": restored["version"]}).json()["ok"]
        deletion = client.get(path).json()
        assert deletion["deleted"] and deletion["destination"] == "deleted"
    finally:
        client.portal.call(store.close)

@pytest.mark.parametrize("main", [False, True])
def test_note_writes_bind_path_revision_and_keep_stale_drafts_off_disk(client: TestClient, main: bool) -> None:
    path = "memory/memory.md" if main else "memory/events/2026-01-02.md"
    url = "/api/memory/notes" if main else "/api/memory/files/content"
    params = {} if main else {"path": path}
    original = client.get(url, params=params).json()
    body = {**params, "content": "first writer", "expected_revision": original["revision"]}
    assert client.put(url, json={**params, "content": ""}).status_code == 428
    saved = client.put(url, json=body)
    assert saved.status_code == 200
    revision = saved.json()["revision"]
    assert revision != original["revision"]
    assert client.put(url, json={**body, "content": "stale draft"}).status_code == 409
    assert client.get(url, params=params).json()["content"] == "first writer"
    other = client.get("/api/memory/files/content", params={"path": "memory/other.md"}).json()
    assert client.put(url, json={**body, "expected_revision": other["revision"]}).status_code == 409
    emptied = client.put(url, json={**body, "content": "", "expected_revision": revision})
    assert emptied.status_code == 200 and emptied.json()["revision"] != original["revision"]
    if not main:
        assert client.delete("/api/memory/files", params={**params, "expected_revision": revision}).status_code == 409
        assert client.delete("/api/memory/files", params={**params, "expected_revision": emptied.json()["revision"]}).is_success
        assert client.put(url, json={**body, "expected_revision": emptied.json()["revision"]}).status_code == 409
