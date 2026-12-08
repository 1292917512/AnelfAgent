"""员工身份、会话查询和发送。个人号只调用员工消息接口。"""

from __future__ import annotations

import re
import time
from datetime import datetime, timedelta, timezone

from . import cli, identity
from .cli import CliError, Data, PermissionDenied

CST = timezone(timedelta(hours=8))
TIME_FORMAT = "%Y-%m-%d %H:%M:%S"


def identifiers(value: str) -> set[str]:
    return set(re.split(r"[,，\s]+", value)) - {""}


async def search_users(name: str) -> list[dict[str, str]]:
    result = await cli.call("contact", "users", "search", keywords=[name])
    return [
        {"userid": row["userid"], "name": row["name"]}
        for row in result.get("users", [])
        if isinstance(row, dict) and isinstance(row.get("userid"), str) and isinstance(row.get("name"), str)
    ]


async def employee_profile(user_id: str = "", name: str = "") -> identity.Member:
    """取出授权人信息。仅在用户主动填写姓名且身份说明不完整时交叉核对通讯录。"""
    await cli.check_login()
    context = (await cli.call("identity", "whoami")).get("extra_identity_context")
    if not isinstance(context, str) or not context.strip():
        raise PermissionDenied("企业微信没有返回授权员工身份，请重新扫码授权")
    member = identity.parse(context, user_id)
    if member is not None:
        return member
    if name:
        candidates = {
            row["userid"]
            for row in await search_users(name)
            if row["name"] == name and identity.matches_employee(context, row["userid"])
        }
        if len(candidates) == 1:
            return identity.Member(candidates.pop(), name)
    raise PermissionDenied(identity.SELECT_SELF)


async def employee(user_id: str, name: str) -> str:
    return (await employee_profile(user_id, name)).userid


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
