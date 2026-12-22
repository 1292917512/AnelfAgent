"""换向折叠（conversation_folds）测试：CRUD / 装配过滤 / 服务层折叠与恢复。

语义：折叠段消息不进 LLM 上下文（原位标记 + 弃置摘要），DB 保留可检索，
恢复（active=0）后消息重新进入上下文。
"""

from types import SimpleNamespace

import pytest

from agent.storage.data_center import ConversationData

_SCOPE = ("user", "webui:web_user#c1")


async def _seed(sqlite, texts, scope=_SCOPE) -> list:
    """按顺序写入消息，返回 id 列表。"""
    ids = []
    for text in texts:
        await sqlite.append_conversation(
            scope_type=scope[0], scope_id=scope[1],
            role="user" if text.startswith("u") else "assistant",
            content=text,
        )
        db = await sqlite._get_db()
        cursor = await db.execute("SELECT MAX(id) FROM conversation_messages")
        ids.append(int((await cursor.fetchone())[0]))
    return ids


class TestFoldCRUD:
    async def test_create_list_deactivate_roundtrip(self, sqlite) -> None:
        fold_id = await sqlite.create_conversation_fold(
            scope_type=_SCOPE[0], scope_id=_SCOPE[1],
            from_msg_id=10, to_msg_id=25, summary="试过了 A 方案", folded_count=15,
        )
        assert fold_id > 0
        folds = await sqlite.list_conversation_folds(*_SCOPE)
        assert len(folds) == 1
        assert folds[0]["summary"] == "试过了 A 方案"
        assert folds[0]["active"] is True
        assert folds[0]["from_msg_id"] == 10 and folds[0]["to_msg_id"] == 25

        assert await sqlite.deactivate_conversation_fold(fold_id) is True
        assert await sqlite.list_conversation_folds(*_SCOPE) == []
        # 恢复后历史仍可查（active_only=False）
        assert len(await sqlite.list_conversation_folds(*_SCOPE, active_only=False)) == 1
        # 幂等：重复恢复返回 False
        assert await sqlite.deactivate_conversation_fold(fold_id) is False

    async def test_scope_isolation(self, sqlite) -> None:
        await sqlite.create_conversation_fold(
            scope_type="user", scope_id="webui:web_user#other",
            from_msg_id=1, to_msg_id=2, summary="", folded_count=1,
        )
        assert await sqlite.list_conversation_folds(*_SCOPE) == []


class TestApplyRedirectFolds:
    async def test_alias_fold_is_scoped_and_counts_as_one_row_before_limits(self, sqlite, monkeypatch) -> None:
        from agent.storage.storage_router import StorageRouter

        monkeypatch.setattr("agent.storage.conversation_fold.is_summary_enabled", lambda: False)
        other = ("user", "qq:1")
        anchor, start = await _seed(sqlite, ["u1", "u2"])
        await _seed(sqlite, ["u3"], other)
        _, end = await _seed(sqlite, ["u4", "a5"])
        await sqlite.create_conversation_fold(scope_type=_SCOPE[0], scope_id=_SCOPE[1],
            from_msg_id=anchor, to_msg_id=end, summary="改换方向", folded_count=3)
        conv = ConversationData(StorageRouter(sqlite=sqlite), max_size=3)
        scopes = [_SCOPE, other]
        for current in scopes:
            rows = await conv._fetch_window_rows(*current, scopes)
            assert [r["content"] for r in rows[:2]] == ["u1", "u3"]
            assert len(rows) == 3 and rows[-1]["role"] == "system" and "改换方向" in rows[-1]["content"]
        assert await sqlite.count_after_watermarks(scopes=scopes, watermarks={}) == 3
        batch = await sqlite.fetch_oldest_after_watermarks(scopes=scopes, watermarks={}, limit=10)
        assert [r["content"] for r in batch] == [r["content"] for r in rows]
        assert [r["id"] for r in await sqlite.fetch_conversation_from_id(*_SCOPE, anchor)][:2] == [anchor, start]

    async def test_outer_fold_hides_inner_marker_until_restored(self, sqlite) -> None:
        ids = await _seed(sqlite, ["u1", "a1", "u2", "a2", "u3"])
        scope = dict(scope_type=_SCOPE[0], scope_id=_SCOPE[1])
        await sqlite.create_conversation_fold(
            **scope, from_msg_id=ids[1], to_msg_id=ids[3], summary="内层", folded_count=2)
        outer = await sqlite.create_conversation_fold(
            **scope, from_msg_id=ids[0], to_msg_id=ids[4], summary="外层", folded_count=4)
        rows = await sqlite.fetch_conversation_after_watermarks(scopes=[_SCOPE], watermarks={}, limit=2)
        assert [r["id"] for r in rows] == [ids[0], ids[4]]
        assert "外层" in rows[-1]["content"] and "内层" not in str(rows)
        await sqlite.deactivate_conversation_fold(outer)
        rows = await sqlite.fetch_conversation_after_watermarks(scopes=[_SCOPE], watermarks={}, limit=5)
        assert [r["id"] for r in rows] == [ids[0], ids[1], ids[3], ids[4]]
        assert "内层" in rows[2]["content"] and "外层" not in str(rows)

    async def test_folded_rows_replaced_by_marker(self, sqlite) -> None:
        ids = await _seed(sqlite, ["u1", "a1", "u2", "a2", "u3", "a3"])
        await sqlite.create_conversation_fold(
            scope_type=_SCOPE[0], scope_id=_SCOPE[1],
            from_msg_id=ids[1], to_msg_id=ids[3],  # 折叠 a1 之后的 u2/a2
            summary="尝试写脚本未成功", folded_count=2,
        )
        rows = await sqlite.fetch_conversation_multi(
            scopes=[_SCOPE], limit=50)

        contents = [r["content"] for r in rows]
        assert "u2" not in contents and "a2" not in contents
        assert contents[0] == "u1" and contents[1] == "a1"
        marker = next(r for r in rows if r["role"] == "system")
        assert "换向折叠" in marker["content"]
        assert "2 条消息" in marker["content"]
        assert "尝试写脚本未成功" in marker["content"]
        # 标记位于折叠段原位（a1 之后、u3 之前）
        assert contents.index(marker["content"]) == 2
        assert contents[3] == "u3"

    async def test_no_folds_passthrough(self, sqlite) -> None:
        await _seed(sqlite, ["u1", "a1"])
        rows = await sqlite.fetch_conversation_multi(scopes=[_SCOPE], limit=50)
        assert [r["content"] for r in rows] == ["u1", "a1"]

    async def test_restored_fold_returns_messages(self, sqlite) -> None:
        ids = await _seed(sqlite, ["u1", "a1", "u2"])
        fold_id = await sqlite.create_conversation_fold(
            scope_type=_SCOPE[0], scope_id=_SCOPE[1],
            from_msg_id=ids[0], to_msg_id=ids[2], summary="", folded_count=2,
        )
        await sqlite.deactivate_conversation_fold(fold_id)
        rows = await sqlite.fetch_conversation_multi(scopes=[_SCOPE], limit=50)
        assert [r["content"] for r in rows] == ["u1", "a1", "u2"]


class TestFoldService:
    def _runtime(self, sqlite, monkeypatch, summarize="尝试了方案 A 但没走通") -> None:
        """get_runtime/is_ready 替身：data_center.sqlite 用真实库，mind 用假摘要。"""
        import services.chat as chat_mod

        async def _summarize(prompt: str) -> str:
            return summarize

        rt = SimpleNamespace(
            data_center=SimpleNamespace(sqlite=sqlite),
            mind=SimpleNamespace(model_invoker=SimpleNamespace(summarize_text=_summarize)),
        )
        monkeypatch.setattr(chat_mod, "get_runtime", lambda: rt)
        monkeypatch.setattr(chat_mod, "is_ready", lambda: True)

    async def test_cancelled_rows_never_enter_redirect_prompt_or_fallback(self, sqlite, monkeypatch) -> None:
        from unittest.mock import AsyncMock

        from agent.messages import MessageUser
        from agent.storage.storage_router import StorageRouter
        from services import chat

        self._runtime(sqlite, monkeypatch)
        summarize = AsyncMock(return_value="")
        monkeypatch.setattr(chat.get_runtime().mind.model_invoker, "summarize_text", summarize)
        data = ConversationData(StorageRouter(sqlite=sqlite))
        anchor, = await _seed(sqlite, ["a1"])

        async def send(cid: str) -> int:
            msg = MessageUser(uid="web_user", adapter_key="webui", session_id="c1", adapter_message_id=cid,
                              text_content="撤销 CORAL-731", to_me=True)
            assert await sqlite.sessions.reserve(msg.entity_scope, cid, cid)
            assert await data.add_conversation_record_by_everything(msg)
            if cid != "pending":
                await sqlite.sessions.cancel_queued(msg.entity_scope, cid)
            return msg._conversation_row_id

        await send("first")
        svc = chat.ChatService()
        with pytest.raises(ValueError, match="没有可折叠"):
            await svc.fold_conversation(scope_id=_SCOPE[1], from_message_id=anchor)
        summarize.assert_not_awaited()
        last, = await _seed(sqlite, ["a2"])
        await send("tail")
        pending = await send("pending")
        result = await svc.fold_conversation(scope_id=_SCOPE[1], from_message_id=anchor)
        assert result["folded_count"] == 1 and "a2" in result["summary"]
        assert "CORAL-731" not in str(summarize.await_args)
        assert (await sqlite.list_conversation_folds(*_SCOPE))[0]["to_msg_id"] == last
        assert [m["id"] for m in await sqlite.pending_window(*_SCOPE)] == [pending]

    async def test_redirect_rechecks_read_range_but_allows_appends(self, sqlite, monkeypatch) -> None:
        from services import chat

        self._runtime(sqlite, monkeypatch)
        anchor, later = await _seed(sqlite, ["a1", "a2"])

        async def edit(prompt: str) -> str:
            await sqlite.update_conversation_message(later, "修订正文")
            return "已经过时"

        async def append(prompt: str) -> str:
            await _seed(sqlite, ["a3"])
            return "仅折叠修订正文"

        invoker = chat.get_runtime().mind.model_invoker
        monkeypatch.setattr(invoker, "summarize_text", edit)
        with pytest.raises(ValueError, match="变化"):
            await chat.ChatService().fold_conversation(scope_id=_SCOPE[1], from_message_id=anchor)
        assert not await sqlite.list_conversation_folds(*_SCOPE)
        monkeypatch.setattr(invoker, "summarize_text", append)
        await chat.ChatService().fold_conversation(scope_id=_SCOPE[1], from_message_id=anchor)
        rows = await sqlite.fetch_conversation_multi(scopes=[_SCOPE], limit=10)
        assert "仅折叠修订正文" in rows[1]["content"] and rows[-1]["content"] == "a3"
        await sqlite.update_conversation_message(later, "二次修订")
        rows = await sqlite.fetch_conversation_multi(scopes=[_SCOPE], limit=10)
        assert "仅折叠修订正文" not in str(rows) and "二次修订" not in str(rows)
        assert "换向折叠" in rows[1]["content"]

    async def test_fold_creates_range_and_summary(self, sqlite, monkeypatch) -> None:
        from services.chat import ChatService
        self._runtime(sqlite, monkeypatch)
        ids = await _seed(sqlite, ["u1", "a1", "u2", "a2"])
        result = await ChatService().fold_conversation(
            scope_id=_SCOPE[1], from_message_id=ids[0])
        assert result["folded_count"] == 3
        assert result["summary"] == "尝试了方案 A 但没走通"
        folds = await sqlite.list_conversation_folds(*_SCOPE)
        assert folds[0]["from_msg_id"] == ids[0]
        assert folds[0]["to_msg_id"] == ids[3]

    async def test_fold_unknown_message_rejected(self, sqlite, monkeypatch) -> None:
        from services.chat import ChatService
        self._runtime(sqlite, monkeypatch)
        await _seed(sqlite, ["u1"])
        with pytest.raises(ValueError, match="不存在"):
            await ChatService().fold_conversation(scope_id=_SCOPE[1], from_message_id=99999)

    async def test_fold_without_successors_rejected(self, sqlite, monkeypatch) -> None:
        from services.chat import ChatService
        self._runtime(sqlite, monkeypatch)
        ids = await _seed(sqlite, ["u1", "a1"])
        with pytest.raises(ValueError, match="没有可折叠的消息"):
            await ChatService().fold_conversation(scope_id=_SCOPE[1], from_message_id=ids[1])

    async def test_fold_inside_existing_fold_rejected(self, sqlite, monkeypatch) -> None:
        from services.chat import ChatService
        self._runtime(sqlite, monkeypatch)
        ids = await _seed(sqlite, ["u1", "a1", "u2", "a2"])
        await ChatService().fold_conversation(scope_id=_SCOPE[1], from_message_id=ids[0])
        with pytest.raises(ValueError, match="已在折叠段"):
            await ChatService().fold_conversation(scope_id=_SCOPE[1], from_message_id=ids[1])

    async def test_summary_fallback_when_llm_fails(self, sqlite, monkeypatch) -> None:
        from services.chat import ChatService
        self._runtime(sqlite, monkeypatch, summarize="")
        ids = await _seed(sqlite, ["u1", "a1", "u2"])
        result = await ChatService().fold_conversation(
            scope_id=_SCOPE[1], from_message_id=ids[0])
        assert result["summary"].startswith("共 2 条消息")

    async def test_restore_via_service(self, sqlite, monkeypatch) -> None:
        from services.chat import ChatService
        self._runtime(sqlite, monkeypatch)
        ids = await _seed(sqlite, ["u1", "a1"])
        result = await ChatService().fold_conversation(
            scope_id=_SCOPE[1], from_message_id=ids[0])
        assert await ChatService().restore_conversation_fold(result["fold_id"]) is True
        assert await sqlite.list_conversation_folds(*_SCOPE) == []


class TestRefoldLegalBreak:
    """换向折叠/恢复向 PrefixGuard 登记 refold 合法断裂。

    折叠与恢复都会原位改写 conversation 层（历史段替换/还原），不登记会被
    误报为前缀断裂；登记 scope 必须与 LLM 调用的 entity_scope 一致。
    """

    def _runtime(self, sqlite, monkeypatch) -> None:
        import services.chat as chat_mod

        async def _summarize(prompt: str) -> str:
            return "换方向前的尝试摘要"

        rt = SimpleNamespace(
            data_center=SimpleNamespace(sqlite=sqlite),
            mind=SimpleNamespace(model_invoker=SimpleNamespace(summarize_text=_summarize)),
        )
        monkeypatch.setattr(chat_mod, "get_runtime", lambda: rt)
        monkeypatch.setattr(chat_mod, "is_ready", lambda: True)

    async def test_fold_and_restore_register_legal_break(self, sqlite, monkeypatch) -> None:
        from agent.context import prefix_guard as pg_mod
        from services.chat import ChatService

        self._runtime(sqlite, monkeypatch)
        ids = await _seed(sqlite, ["u1", "a1", "u2"])
        calls: list = []
        monkeypatch.setattr(
            pg_mod.prefix_guard, "note_legal_break",
            lambda scope, reason: calls.append((scope, reason)),
        )

        result = await ChatService().fold_conversation(
            scope_id=_SCOPE[1], from_message_id=ids[0])
        # scope 与 entity_scope 同构（user_ 前缀 + adapter:base#session）
        assert calls == [("user_webui:web_user#c1", "refold")]

        assert await ChatService().restore_conversation_fold(result["fold_id"]) is True
        assert calls == [("user_webui:web_user#c1", "refold")] * 2

    async def test_restore_unknown_fold_no_registration(self, sqlite, monkeypatch) -> None:
        from agent.context import prefix_guard as pg_mod
        from services.chat import ChatService

        self._runtime(sqlite, monkeypatch)
        calls: list = []
        monkeypatch.setattr(
            pg_mod.prefix_guard, "note_legal_break",
            lambda scope, reason: calls.append((scope, reason)),
        )
        assert await ChatService().restore_conversation_fold(999999) is False
        assert calls == []
