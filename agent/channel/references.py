"""回复引用的显示与精确解析。行号定位原文，校验值只用于发现抄写错误。

模型可见：长平台 ID 对应稳定的 reply_ref，跨会话通知直接展示短引用。无效引用给出原文选项。
Token 影响：通知省去长 ID，当前会话为兼容其他原生操作每条长 ID 增加一个短标签。
缓存影响：投影只依赖原文，不写入历史；跨会话状态只在动态区出现。
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Mapping
from typing import TYPE_CHECKING, Any
from zlib import crc32

from core.conversation_scope import current_scope
from core.tags import etag_all, tag_label
from core.tool_context import request_trace
from core.tool_errors import ErrorCause, tool_error

if TYPE_CHECKING:
    from .reply_policy import ReplyPolicy


_REF = re.compile(r"ref:([1-9][0-9]{0,18})-[0-9a-f]{8}")
_SHORT_ID = 32


def reply_reference(row_id: int, native: str) -> str:
    """短 ID 保留原值；不持有进程级别的引用表。"""
    if row_id <= 0 or len(native) <= _SHORT_ID:
        return native
    check = crc32(f"{row_id}:{native}".encode())
    return f"ref:{row_id}-{check:08x}"


def reference_row_id(value: str) -> int:
    """仅解析 SQLite 有效行号，绑定校验须使用目标会话的真实平台 ID。"""
    match = _REF.fullmatch(value)
    row_id = int(match[1]) if match else 0
    return row_id if row_id < 2**63 else 0


def project_reference(content: str, row_id: int, *, notification_id: str | None = None) -> str:
    """仅替换连续元数据前缀里的长 ID，正文中的同名标签不参与解析。"""
    if not row_id or len(content) <= _SHORT_ID:
        return content
    native = notification_id
    if native is None:
        end = content.find("\n")
        header = content[:end] if end >= 0 else content
        if "message_id" not in header:
            return content
        tags = dict(reversed(etag_all(header, prefix_only=True)))
        if "reply_ref" in tags:
            return content
        native = tags.get("message_id", "")
    ref = reply_reference(row_id, native)
    if ref == native:
        return content
    original = tag_label("message_id", native)
    projected = tag_label("reply_ref", ref)
    return content.replace(original, projected if notification_id is not None else projected + original, 1)


def project_conversation(message: dict[str, Any]) -> dict[str, Any]:
    """给正常历史和本轮新到的来信提供相同的模型视图，保留原始内容供其他消费者使用。"""
    source, content = message.get("_source"), message.get("content")
    if (message.get("role") == "user" and isinstance(content, str) and isinstance(source, dict)
            and source.get("origin") == "conversation" and isinstance(source.get("id"), int)):
        updated = project_reference(content, source["id"])
        if updated is not content:
            return {**message, "content": updated}
    return message


async def resolve_reply(
    requested: str, *, scope: str, policy: ReplyPolicy, lookup: Callable[[int, str], Awaitable[str]],
    shown: Mapping[int, str], new_topic: bool = False,
) -> tuple[str, str]:
    """返回平台 ID 或拒绝回执。禁止推测目标、相似匹配、改挂最新来信或自动降级主动发送。"""
    def reject(code: str, message: str, hint: str) -> tuple[str, str]:
        refs = [reply_reference(key, mid) for key, mid in list(shown.items())[-5:]]
        return "", tool_error(message, cause=ErrorCause.PARAM, retryable=False, code=code, hint=hint,
                              reply_options=refs or None, success=False)

    if new_topic:
        if requested:
            return reject("CONFLICTING_REPLY", "新话题不能同时引用来信", "回复时省略 new_topic。")
        if scope in (current_scope(), request_trace().get("scope")):
            return reject("CONFLICTING_REPLY", "new_topic 只适用于跨会话主动发送", "当前会话回复请省略 new_topic。")
        return "", ""
    if not requested:
        if shown and policy.cross_reply_hint:
            return reject("REPLY_REFERENCE_REQUIRED", "未指定要回复的跨会话来信",
                          policy.cross_guidance(scope) + "另起话题可用 send_message(new_topic=true)，不会结清来信。")
        return "", ""

    if requested.startswith("ref:"):
        if row_id := reference_row_id(requested):
            native = await lookup(row_id, "")
            if native and reply_reference(row_id, native) == requested:
                return native, ""
    else:
        # 精确核对长引用。频道可进一步要求校验短 ID，或保留自己解析的特殊协议标识。
        verify = (policy.verify_reply_id(requested) if policy.verify_reply_id
                  else bool(shown) and len(requested) > _SHORT_ID)
        if not verify or not (shown or request_trace()) or await lookup(0, requested):
            return requested, ""

    return reject("INVALID_REPLY_REFERENCE", "回复引用与目标会话的有效原文不匹配，尚未发送",
                  "请从该会话原文选择 reply_ref 或完整 message_id，勿猜测或删除引用重发。")
