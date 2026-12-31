"""真实消息索引、模型可见范围与出站意图之间的契约。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from agent.channel.delivery import capture_deliveries, delivery_inputs, observe_delivery_context
from agent.channel.references import project_conversation, reply_reference, resolve_reply
from agent.channel.reply_policy import ReplyPolicy
from agent.messages import build_entity_scope, build_session_scope_id
from agent.messages.revision import MessageRevision
from core.tags import etag_all, strip_message_meta_tags, tag_label
from core.tool_context import tool_request


async def test_reference_is_stable_and_bound_to_one_live_subsession(sqlite):
    native = "A+[42]" * 18
    sid = build_session_scope_id("platform", "room", "a")
    scope = build_entity_scope("group", "", sid)
    header = tag_label("message_id", native)
    text = header + "\n原文" + tag_label("message_id", "fake" * 40)

    async def store(revision=None):
        return await sqlite.insert_conversation(
            scope_type="group", scope_id=sid, role="user", content=text, message_id=native, revision=revision,
        )

    row = await store()
    original = {"role": "user", "content": text, "_source": {"origin": "conversation", "id": row}}
    view = project_conversation(original)
    ref = dict(etag_all(view["content"], prefix_only=True))["reply_ref"]
    assert ref == reply_reference(row, native)
    assert original["content"] == text and project_conversation(original) == project_conversation(view) == view
    assert strip_message_meta_tags(view["content"]).strip() == "原文"
    assert project_conversation({**original, "content": "正文\n" + header})["content"] == "正文\n" + header
    assert project_conversation({**original, "role": "assistant"})["content"] == text

    async def resolve(value, session=sid):
        async def lookup(row_id: int, message_id: str) -> str:
            return await sqlite.reply_message_id("group", session, row_id=row_id, message_id=message_id)

        return await resolve_reply(value, scope=scope, lookup=lookup, shown={},
                                   policy=ReplyPolicy(verify_reply_id=lambda _: True))

    with tool_request(scope):
        assert await resolve(ref) == (native, "")
        assert await resolve(native) == (native, "")
        for bad in (ref[:-1], "ref:9999999999999999999-00000000", native.swapcase(), native + "x"):
            assert "INVALID_REPLY_REFERENCE" in (await resolve(bad))[1]
        assert "INVALID_REPLY_REFERENCE" in (await resolve(ref, build_session_scope_id("platform", "room", "b")))[1]
        new = await store(MessageRevision(action="edit", event_id="v2"))
        assert "INVALID_REPLY_REFERENCE" in (await resolve(ref))[1]
        updated = reply_reference(new, native)
        assert await resolve(updated) == (native, "")
        # 在不同轮次看到同一平台 ID 的两个版本，只有版本引用能唯一确认来信。
        with capture_deliveries(build_entity_scope("user", "local", "owner")):
            for version in (row, new):
                observe_delivery_context([{"_source": {"origin": "cross_channel_narrative", "role": "user",
                                                       "id": version, "scope": scope, "message_id": native}}])
            observe_delivery_context([])
            assert not delivery_inputs(scope, reply_to_message_id=native)
            assert delivery_inputs(scope, reply_to_message_id=updated) == {new}
        assert "INVALID_REPLY_REFERENCE" in (await resolve("v2"))[1]
        await store(MessageRevision(action="recall", event_id="v3"))
        for value in (native, updated):
            assert "INVALID_REPLY_REFERENCE" in (await resolve(value))[1]


async def test_new_topic_does_not_settle_a_displayed_question(monkeypatch):
    import json

    from agent.channel import output_tools

    owner = build_entity_scope("user", "local", "one")
    scope = build_entity_scope("group", "platform", "room")
    send = AsyncMock(return_value={"success": True})
    ch = SimpleNamespace(send_text=send, reply_policy=ReplyPolicy(cross_reply_hint=lambda _: "明确选择来信"))
    monkeypatch.setattr(output_tools, "_validate_channel", lambda _: (ch, None))
    monkeypatch.setattr(output_tools, "_resolve_send_target", lambda *_: ("room", "group", ""))
    monkeypatch.setattr(output_tools, "_get_channel", lambda _: None)
    monkeypatch.setattr(output_tools, "guard_empty_conversation", AsyncMock(return_value=""))
    monkeypatch.setattr(output_tools, "_record_sent_reply", AsyncMock(return_value=True))
    settled = AsyncMock()
    with tool_request(owner), capture_deliveries(owner, acknowledge=settled):
        observe_delivery_context([{"_source": {"origin": "cross_channel_narrative", "role": "user",
                                               "id": 2, "scope": scope, "message_id": "mid"}}])
        conflict = await output_tools.send_message("platform", scope, "新话题", "mid", new_topic=True)
        assert json.loads(conflict)["code"] == "CONFLICTING_REPLY"
        send.assert_not_awaited()
        assert json.loads(await output_tools.send_message("platform", scope, "新话题", new_topic=True))["success"]
        assert "reply_to" not in send.await_args.kwargs and delivery_inputs(scope) == {2}
        settled.assert_not_awaited()
        with capture_deliveries(owner):
            assert not delivery_inputs(scope, reply_to_message_id="mid")
    assert not delivery_inputs(scope, reply_to_message_id="mid")
