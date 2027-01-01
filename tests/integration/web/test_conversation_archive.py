"""会话目录与阅读页共用真实存储，检索与翻页按相同的时间边界解释。"""

from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from agent.messages import build_session_scope_id
from agent.messages.media import media_reference
from agent.storage.sqlite_backend import SqliteBackend
from core.path import ConfigPaths, upload_url_for
from core.tags import tag_label
from web.routers.chat import router as chat_router
from web.routers.memory import router


async def test_archive_search_excerpt_and_chronological_cursor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = SqliteBackend(str(tmp_path / "archive.sqlite3"))
    monkeypatch.setattr("services.memory.require_runtime", lambda: SimpleNamespace(data_center=SimpleNamespace(sqlite=store)))
    app = FastAPI()
    app.include_router(router)
    scope = {"scope_type": "group", "scope_id": "qa:笔记 & A/42"}
    second = 1_788_000_000
    stamp = second * 1_000_000_000
    try:
        for delta, content in [
            (5, "较早的 25%_OK"), (9, "同纳秒 25%_ok"), (9, "[uid:17]" + "长" * 300 + "25%_OK"),
            (2, "后补录 25%_ok"), (12, "    25abcOK"), (1_000_000_000, "次日 25%_ok"),
        ]:
            await store.append_conversation(**scope, role="user", ts_ns=stamp + delta, content=content)
        await store.append_conversation(scope_type="user", scope_id=scope["scope_id"], role="user",
                                        ts_ns=stamp + 20, content="另一个会话")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            scopes = (await client.get("/memory/conversations/scopes", params={"q": "25%_ok", "limit": 2})).json()
            assert [(s["scope_type"], s["count"], s["preview"]) for s in scopes] == [("group", 5, "次日 25%_ok")]
            by_id = (await client.get("/memory/conversations/scopes", params={"q": "笔记", "limit": 1, "offset": 1})).json()
            assert [(s["scope_type"], s["count"]) for s in by_id] == [("user", 1)]
            assert "preview" not in (await store.list_conversation_scopes())[0]

            filters = {**scope, "q": "25%_ok", "limit": 2, "ts_from": second, "ts_until": second + 1}
            recent = (await client.get("/memory/conversations", params=filters)).json()
            assert [r["id"] for r in recent] == [2, 3]
            assert recent[1]["display_content"].endswith("25%_OK") and recent[1]["content"].startswith("[uid:17]")
            assert recent[0]["cursor_ts"] == str(stamp + 9)
            older = (await client.get("/memory/conversations", params={
                **filters, "before_ts_ns": recent[0]["cursor_ts"], "before_id": recent[0]["id"],
            })).json()
            assert [r["id"] for r in older] == [4, 1]
            context = (await client.get("/memory/conversations/3/context", params=scope)).json()
            assert [r["id"] for r in context] == [1, 2, 3, 5, 6]
            assert context[2]["display_content"] == recent[1]["display_content"]
            assert context[3]["content"].startswith("    ") and "display_content" not in context[3]
            assert (await client.get("/memory/conversations/3/context", params={**scope, "scope_type": "user"})).json() == []
    finally:
        await store.close()


async def test_upload_projection_for_history_and_archive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = SqliteBackend(str(tmp_path / "history.sqlite3"))
    runtime = SimpleNamespace(data_center=SimpleNamespace(sqlite=store))
    monkeypatch.setattr("services.memory.require_runtime", lambda: runtime)
    monkeypatch.setattr("services.chat.get_runtime", lambda: runtime)
    app = FastAPI()
    app.include_router(router, prefix="/api")
    app.include_router(chat_router, prefix="/api")
    scope = {"scope_type": "user", "scope_id": build_session_scope_id("webui", "web_user", "")}
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            uploads = tmp_path / "uploads"
            monkeypatch.setattr(ConfigPaths, "UPLOAD_DIR", str(uploads))
            monkeypatch.setattr("web.routers.chat._UPLOAD_DIR", uploads)
            filename = "1788000000000_示例 [2].png"
            picture = (uploads / "image" / filename).as_posix()
            url = upload_url_for("image", filename)
            body = "\n".join([
                "引用示例 `[name:正文]`", media_reference("image", picture),
                media_reference("voice", (tmp_path / "audio" / "external.mp3").as_posix()),
                media_reference("file", "https://example.test/file?sig=secret"),
            ])
            original = tag_label("uid", "7") + "\n" + body
            await store.append_conversation(**scope, role="user", ts_ns=1_788_000_000_000_000_000, content=original)
            row = (await client.get("/api/memory/conversations", params={**scope, "limit": 1})).json()[0]
            assert row["content"] == original and row["display_content"].strip() == body
            assert row["uploads"] == {picture: {"media_type": "image", "url": url, "caption": "示例 [2].png"}}
            assert not uploads.exists()
            uploaded = tag_label("file", picture) + "\n" + media_reference("image", picture)
            await store.append_conversation(**scope, role="user", ts_ns=1_788_000_001_000_000_000, content=uploaded)
            item = (await client.get("/api/chat/history")).json()[-1]
            assert item["content"] == ""
            assert item["attachments"] == [row["uploads"][picture]]
            assert (await client.get("/api/chat/chats")).json()["chats"][0]["title"] == "示例 [2].png"
            assert (await client.get(url)).status_code == 404
            Path(picture).parent.mkdir(parents=True)
            Path(picture).write_bytes(b"test file")
            assert (await client.get(url)).content == b"test file"
    finally:
        await store.close()
