import asyncio

from channels._shared.tests.transport import local, request
from channels.irc.adapter import IrcChannel, parse
from channels.irc.config import IrcConfig


async def test_irc_tags_utf8_wire_size_and_unsolicited_targets(tmp_path):
    ch = IrcChannel()
    ch._config = IrcConfig(server="irc.invalid", nickname="Agent[")
    ch.nick = "Agent["
    ch.joined = {"#room"}
    async with local(ch, tmp_path) as q:
        tags, prefix, cmd, args = parse("@msgid=1;time=2026-01-02T00:00:00Z :Alice!a@host PRIVMSG #room :Agent{ hi")
        assert cmd == "PRIVMSG"
        await ch.message(tags, prefix, *args)
        got = await asyncio.wait_for(q.get(), 1)
        assert got.trigger_mind and got.message_id == "1"
        await ch.message({}, "Someone!u@h", "AnotherNick", "private")
        assert q.empty()
        text = "你好🌍" * 220
        packets = ch.plan(request("irc", "#room", text))
        assert "".join(p.text for p in packets) == text
        assert all(len(("PRIVMSG #room :" + p.text + "\r\n").encode()) <= 512 for p in packets)
        assert not (await ch.forward_message(request("irc", "#room,other", "hi"))).success
