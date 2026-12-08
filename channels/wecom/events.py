"""企业微信会话消息规范化，保持同秒重复消息的数量，不使用易变的媒体下载票据去重。"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from datetime import datetime

from agent.channel.schemas import AdapterMessage
from channels._shared.incoming import incoming

from .cli import CliError, Data
from .config import WeComConfig
from .protocol import CST, TIME_FORMAT

_MEDIA = {"image": "图片", "file": "文件", "voice": "语音", "video": "视频"}


def content(item: Data) -> str:
    kind = item.get("msg_type")
    if kind == "mixed":
        return "\n".join(content(part) for part in item["mixed"]["items"] if part.get("msg_type") != "mixed")
    if kind == "text":
        content = item["text"]["content"]
        return content if isinstance(content, str) else ""
    if kind in _MEDIA:
        name = item.get(kind, {}).get("file_name", "")
        return f"（{_MEDIA[kind]} {name}）" if name else f"（{_MEDIA[kind]}）"
    return ""


def fingerprint(*values: str) -> str:
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()


def direction(row: Data, me: str, group: bool) -> str:
    if row.get("userid") == me or row.get("is_self") is True or row.get("direction") == "send":
        return "send"
    if group or row.get("direction") == "receive" or row.get("is_self") is False:
        return "receive"
    return "unknown"


def messages(
    rows: list[Data],
    *,
    room: str,
    group: bool,
    room_name: str,
    me: str,
    config: WeComConfig,
    display_name: str = "",
) -> list[tuple[AdapterMessage, bool]]:
    counts: Counter[str] = Counter()
    batch: list[tuple[AdapterMessage, bool]] = []
    names = {name for name in (config.my_name.strip() or display_name, me) if name}
    mention = re.compile(r"(?<!\S)@(?:" + "|".join(re.escape(n) for n in names) + r")(?=\s|$|[，,。:：])")
    for row in rows:
        user = row.get("userid")
        side = direction(row, me, group)
        if side == "send":
            continue
        if not isinstance(user, str) or not user or (not group and user != room):
            raise CliError("企业微信消息发送者与会话不匹配")
        try:
            text = content(row)
            stamp = datetime.strptime(row["send_time"], TIME_FORMAT).replace(tzinfo=CST).timestamp()
        except (KeyError, TypeError, ValueError, AttributeError):
            raise CliError("企业微信消息格式异常，保留上次进度") from None
        if not text.strip():
            continue
        native = row.get("message_id") or row.get("msgid") or row.get("msg_id")
        if native:
            mid = str(native)
        else:
            digest = fingerprint(room, user, row["send_time"], row["msg_type"], text)
            counts[digest] += 1
            mid = f"{digest}-{counts[digest]}"
        msg = incoming(
            "wecom",
            room=room,
            user=user,
            mid=mid,
            text=text,
            group=group,
            mentioned=group and bool(mention.search(text)),
            username=row.get("user_name") or user,
            room_name=room_name or row.get("user_name") or room,
            require_mention=config.require_mention,
            percent=config.unmentioned_trigger_percent,
            timestamp=stamp,
        )
        # 部分单聊中双方消息的 userid 都是对端。默认只记入上下文，避免替本人手动发送的内容作答。
        if side == "unknown" and not config.reply_to_ambiguous_dms:
            msg.is_to_me = msg.trigger_mind = False
        batch.append((msg, side == "unknown"))
    return sorted(batch, key=lambda entry: entry[0].timestamp)
