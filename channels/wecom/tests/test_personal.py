"""使用模拟官方 CLI、实际频道生命周期和临时 SQLite 验证员工号，禁止访问真实账号。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from agent.channel.channel_types import ChannelStatus
from agent.channel.config import load_channel_config_model
from agent.channel.manager import get_channel_display, load_channel_class
from agent.channel.schemas import AdapterMessage
from agent.channel.tool_bridge import get_channel_tool_info, register_channel_tools, unregister_channel_tools
from agent.messages import build_entity_scope
from channels._shared.tests.transport import request
from channels.wecom import cli, protocol
from channels.wecom.adapter import WeComChannel
from channels.wecom.config import WeComConfig
from channels.wecom.events import messages
from core.conversation_scope import bind_scope, reset_scope
from core.entity import EntityRegistry


def row(user: str, text: str, stamp: int, **extra: Any) -> cli.Data:
    return {
        "userid": user,
        "user_name": user,
        "send_time": protocol.format_time(stamp),
        "msg_type": "text",
        "text": {"content": text},
        **extra,
    }


class Employee:
    def __init__(self) -> None:
        self.authorized = True
        self.identity = "机器人 botid: bot-12，授权成员 userid: staff-8"
        self.rooms: dict[str, list[cli.Data]] = {"alice": [], "team": []}
        self.sent: list[cli.Data] = []
        self.calls: list[tuple[str, cli.Data]] = []
        self.denied = ""
        self.queue: asyncio.Queue[AdapterMessage] = asyncio.Queue()

    async def run(self, *args: str, **kwargs: Any) -> tuple[int, bytes]:
        command = " ".join(args[: args.index("--json")] if "--json" in args else args)
        params = json.loads(args[-1]) if "--json" in args else {}
        self.calls.append((command, params))
        if command == "auth show --status":
            return 0, b"authorized\n" if self.authorized else b"unauthorized\n"
        if command == self.denied:
            return 1, b'{"errcode":853006,"errmsg":"sensitive response"}'
        data: cli.Data
        if command == "identity whoami":
            data = {"extra_identity_context": self.identity}
        elif command == "chat groups list":
            data = {"chats": [{"chat_id": "team", "chat_name": "研发"}, {"chat_id": "excluded"}]}
        elif command == "chat messages list":
            data = {"messages": self.rooms[params["chat_id"]]}
        elif command == "contact users search":
            data = {"users": [{"name": "小安", "userid": "staff-8", "email": "private@example.invalid"}]}
        elif command == "message send":
            self.sent.append(params)
            data = {}
        else:
            raise AssertionError(command)
        return 0, json.dumps(data).encode()


@pytest.fixture
async def personal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[WeComChannel, Employee]]:
    employee = Employee()
    monkeypatch.setattr(cli, "run", employee.run)
    monkeypatch.setattr("channels._shared.service_channel.channel_data_dir", lambda _: str(tmp_path))
    channel = WeComChannel()
    channel._config = WeComConfig(my_name="小安", dm_userids="alice", allowed_groups="team", poll_interval_seconds=600)
    monkeypatch.setattr(channel, "on_message", employee.queue.put)
    try:
        yield channel, employee
    finally:
        await channel.stop()
        EntityRegistry.unregister(channel.get_entity_name())


async def test_discovery_and_tool_registration(personal: tuple[WeComChannel, Employee]) -> None:
    channel, _ = personal
    assert get_channel_display("wecom")[0] == "企业微信个人号"
    assert load_channel_class("wecom") is WeComChannel
    model = load_channel_config_model("wecom")
    assert model and not model().enabled and "secret" not in model.model_fields
    assert "bot_id" not in model.model_fields
    try:
        register_channel_tools(channel)
        info = {i["name"]: i for i in get_channel_tool_info("wecom")}
        assert set(info) == {"wecom_check_setup", "wecom_find_contacts", "wecom_list_chats", "wecom_read_history"}
        assert info["wecom_read_history"]["sensitive"] and not info["wecom_check_setup"]["sensitive"]
    finally:
        unregister_channel_tools("wecom")


async def test_no_bot_fallback_and_actionable_permission_error(personal: tuple[WeComChannel, Employee]) -> None:
    ch, emp = personal
    emp.authorized = False
    with pytest.raises(cli.PermissionDenied, match="扫码"):
        await ch.start()
    emp.authorized = True
    emp.denied = "chat groups list"
    with pytest.raises(cli.PermissionDenied, match="853006"):
        await ch.start()
    assert ch.status == ChannelStatus.ERROR
    assert "853006" in (await ch.health_check()).detail
    assert "sensitive" not in (await ch.health_check()).detail
    assert not any("aibot" in command for command, _ in emp.calls)
    assert not (await ch.forward_message(request("wecom", "team", "禁止"))).success


async def test_identity_must_be_the_employee(personal: tuple[WeComChannel, Employee]) -> None:
    ch, emp = personal
    assert await protocol.employee("", "") == "staff-8"
    with pytest.raises(cli.PermissionDenied):
        await protocol.employee("bot-12", "")
    emp.identity = "授权人 小安（staff-8），另有机器人 bot-12"
    assert await protocol.employee("", "小安") == "staff-8"
    emp.identity = "仅有机器人 botid: bot-12"
    with pytest.raises(cli.PermissionDenied):
        await ch.start()
    with pytest.raises(cli.PermissionDenied):
        await protocol.employee("bot-12", "")
    emp.identity = "机器人 userid: bot-12，授权员工 userid: staff-8"
    assert await protocol.employee("", "") == "staff-8"
    emp.identity = "授权人 小安（staff-81）"
    with pytest.raises(cli.PermissionDenied):
        await protocol.employee("", "小安")


async def test_employee_section_supplies_name_and_group_mentions(personal: tuple[WeComChannel, Employee]) -> None:
    ch, emp = personal
    ch._config = WeComConfig(allowed_groups="team", poll_interval_seconds=600)
    emp.identity = (
        "<extra_identity_context>\r\n机器人身份：\r\n名字：小助手\r\nID：bot-12\r\n"
        "授权真人用户身份：\r\n名字：小安  \r\nID：staff-8\r\n"
        "其他说明：userid: unrelated\r\n</extra_identity_context>"
    )
    with pytest.raises(cli.PermissionDenied, match="不一致"):
        await protocol.employee("bot-12", "")
    await ch.start()
    me = await ch.get_self_info()
    assert (me.user_id, me.user_name) == ("staff-8", "小安")
    assert not ch.config.my_name and not ch.config.my_userid
    first = ch._since
    emp.rooms["team"] = [row("bob", "@小安 你好", first + 1), row("bob", "@小助手 你好", first + 2)]
    await ch.sync(first + 3)
    assert (await asyncio.wait_for(emp.queue.get(), 2)).trigger_mind
    assert not (await asyncio.wait_for(emp.queue.get(), 2)).trigger_mind
    assert not any(cmd == "contact users search" for cmd, _ in emp.calls)


@pytest.mark.parametrize(
    "context",
    [
        "机器人身份：\n名字：小助手\nID：bot-12",
        "机器人身份：\n名字：小助手\nID：bot-12\n授权真人用户身份：\n名字：小安",
        "授权真人用户身份：\n名字：小安\nID：one\n授权真人用户身份：\n名字：小安\nID：two",
        "授权真人用户身份：\n名字：小安\nID：one\nID：two",
    ],
)
async def test_no_guessing_from_bots_or_ambiguous_sections(
    personal: tuple[WeComChannel, Employee], context: str
) -> None:
    _, emp = personal
    emp.identity = context
    with pytest.raises(cli.PermissionDenied, match="这是我"):
        await protocol.employee_profile()
    with pytest.raises(cli.PermissionDenied):
        await protocol.employee("bot-12", "")


async def test_overlap_restart_and_equal_second_messages(personal: tuple[WeComChannel, Employee]) -> None:
    ch, emp = personal
    await ch.start()
    assert (await ch.get_self_info()).user_id == "staff-8" and not (await ch.get_self_info()).is_bot
    first = ch._since
    emp.rooms["team"] = [
        row("bob", "旧消息", first - 1),
        row("bob", "@小安 帮忙", first + 1),
        row("bob", "@小安 帮忙", first + 1),
        row("staff-8", "本人发言", first + 1),
        row("bob", "普通消息", first + 2),
    ]
    await ch.sync(first + 3)
    received = [await asyncio.wait_for(emp.queue.get(), 2) for _ in range(3)]
    assert len({m.message_id for m in received}) == 3
    assert [m.trigger_mind for m in received] == [True, True, False]
    assert all(m.channel.channel_id == "team" and m.sender.platform == "wecom" for m in received)
    await ch.stop()
    await ch.start()
    assert ch._since == first + 3
    emp.rooms["team"].append(row("bob", "延迟入库", first + 2))
    await ch.sync(first + 7)
    assert (await asyncio.wait_for(emp.queue.get(), 2)).content == "延迟入库"
    assert emp.queue.empty()
    assert all(p.get("chat_id") != "excluded" for _, p in emp.calls)


async def test_personal_text_and_dm_echo(personal: tuple[WeComChannel, Employee]) -> None:
    ch, emp = personal
    await ch.start()
    text = '中文 & "test" $(cmd)'
    response = await ch.forward_message(request("wecom", "alice", text))
    assert response.success and response.message_id is None
    assert emp.sent == [{"chat_id": "alice", "msg_type": "text", "text": {"content": text}}]
    assert not (await ch.forward_message(request("wecom", "excluded", "禁止"))).success
    assert len(emp.sent) == 1
    t = ch._since
    emp.rooms["alice"] = [row("alice", text, t), row("alice", "方向未知", t), row("alice", text, t + 1, is_self=False)]
    await ch.sync(t + 2)
    ambiguous, received = [await asyncio.wait_for(emp.queue.get(), 2) for _ in range(2)]
    assert not ambiguous.trigger_mind and not ambiguous.is_to_me
    assert received.content == text and received.trigger_mind
    assert len(ch.plan(request("wecom", "alice", "字" * 2049))) == 2
    emp.denied = "message send"
    result = await ch.forward_message(request("wecom", "alice", "失败"))
    assert not result.success and "853006" in str(result.error) and "sensitive" not in str(result.error)
    assert not any("aibot" in command for command, _ in emp.calls)


async def test_tools_redact_and_isolate_conversations(personal: tuple[WeComChannel, Employee]) -> None:
    ch, emp = personal
    await ch.start()
    emp.rooms["alice"] = [row("alice", "你好", ch._since), row("staff-8", "已收到", ch._since)]
    assert "private@example" not in await ch.find_contacts("小安")
    assert "excluded" not in await ch.list_chats()
    result = json.loads(await ch.read_history("alice"))
    assert [r["direction"] for r in result["messages"]] == ["unknown", "send"]
    assert "sender" not in result["messages"][0]
    assert json.loads(await ch.read_history("alice", 90))["cause"] == "param"
    start = len(emp.calls)
    token = bind_scope(build_entity_scope("group", "wecom", "team"))
    try:
        for value in (await ch.read_history("alice"), await ch.find_contacts("小安"), await ch.list_chats()):
            error = json.loads(value)
            assert error["cause"] == "permission" and not error["retryable"]
        assert len(emp.calls) == start
        assert json.loads(await ch.read_history("team"))["success"]
    finally:
        reset_scope(token)


async def test_failure_does_not_advance_cursor(personal: tuple[WeComChannel, Employee]) -> None:
    ch, emp = personal
    await ch.start()
    start = ch._since
    emp.denied = "chat messages list"
    with pytest.raises(cli.PermissionDenied, match="853006"):
        await ch.sync(start + 2)
    assert ch._since == start
    assert await ch.inbox.target(ch._cursor_key) == str(start)


async def test_pages_are_older_first_and_repeated_cursor_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    pages = [
        {"has_more": True, "messages": [{"v": 2}], "next_cursor": "earlier"},
        {"has_more": False, "messages": [{"v": 1}]},
    ]

    async def page(*args: str, **params: Any) -> cli.Data:
        assert params["begin_time"] == "1970-01-01 08:00:00"
        return pages[int("cursor" in params)]

    monkeypatch.setattr(cli, "call", page)
    assert await protocol.history(0, 60, "alice") == [{"v": 1}, {"v": 2}]
    pages[1] = pages[0]
    with pytest.raises(cli.CliError, match="分页"):
        await protocol.history(0, 60, "alice")


def test_group_policy_and_unstable_media_ids() -> None:
    config = WeComConfig(unmentioned_trigger_percent=100)
    item = row("alice", "普通内容", 1, msg_type="image", image={"media_id": "temporary"})

    def parse() -> AdapterMessage:
        return messages([item], room="team", room_name="群", me="staff-8", group=True, config=config)[0][0]

    msg = parse()
    item["image"]["media_id"] = "rotated"
    assert msg.message_id == parse().message_id and msg.trigger_mind and not msg.is_to_me
    config.unmentioned_trigger_percent = 0
    assert not parse().trigger_mind
    config.require_mention = False
    assert parse().trigger_mind
    config.reply_to_ambiguous_dms = True
    assert messages([item], room="alice", room_name="", me="staff-8", group=False, config=config)[0][0].trigger_mind
