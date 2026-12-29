"""会话待处理输入与预览。时间用于展示与偏好选择，持久消息只按行号确认。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from agent.llm.reply_reasoning import ReplyPreference
from agent.session_memory import session_preview

if TYPE_CHECKING:
    from agent.memory.recall_policy import RecallPolicy
    from agent.messages import Everything


@dataclass(frozen=True, slots=True)
class PendingInput:
    ts: int
    preview: str
    adapter: str
    row_id: int = 0
    recovered: bool = False
    kind: str = ""
    to_me: bool = False
    addressed: bool = False
    message_id: str = ""
    reply_reasoning: ReplyPreference | None = None
    recall_policy: RecallPolicy | None = None
    sender: tuple[str, str] | None = None
    received_ns: int = 0
    queued_ns: int = 0

    @classmethod
    def from_message(cls, message: Everything) -> PendingInput:
        to_me = bool(getattr(message, "to_me", False))
        kind = "" if message.message_kind in {"", "chat"} else message.message_kind
        group = message.scope_type == "group"
        sender = None
        if group and not kind and message.uid and message.uid != "0":
            sender = (str(message.uid), getattr(message, "user_name", "") or "")
        return cls(
            message.created_ts_ns, session_preview(message.entity_scope, message.get_text_content()[:300]), message.adapter_key,
            received_ns=message._received_ns or message.created_ts_ns, queued_ns=message._queued_ns,
            row_id=message._conversation_row_id, kind=kind, to_me=to_me,
            addressed=not kind and (not group or to_me), message_id=message.adapter_message_id,
            reply_reasoning=message.reply_reasoning, recall_policy=message.recall_policy, sender=sender,
        )


@dataclass(slots=True)
class PendingSignal:
    """聚合预览取最新事件，回复偏好取最新聊天。部分确认后从剩余输入重建。"""

    preview: str = ""
    adapter_key: str = ""
    to_me: bool = False
    kind: str = ""
    message_id: str = ""
    created_ts_ns: int = 0
    first_unread_ts_ns: int = 0
    first_direct_queued_ns: int = 0
    latest_addressed: PendingInput | None = field(default=None, repr=False)
    last_chat_ts_ns: int = 0
    reply_reasoning: ReplyPreference | None = None
    recall_policy: RecallPolicy | None = None
    inputs: dict[int, PendingInput] = field(default_factory=dict, repr=False)

    @property
    def row_ids(self) -> frozenset[int]:
        return frozenset(key for key in self.inputs if key > 0)

    @property
    def last_addressed_ts_ns(self) -> int:
        return self.latest_addressed.ts if self.latest_addressed else 0

    @property
    def waiting_since_ns(self) -> int:
        """有定向来信时，排队时长不计入更早的群聊闲谈。"""
        return self.first_direct_queued_ns or self.first_unread_ts_ns

    def timing_input(self) -> PendingInput | None:
        """从本进程最早收到的定向来信计时，未被点名的会话才用普通输入。"""
        return min(
            (item for item in self.inputs.values() if item.received_ns and not item.recovered
             and (item.addressed or self.latest_addressed is None)),
            key=lambda item: item.received_ns, default=None,
        )

    def has_addressed_after(self, row_id: int) -> bool:
        """按入库顺序检查新的定向聊天，不受客户端时钟或后续群聊预览影响。"""
        return self.latest_addressed is not None and any(
            item.addressed and item.row_id > row_id for item in self.inputs.values()
        )

    def addressed_ids(self) -> tuple[int, ...]:
        """私聊和群聊 @ 的持久化行号快照，先读最新更正，时间并列时以后入库为准。"""
        directed = [item for item in self.inputs.values() if item.row_id and item.addressed]
        directed.sort(key=lambda item: (item.ts, item.row_id), reverse=True)
        return tuple(item.row_id for item in directed)

    @property
    def recovered(self) -> bool:
        return any(item.recovered for item in self.inputs.values())

    @property
    def unread(self) -> int:
        return sum(item.kind != "system" or bool(item.row_id) for item in self.inputs.values())

    def record(self, item: PendingInput) -> None:
        key = item.row_id or -(len(self.inputs) + 1)
        self.inputs[key] = item
        if item.kind != "system":
            self.first_unread_ts_ns = min(self.first_unread_ts_ns or item.ts, item.ts)
        if item.addressed:
            if item.ts >= self.last_addressed_ts_ns:
                self.latest_addressed = item
            queued = item.queued_ns or item.received_ns or item.ts
            self.first_direct_queued_ns = min(self.first_direct_queued_ns or queued, queued)
        if not item.kind and item.ts >= self.last_chat_ts_ns:
            self.last_chat_ts_ns = item.ts
            self.reply_reasoning = item.reply_reasoning
            self.recall_policy = item.recall_policy
        if item.ts >= self.created_ts_ns:
            self.created_ts_ns = item.ts
            self.preview = item.preview
            self.adapter_key = item.adapter or self.adapter_key
            self.message_id = item.message_id
            self.to_me = item.to_me
            self.kind = item.kind

    def remaining(self, row_ids: frozenset[int] | None, through_ts: int | None) -> PendingSignal | None:
        """时间确认只适用于没有持久行号的通知；纯时间快照供无行号的调用方使用。"""
        if not self.inputs:
            return self if through_ts is not None and self.created_ts_ns > through_ts else None
        rest = PendingSignal(adapter_key=self.adapter_key)
        for item in self.inputs.values():
            if item.row_id and row_ids is not None:
                if item.row_id in row_ids:
                    continue
            elif through_ts is not None and item.ts <= through_ts:
                continue
            rest.record(item)
        return rest if rest.inputs else None
