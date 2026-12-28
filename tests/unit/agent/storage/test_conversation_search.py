"""历史对话批量检索的窗口、证据和跨频道隔离。"""

from __future__ import annotations

import pytest

from agent.memory.memory_utils import pack_embedding


async def test_vector_search_keeps_scope_and_time_window_and_ignores_invalid_vectors(sqlite):
    rows = [
        ("qq:42", "最新地址南京", 1, pack_embedding([1., 0.])),
        ("qq:42", "旧地址北京", 2, pack_embedding([.8, .6])),
        ("telegram:42", "其他频道私事", 3, pack_embedding([1., 0.])),
        ("qq:42#other", "其他子会话", 4, pack_embedding([1., 0.])),
        ("qq:42", "损坏向量", 5, b"x"),
        ("qq:42", "非有限向量", 6, pack_embedding([float("nan"), 1.])),
        ("qq:42", "其他模型维度", 7, pack_embedding([1., 0., 0.])),
        ("qq:42", "窗口内最近消息", 8, pack_embedding([1., 0.])),
    ]
    for scope, content, ts, _ in rows:
        await sqlite.append_conversation(scope_type="user", scope_id=scope, role="user", content=content, ts_ns=ts)
    async with sqlite._write_tx() as db:
        await db.executemany("UPDATE conversation_messages SET embedding_blob=? WHERE content=?",
                             [(blob, content) for _, content, _, blob in rows])
        await db.commit()
    results = await sqlite.search_conversation_vector("user", "qq:42", [1., 0.], skip_recent=1, min_score=0)
    assert [r["content"] for r in results] == ["最新地址南京", "旧地址北京"]
    assert [r["score"] for r in results] == pytest.approx([1., .8])
    assert [r["ts_ns"] for r in results] == [1, 2]
    other = await sqlite.search_conversation_vector("user", "telegram:42", [1., 0.], skip_recent=0)
    assert [r["content"] for r in other] == ["其他频道私事"]
    await sqlite.close()
    assert [r["content"] for r in await sqlite.search_conversation_vector(
        "user", "qq:42", [1., 0.], skip_recent=1, min_score=0)] == ["最新地址南京", "旧地址北京"]


@pytest.mark.parametrize("mode", ["vector", "keyword"])
async def test_search_skips_exactly_the_newest_rows_at_the_same_timestamp(sqlite, mode):
    db = await sqlite._get_db()
    await db.executemany(
        "INSERT INTO conversation_messages(scope_type,scope_id,role,content,ts_ns,embedding_blob) "
        "VALUES ('user','qq:1','user',?,100,?)",
        [("计划" + name, pack_embedding([1., 0.])) for name in ("早期", "旧版", "当轮")],
    )
    await db.commit()
    if mode == "vector":
        hits = await sqlite.search_conversation_vector("user", "qq:1", [1., 0.], skip_recent=1)
    else:
        hits = await sqlite.search_conversation_keyword("user", "qq:1", ["计划"], skip_recent=1)
    assert [r["content"] for r in hits] == ["计划旧版", "计划早期"]


async def test_keyword_search_treats_identifier_as_literal(sqlite):
    for text in ("使用 build_alpha", "使用 buildXalpha", "使用 build%alpha"):
        await sqlite.append_conversation(scope_type="user", scope_id="qq:1", role="user", content=text)
    for token in ("build_alpha", "build%alpha"):
        hits = await sqlite.search_conversation_keyword("user", "qq:1", [token], skip_recent=0)
        assert [r["content"] for r in hits] == ["使用 " + token]


async def test_global_search_matches_literals_across_channels_and_breaks_time_ties(sqlite):
    for scope, value in (("qq:42", "build_25%"), ("telegram:42", "buildX250"), ("webui:42#work", "BUILD_25%")):
        await sqlite.append_conversation(scope_type="user", scope_id=scope, role="user", content=value, ts_ns=73)
    hits = await sqlite.search_conversation_global("build_25%")
    assert [hit["scope_id"] for hit in hits] == ["webui:42#work", "qq:42"]
    assert await sqlite.search_conversation_global("build_25%", limit=1) == hits[:1]


async def test_automatic_search_excludes_replaced_versions_in_both_indexes(sqlite):
    from agent.messages import build_scope_id
    from agent.messages.revision import MessageRevision

    room, other = (build_scope_id(channel, "42") for channel in ("qq", "telegram"))

    async def write(scope, text, ts, action=None):
        revision = MessageRevision(action=action, event_id=f"action-{ts}") if action else None
        row = await sqlite.insert_conversation(
            scope_type="group", scope_id=scope, content=text, role="user", message_id="a",
            source_ts_ns=ts, revision=revision,
        )
        assert row
        async with sqlite._write_tx() as db:
            await db.execute("UPDATE conversation_messages SET embedding_blob=? WHERE id=?",
                             (pack_embedding([1., 0.]), row))
        return row

    async def automatic(scope):
        literal = await sqlite.search_conversation_keyword(
            "group", scope, ["海棠"], skip_recent=0, visible_only=True, scan_limit=50,
        )
        vector = await sqlite.search_conversation_vector(
            "group", scope, [1., 0.], skip_recent=0, visible_only=True,
        )
        assert [r["id"] for r in vector if "海棠" in r["content"]] == [r["id"] for r in literal]
        return [r["content"] for r in literal]

    await write(room, "海棠周五", 1)
    await write(other, "海棠周日", 1)
    await write(room, "海棠周六", 4, "edit")
    await write(room, "海棠周一", 2, "edit")
    assert await automatic(room) == ["海棠周六"]
    await write(room, "已撤回", 5, "recall")
    await write(room, "海棠周二", 6, "edit")
    assert await automatic(room) == []
    assert await automatic(other) == ["海棠周日"]
    assert len(await sqlite.search_conversation_keyword("group", room, ["海棠"], skip_recent=0)) == 4


async def test_automatic_keyword_limits_before_matching_and_checks_row_source(sqlite):
    from agent.messages import build_scope_id

    sid = build_scope_id("qq", "42")
    first = await sqlite.insert_conversation(scope_type="group", scope_id=sid, content="海棠%", role="user")
    second = await sqlite.insert_conversation(scope_type="group", scope_id=sid, content="海棠X", role="user")

    async def search(limit, words, row_id=0, skip=frozenset()):
        return await sqlite.search_conversation_keyword("group", sid, words, skip_recent=0, visible_only=True,
                                                        scan_limit=limit, exclude_ids=skip, row_id=row_id)
    assert not await search(1, ["海棠%"])
    assert [r["id"] for r in await search(2, ["海棠%"])] == [first]
    assert not await search(2, [], first, frozenset({first}))
    assert [r["id"] for r in await search(1, [], second)] == [second]
    assert not await search(2, [])
