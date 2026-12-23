"""实时事件枢纽（core 层共享设施）— SSE / WebSocket 统一的订阅分发中心。

订阅注册表是频道与 web 层的公共下游：web/routers/chat.py（SSE）与
web/routers/chat_ws.py（WebSocket）管理各自的连接生命周期，channels/webui
发送前按 kind 检查在线客户端——放 core 层避免频道反向依赖 web 层。

语义：
- 订阅者携带身份（connection_id / client_kind）与 topic 过滤；
- 帧按类型分级背压：增量帧（delta 等）队列满时丢旧保新，终态帧
  （reply/media/turn_end 等）不可静默丢弃——队列被终态帧塞满时判定该
  订阅者死亡（Subscriber.dead，连接侧断开，客户端重连后经 /history 重同步）。
"""
from __future__ import annotations

import asyncio
import itertools
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Set

from core.log import log

# 终态帧：丢失会导致前端状态错误（卡在 sending 态、漏一条回复），
# 背压时宁可判死订阅者也不可静默丢弃
TERMINAL_EVENTS: frozenset[str] = frozenset({
    "reply", "media", "turn_end", "message_failed", "runtime_idle", "ui_command", "share", "activity_end", "activity_snapshot",
})

# 订阅者队列容量（与旧 sse_hub 一致）
_QUEUE_MAXSIZE = 256

_connection_seq = itertools.count(1)


class WebDeliveryFrame(dict[str, Any]):
    """携带 Web 入队回执的广播帧，计数保存在对象属性中，不进入客户端 JSON。"""

    web_deliveries: int = 0


class TerminalFrame(dict[str, Any]):
    """由连接层直接入队的关键事件，后续广播不能用普通增量替换。"""


@dataclass
class Subscriber:
    """一个实时事件订阅者（一条 SSE 或 WebSocket 连接）。"""

    queue: "asyncio.Queue[Dict[str, Any]]"
    topics: Optional[Set[str]] = None
    """订阅的事件名集合；None = 全部事件（现阶段前端按 chat_id 自过滤）。"""
    client_kind: str = "web"
    """客户端类别：web（浏览器 WebUI）/ desktop（桌面壳）——发送前在线判定按此分桶。"""
    connection_id: str = ""
    dead: bool = field(default=False)
    """True = 枢纽判定该订阅者死亡（终态帧塞爆队列），连接侧应注销并重同步。"""


_subscribers: List[Subscriber] = []


def subscribe(
    topics: Optional[Set[str]] = None,
    *,
    client_kind: str = "web",
    connection_id: str = "",
) -> Subscriber:
    """注册一个订阅者（SSE/WS 连接建立时调用）。"""
    sub = Subscriber(
        queue=asyncio.Queue(maxsize=_QUEUE_MAXSIZE),
        topics=set(topics) if topics else None,
        client_kind=client_kind,
        connection_id=connection_id or f"conn-{next(_connection_seq)}",
    )
    _subscribers.append(sub)
    return sub


def unsubscribe(sub: Subscriber) -> None:
    """注销订阅者（连接断开时调用；重复注销无害）。"""
    try:
        _subscribers.remove(sub)
    except ValueError:
        pass


def subscriber_count(*, client_kind: Optional[str] = None) -> int:
    """当前在线订阅者数量（频道发送前检查用；0 = 没有在线客户端）。

    client_kind 非空时只统计该类客户端（如 webui 频道只认 web 客户端）。
    """
    return sum(1 for sub in _subscribers if not sub.dead and (client_kind is None or sub.client_kind == client_kind))


def _accepts(sub: Subscriber, event_name: str) -> bool:
    return sub.topics is None or event_name in sub.topics


def publish(
    event: Dict[str, Any],
    *,
    supersedes: Callable[[Dict[str, Any]], bool] | None = None,
    count_kind: str | None = None,
) -> int:
    """向所有匹配订阅者推送事件（事件名取自 event["event"]）。

    背压策略：队列满时优先丢弃最旧的非终态帧腾位；若腾不出（队列里全是
    终态帧）且本次仍是终态帧，则标记订阅者死亡并丢弃——连接侧（SSE/WS
    发送循环）发现 dead 后断开连接，客户端重连并经 /history 重同步，
    好过前端在缺帧状态下继续渲染。

    返回实际入队数。count_kind 只限定回执计数，所有匹配者仍会收到事件。
    supersedes 仅供完整状态帧声明可替代的旧帧；文本增量和消息回执不得合并。
    """
    event_name = str(event.get("event", "message"))
    delivered = 0
    terminal = event_name in TERMINAL_EVENTS
    for sub in list(_subscribers):
        if sub.dead or not _accepts(sub, event_name):
            continue
        if supersedes is not None:
            remove_superseded(sub.queue, supersedes)
        try:
            sub.queue.put_nowait(event)
            delivered += int(count_kind is None or sub.client_kind == count_kind)
            continue
        except asyncio.QueueFull:
            pass
        if _shed_oldest_droppable(sub):
            try:
                sub.queue.put_nowait(event)
                delivered += int(count_kind is None or sub.client_kind == count_kind)
                continue
            except asyncio.QueueFull:
                pass
        if terminal:
            sub.dead = True
            log(
                f"实时订阅者终态帧塞爆队列，判死断开: {sub.connection_id} "
                f"(kind={sub.client_kind}, event={event_name})",
                "WARNING", tag="RealtimeHub",
            )
        else:
            log("实时订阅队列满，丢弃一帧增量", "DEBUG", tag="RealtimeHub")
    return delivered


def remove_superseded(
    queue: asyncio.Queue[Dict[str, Any]],
    supersedes: Callable[[Dict[str, Any]], bool],
) -> None:
    """移除被新快照完整覆盖的待发送帧，保留其他事件的顺序。"""
    kept = []
    while not queue.empty():
        item = queue.get_nowait()
        if not supersedes(item):
            kept.append(item)
    for item in kept:
        queue.put_nowait(item)


def _shed_oldest_droppable(sub: Subscriber) -> bool:
    """从队首起丢弃一帧非终态事件腾位（终态帧跳过保留），返回是否腾出空位。"""
    kept: List[Dict[str, Any]] = []
    shed = False
    while True:
        try:
            item = sub.queue.get_nowait()
        except asyncio.QueueEmpty:
            break
        if not shed and not isinstance(item, TerminalFrame) and str(item.get("event", "")) not in TERMINAL_EVENTS:
            shed = True  # 丢最旧的一帧增量
            continue
        kept.append(item)
    for item in kept:
        try:
            sub.queue.put_nowait(item)
        except asyncio.QueueFull:
            break
    return shed


def offer_latest(
    queue: "asyncio.Queue[Dict[str, Any]]",
    item: Dict[str, Any],
    is_droppable: "Callable[[Dict[str, Any]], bool]",
) -> None:
    """有界队列保最新入队（实时帧直挂订阅队列的通道用，如语音 sink）。

    队列满时先丢最旧的可丢帧（is_droppable 命中者，如音频帧/partial）腾位；
    全是关键事件时，丢弃新来的增量；新关键事件仍按时间替换最旧关键事件。
    """
    while True:
        try:
            queue.put_nowait(item)
            return
        except asyncio.QueueFull:
            pass
        if not _shed_oldest_matching(queue, is_droppable):
            if is_droppable(item):
                return
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass


def _shed_oldest_matching(
    queue: "asyncio.Queue[Dict[str, Any]]",
    is_droppable: "Callable[[Dict[str, Any]], bool]",
) -> bool:
    """从队首起丢弃一帧 is_droppable 命中的帧腾位，返回是否腾出空位。"""
    kept: List[Dict[str, Any]] = []
    shed = False
    while True:
        try:
            item = queue.get_nowait()
        except asyncio.QueueEmpty:
            break
        if not shed and is_droppable(item):
            shed = True
            continue
        kept.append(item)
    for item in kept:
        try:
            queue.put_nowait(item)
        except asyncio.QueueFull:
            break
    return shed


def reset() -> None:
    """清空所有订阅者（测试用）。"""
    _subscribers.clear()
