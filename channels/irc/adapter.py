"""IRC over TLS 与 IRCv3 消息标签、服务端时间和 SASL。

模型看到私信和已加入频道的聊天；服务器回显、自身消息和协议帧在本地处理。
仅聊天正文贡献动态 token。
消息经普通会话历史进入模型，稳定前缀不变。
"""

import asyncio
import base64
import re
import ssl
from datetime import datetime
from uuid import uuid4

from agent.channel.base import ChannelMetadata
from agent.channel.channel_types import ChannelCapability as Cap
from agent.channel.schemas import ChannelUser, SendRequest
from channels._shared.incoming import incoming
from channels._shared.messaging import Part
from channels._shared.receiver import ReceivingChannel

from .config import IrcConfig


def atom(s: str) -> str:
    if not s or any(c in s for c in " ,:\x00\r\n") or s.startswith("-"):
        raise ValueError("无效的 IRC 标识")
    return s


def chunks(s: str, size: int) -> list[str]:
    result = []
    for line in s.splitlines() or [s]:
        current = ""
        length = 0
        for char in line:
            width = len(char.encode())
            if length + width > size:
                if not current:
                    raise ValueError("IRC 目标过长")
                result.append(current)
                current = ""
                length = 0
            current += char
            length += width
        if current:
            result.append(current)
    return result


def parse(line: str) -> tuple[dict[str, str], str, str, list[str]]:
    tags = {}
    prefix = ""
    if line.startswith("@"):
        raw, _, line = line[1:].partition(" ")
        tags = {k: v for tag in raw.split(";") for k, _, v in [tag.partition("=")]}
    if line.startswith(":"):
        prefix, _, line = line[1:].partition(" ")
    head, sep, tail = line.partition(" :")
    words = head.split()
    if sep:
        words.append(tail)
    return tags, prefix, words[0].upper() if words else "", words[1:]


class IrcChannel(ReceivingChannel[IrcConfig]):
    channel_id, display_name, display_order = "irc", "IRC", 34
    _Configs = IrcConfig
    metadata = ChannelMetadata(
        name="IRC", description="TLS 网络中的频道、私聊与 IRCv3 标签", homepage="https://ircv3.net/irc/"
    )
    capabilities = {Cap.SEND_TEXT}
    reconnect_fields = ("server", "port", "nickname", "rooms", "sasl_user", "sasl_password", "server_password")

    def __init__(self) -> None:
        self.writer: asyncio.StreamWriter | None = None
        self.nick = ""
        self.mapping = "rfc1459"
        self.chantypes = "#&"
        self.joined: set[str] = set()
        self._lock = asyncio.Lock()
        super().__init__()

    def fold(self, value: str) -> str:
        table = (
            str.maketrans("[]\\^", "{}|~")
            if self.mapping == "rfc1459"
            else (str.maketrans("[]\\", "{}|") if self.mapping == "strict-rfc1459" else {})
        )
        return value.lower().translate(table)

    def is_known_group(self, target_id: str) -> bool:
        return bool(target_id and target_id[0] in self.chantypes)

    async def identify(self) -> ChannelUser:
        c = self.config
        self.nick = atom(c.nickname)
        if not c.server or bool(c.sasl_user) != bool(c.sasl_password):
            raise ValueError("请配置 IRC TLS 服务器，并成对设置 SASL 用户和密码")
        return ChannelUser(platform=self.channel_id, user_id=self.nick, user_name=self.nick, is_bot=True)

    def account_key(self, user: ChannelUser) -> str:
        return f"{self.config.server}:{self.config.port}/{self.config.sasl_user or user.user_id}"

    async def _write(self, line: str) -> None:
        if any(c in line for c in "\r\n\0") or len(line.encode()) > 510:
            raise ValueError("IRC 命令包含无效字符或超过 512 字节")
        async with self._lock:
            if not self.writer or self.writer.is_closing():
                raise ConnectionError("IRC 连接已关闭")
            self.writer.write(line.encode() + b"\r\n")
            await self.writer.drain()

    async def receive(self) -> None:
        c = self.config
        reader, writer = await asyncio.open_connection(
            c.server, c.port, ssl=ssl.create_default_context(), server_hostname=c.server
        )
        self.writer = writer
        self.joined.clear()
        try:
            if c.server_password:
                await self._write("PASS :" + c.server_password)
            await self._write("CAP LS 302")
            await self._write("NICK " + atom(c.nickname))
            await self._write("USER " + atom(c.nickname) + " 0 * :" + c.nickname)
            offered: set[str] = set()
            while True:
                try:
                    raw = await asyncio.wait_for(reader.readline(), 120)
                except TimeoutError:
                    await self._write("PING :" + self.nick)
                    raw = await asyncio.wait_for(reader.readline(), 30)
                if not raw:
                    return
                tags, prefix, cmd, args = parse(raw.rstrip(b"\r\n").decode("utf-8", "replace"))
                if cmd == "PING" and args:
                    await self._write("PONG :" + args[-1])
                elif cmd == "CAP" and len(args) >= 3:
                    action = args[1].upper()
                    if action == "LS":
                        offered.update(x.split("=")[0] for x in args[-1].split())
                        if len(args) > 3 and args[2] == "*":
                            continue
                        if c.sasl_user and "sasl" not in offered:
                            raise RuntimeError("服务器未提供 SASL")
                        wanted = offered.intersection(
                            {"message-tags", "server-time", "account-tag"} | ({"sasl"} if c.sasl_user else set())
                        )
                        await self._write("CAP REQ :" + " ".join(sorted(wanted)) if wanted else "CAP END")
                    elif action == "ACK":
                        await self._write("AUTHENTICATE PLAIN" if c.sasl_user else "CAP END")
                    elif action == "NAK":
                        if c.sasl_user:
                            raise RuntimeError("服务器拒绝 SASL 能力")
                        await self._write("CAP END")
                elif cmd == "AUTHENTICATE" and args == ["+"] and c.sasl_user:
                    token = base64.b64encode(("\0" + c.sasl_user + "\0" + c.sasl_password).encode()).decode()
                    for offset in range(0, len(token), 400):
                        await self._write("AUTHENTICATE " + token[offset : offset + 400])
                    if len(token) % 400 == 0:
                        await self._write("AUTHENTICATE +")
                elif cmd == "903":
                    await self._write("CAP END")
                elif cmd in ("904", "905", "906", "907", "433", "464", "ERROR"):
                    raise RuntimeError("IRC 注册或认证失败")
                elif cmd == "001":
                    self.nick = args[0]
                    for room in c.rooms.split(","):
                        if room.strip():
                            await self._write("JOIN " + atom(room.strip()))
                    self.connected()
                elif cmd == "005":
                    options = dict(field.split("=", 1) for field in args if "=" in field)
                    self.mapping = options.get("CASEMAPPING", self.mapping)
                    self.chantypes = options.get("CHANTYPES", self.chantypes)
                elif cmd == "PRIVMSG" and len(args) == 2:
                    await self.message(tags, prefix, *args)
                elif (
                    cmd in ("JOIN", "PART", "NICK") and args and self.fold(prefix.split("!")[0]) == self.fold(self.nick)
                ):
                    if cmd == "NICK":
                        self.nick = args[0]
                    elif cmd == "JOIN":
                        self.joined.add(self.fold(args[0]))
                    else:
                        self.joined.discard(self.fold(args[0]))
                elif cmd == "KICK" and len(args) >= 2 and self.fold(args[1]) == self.fold(self.nick):
                    self.joined.discard(self.fold(args[0]))
        finally:
            self.writer = None
            self.joined.clear()
            writer.close()
            await writer.wait_closed()

    async def message(self, tags: dict[str, str], prefix: str, target: str, body: str) -> None:
        sender = prefix.partition("!")[0]
        if not sender or self.fold(sender) == self.fold(self.nick):
            return
        if body.startswith("\x01"):
            if not body.startswith("\x01ACTION ") or not body.endswith("\x01"):
                return
            body = body[8:-1]
        group = self.is_known_group(target)
        room = self.fold(target if group else sender)
        if (group and room not in self.joined) or (not group and self.fold(target) != self.fold(self.nick)):
            return
        mentioned = bool(re.search(r"(?<![\w-])" + re.escape(self.fold(self.nick)) + r"(?![\w-])", self.fold(body)))
        ts = datetime.fromisoformat(tags["time"].replace("Z", "+00:00")).timestamp() if tags.get("time") else None
        await self.accept(
            incoming(
                self.channel_id,
                room=room,
                user=self.fold(sender),
                username=sender,
                mid=tags.get("msgid") or uuid4().hex,
                text=body,
                group=group,
                mentioned=mentioned,
                require_mention=self.config.require_mention,
                percent=self.config.unmentioned_trigger_percent,
                timestamp=ts,
            )
        )

    def plan(self, request: SendRequest) -> list[Part]:
        dest = atom(request.channel.channel_id)
        if dest.startswith(("$", "@", "+", "%", "~")) or (
            self.is_known_group(dest) and self.fold(dest) not in self.joined
        ):
            raise ValueError("IRC 收件人必须为单一昵称或当前已加入的频道")
        limit = 510 - len(("PRIVMSG " + dest + " :").encode())
        if limit < 4:
            raise ValueError("IRC 收件标识太长")
        result = [Part(line) for part in super().plan(request) for line in chunks(part.text, limit)]
        if not result or any(any(k in p.text for k in ("\x00", "\x01")) for p in result):
            raise ValueError("IRC 正文无效")
        return result

    async def post(self, request: SendRequest, part: Part) -> None:
        await self._write("PRIVMSG " + atom(request.channel.channel_id) + " :" + part.text)


CHANNEL_CLASS = IrcChannel
