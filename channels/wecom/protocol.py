"""员工身份、会话查询和发送。个人号只调用员工消息接口。"""

from __future__ import annotations

import re
import time
from datetime import datetime, timedelta, timezone

from . import cli
from .cli import CliError, Data, PermissionDenied

CST = timezone(timedelta(hours=8))
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
_IDENTIFIER = r"""["'` ]*\s*[:：=]\s*["'` ]*([a-z0-9_+/=@.:-]+)"""
_ID = re.compile(r"(?ai)(?<![\w-])(?:userid|user_id|成员ID|用户ID)" + _IDENTIFIER)
_BOT = re.compile(r"(?ai)(?:机器人|aibot|bot)[\s_-]*(?:user[ _-]?)?id" + _IDENTIFIER)


def _has_id(context: str, user_id: str) -> bool:
    boundary = r"[\w+/=@.-]"
    return bool(re.search(f"(?<!{boundary})" + re.escape(user_id) + f"(?!{boundary})", context, re.ASCII))


def identifiers(value: str) -> set[str]:
    return set(re.split(r"[,，\s]+", value)) - {""}


async def search_users(name: str) -> list[dict[str, str]]:
    result = await cli.call("contact", "users", "search", keywords=[name])
    return [
        {"userid": row["userid"], "name": row["name"]}
        for row in result.get("users", [])
        if isinstance(row, dict) and isinstance(row.get("userid"), str) and isinstance(row.get("name"), str)
    ]


async def employee(user_id: str, name: str) -> str:
    """仅接受授权上下文能核实的员工 ID。官方返回的是说明文本，不依赖固定行号或机器人 ID。"""
    await cli.check_login()
    context = (await cli.call("identity", "whoami")).get("extra_identity_context")
    if not isinstance(context, str) or not context:
        raise PermissionDenied("企业微信没有返回授权员工身份，请重新扫码授权")
    bot_ids = set(_BOT.findall(context))
    ids = set(_ID.findall(context)) - bot_ids
    if len(ids) > 1 and not user_id and not name:
        raise PermissionDenied("授权信息包含多个身份，请在查找成员后选择本人")
    if user_id:
        if user_id in bot_ids or (ids and user_id not in ids):
            raise PermissionDenied("配置的本人 ID 与授权员工不一致，请重新选择本人")
        if not _has_id(context, user_id):
            raise PermissionDenied("扫码授权人和配置的本人 ID 不一致，请核对企业微信账号")
        return user_id
    if len(ids) == 1:
        return ids.pop()
    if name:
        candidates = {
            row["userid"]
            for row in await search_users(name)
            if row["name"] == name
            and row["userid"]
            and row["userid"] not in bot_ids
            and _has_id(context, row["userid"])
        }
        if len(candidates) == 1:
            return candidates.pop()
    raise PermissionDenied("无法确定授权员工，请在频道中填写本人姓名或经通讯录核对的本人 ID")


def format_time(stamp: int) -> str:
    return datetime.fromtimestamp(stamp, CST).strftime(TIME_FORMAT)


async def check_access(groups: bool, peers: set[str]) -> None:
    """按实际接收范围只读探测，不发送消息。"""
    if not groups and not peers:
        raise CliError("请添加需要接收私聊的同事或启用群聊")
    now = int(time.time())
    if groups:
        await history(now - 1, now, limit=1)
    if peers:
        await history(now - 1, now, min(peers), limit=1)


async def history(start: int, end: int, room: str = "", *, limit: int = 0) -> list[Data]:
    """首屏为最新一页。固定时间范围遍历所有页，再按时间正序处理。"""
    resource, key = ("messages", "messages") if room else ("groups", "chats")
    params = {"begin_time": format_time(start), "end_time": format_time(end)}
    if room:
        params["chat_id"] = room
    pages: list[list[Data]] = []
    count = 0
    seen: set[str] = set()
    while True:
        data = await cli.call("chat", resource, "list", **params)
        empty = data.get(key + "_count") == 0 or (data.get("has_more") is False and not data.get(key + "_count"))
        items = data.get(key, [] if empty else None)
        if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
            raise CliError("企业微信会话列表响应异常，保留上次进度")
        pages.append(items)
        count += len(items)
        if limit and count >= limit:
            return [item for page in reversed(pages) for item in page][-limit:]
        cursor = data.get("next_cursor")
        if not data.get("has_more", bool(cursor)):
            return [item for page in reversed(pages) for item in page]
        if not isinstance(cursor, str) or not cursor or cursor in seen or len(pages) >= 100:
            raise CliError("企业微信分页未完成，保留上次进度")
        seen.add(cursor)
        params["cursor"] = cursor


async def send(room: str, text: str) -> None:
    await cli.call("message", "send", chat_id=room, msg_type="text", text={"content": text})
