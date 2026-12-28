"""出站话题和指定原消息的一致性检查。

模型只在工具结果看到实际提交的根帖或线程，以及无法核实的原因。
Token 增量为一次投递的单个定位字段，平台查询与临时映射留在本地。
缓存只涉及本次工具结果，不改动稳定前缀。
"""

from __future__ import annotations

import json
import time

from agent.channel.schemas import SendRequest
from channels._shared.inbox import EVENT_TTL, ChannelInbox


def requested_thread(request: SendRequest) -> str:
    """仅用于以 thread: 原生标识表达话题的适配器，空话题不得退回主会话。"""
    session = str(request.extra.get("session_id") or "")
    if request.thread_id is not None:
        raise ValueError("该频道需要原生会话标识，不支持独立数字话题")
    if not session or session == request.channel.channel_id:
        return ""
    prefix, _, root = session.partition(":")
    if prefix != "thread" or not root.strip():
        raise ValueError("无效的原生话题标识")
    return root


def _key(address: str, message_id: str) -> str:
    return "parent/" + json.dumps([address, message_id], separators=(",", ":"))


async def remember_parent(inbox: ChannelInbox, address: str, message_id: str, root: str) -> None:
    """仅保留嵌套回复的原生关系，时限与同一账号收件箱的去重窗口一致。"""
    if root and root != message_id:
        await inbox.remember_once(_key(address, message_id), root, time.time() + EVENT_TTL)


async def resolve_parent(inbox: ChannelInbox, address: str, root: str, reply: str) -> str:
    """平台只能按根帖投递时，同时提供两个定位必须有同一话题的证据。"""
    parent = await inbox.transient(_key(address, reply))
    if root and root != (parent or reply):
        raise ValueError("无法确认原消息属于指定话题，请核对原消息 ID 或单独指定话题")
    return parent or reply
