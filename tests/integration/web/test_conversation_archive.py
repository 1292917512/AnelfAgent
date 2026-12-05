"""会话目录与阅读页共用真实存储，检索与翻页按相同的时间边界解释。"""

from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from agent.storage.sqlite_backend import SqliteBackend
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
