"""会话待处理输入与预览。时间用于展示与偏好选择，持久消息只按行号确认。"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from itertools import count
from typing import TYPE_CHECKING, Literal, TypedDict

from agent.llm.reply_reasoning import ReplyPreference, ReplyPreferencePatch
from agent.session_memory import session_preview

if TYPE_CHECKING:
    from agent.memory.recall_policy import RecallPolicy
    from agent.messages import Everything


NoticeState = Literal["pending", "preview", "seen", "deferred"]
_TRANSIENT_KEYS = count(-1, -1)


class PendingConversation(TypedDict):
    """同一时刻的队列事实，供主思维和运行态查看。"""

    scope: str
    uid: str
    group_id: str
    preview: str
    adapter_key: str
    state: NoticeState | Literal["activity", "presenting"]
    kind: Literal["direct", "mention", "activity"]
    unread: int
    direct_count: int
    waiting_seconds: int
    unhandled_seconds: int
    unseen_seconds: int
    first_shown_seconds: int | None


@dataclass(frozen=True, slots=True)
class NoticeStatus:
    """本次仍在排队的定向输入。时间只用于调整提醒频率，不改变回复顺序或结算。"""

    state: NoticeState = "pending"
    count: int = 0
    presented_ns: int = 0
    next_notice_ns: int = 0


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
    notified_ns: int = 0
    presented_ns: int = 0
    deferred: bool = False
    resume_reply: bool = False

    @property
    def waiting_since_ns(self) -> int:
        return self.queued_ns or self.received_ns or self.ts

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
    first_resume_ns: int = 0
    latest_addressed: PendingInput | None = field(default=None, repr=False)
    latest_chat: PendingInput | None = field(default=None, repr=False)
    inputs: dict[int, PendingInput] = field(default_factory=dict, repr=False)

    @property
    def reply_reasoning(self) -> ReplyPreference | None:
        item = self.reply_input()
        return item.reply_reasoning if item else None

    @property
    def recall_policy(self) -> RecallPolicy | None:
        return self.latest_chat.recall_policy if self.latest_chat else None

    def reply_input(self, row_ids: frozenset[int] | None = None) -> PendingInput | None:
        """只采用本次读到的定向来信。无偏好表示跟随路由，恢复记录没有会话选择权。"""
        latest = self.latest_addressed
        if latest is None or (not latest.recovered and (row_ids is None or latest.row_id in row_ids)):
            return latest
        return max(
            (item for item in self.inputs.values()
             if item.addressed and not item.recovered and (row_ids is None or item.row_id in row_ids)),
            key=lambda item: (item.ts, item.row_id), default=None,
        )

    def reply_choices(self) -> tuple[tuple[int, ReplyPreference | None], ...]:
        """批量出队时只传递认领所需的偏好，撤回最新消息后可恢复上一条的选择。"""
        if len(self.inputs) < 2 or not any(item.reply_reasoning for item in self.inputs.values()):
            return ()
        return tuple(
            (row, self.inputs[row].reply_reasoning) for row in self.addressed_ids()
            if not self.inputs[row].recovered
        )

    def patch_reply(self, model_id: str, change: ReplyPreferencePatch) -> None:
        """把会话档位更新到原输入，部分领取后重新聚合也能保留选择。"""
        for key, item in self.inputs.items():
            current = item.reply_reasoning
            if not item.addressed or item.recovered or (current and current.model_id != model_id):
                continue
            self._replace_input(key, replace(item, reply_reasoning=change.apply(model_id, current)))

    def _replace_input(self, key: int, updated: PendingInput) -> None:
        item = self.inputs[key]
        self.inputs[key] = updated
        if self.latest_chat is item:
            self.latest_chat = updated
        if self.latest_addressed is item:
            self.latest_addressed = updated

    def notice_item(self, key: int, ts: int) -> PendingInput | None:
        """用持久行号或临时键核对当前输入，时间相同的预览互不确认。"""
        item = self.inputs.get(key)
        if item is None or item.ts != ts or not item.addressed:
            return None
        return item

    def observe_notice(self, key: int, ts: int, now: int, *, full: bool) -> None:
        """按本次请求中的行号标记，后到、已撤回或同文的其他来信不会被一起确认。"""
        item = self.notice_item(key, ts)
        if item is None:
            return
        self._replace_input(key, replace(
            item, notified_ns=now, presented_ns=item.presented_ns or (now if full else 0),
        ))

    def defer_presented(self) -> int:
        """明确选为稍后处理的来信仍留在原队列。未经展示的新输入继续单独提醒。"""
        count = 0
        for key, item in self.inputs.items():
            if item.addressed and item.notified_ns:
                self._replace_input(key, replace(item, deferred=True))
                count += 1
        return count

    def oldest_unhandled(self) -> tuple[int, PendingInput] | None:
        """显式延后的输入保留在队列，新来信独立计时和调度。"""
        return min(
            ((key, item) for key, item in self.inputs.items() if item.addressed and not item.deferred),
            key=lambda pair: pair[1].waiting_since_ns, default=None,
        )

    def notice_status(self) -> NoticeStatus:
        if self.latest_addressed is None:
            return NoticeStatus()
        directed = [item for item in self.inputs.values() if item.addressed]
        fresh = [item for item in directed if not item.notified_ns]
        if fresh:
            since = min(item.waiting_since_ns for item in fresh)
            return NoticeStatus("pending", len(directed), next_notice_ns=since)
        presented = min(item.presented_ns for item in directed)
        if all(item.deferred for item in directed):
            return NoticeStatus("deferred", len(directed), presented)
        # 等待越久越少重复全文，保留简短提示。提醒和实际接手彼此独立。
        last = max(item.notified_ns for item in directed)
        interval = min(600, max(60, (last - self.waiting_since_ns) // 1_000_000_000))
        return NoticeStatus("seen" if presented else "preview", len(directed), presented,
                            next_notice_ns=last + interval * 1_000_000_000)

    @property
    def row_ids(self) -> frozenset[int]:
        return frozenset(key for key in self.inputs if key > 0)

    @property
    def last_addressed_ts_ns(self) -> int:
        return self.latest_addressed.ts if self.latest_addressed else 0

    @property
    def waiting_since_ns(self) -> int:
        """有定向来信时，排队时长不计入更早的群聊闲谈。"""
        return self.first_direct_queued_ns or self.first_unread_ts_ns or self.first_resume_ns

    def timing_input(self) -> PendingInput | None:
        """从本进程最早收到的定向来信计时，未被点名的会话才用普通输入。"""
        return min(
            (item for item in self.inputs.values() if item.received_ns and not item.recovered
             and (item.addressed or self.latest_addressed is None)),
            key=lambda item: item.received_ns, default=None,
        )

    def direct_arrivals(self, row_ids: frozenset[int] | None = None) -> dict[int, int]:
        """本进程收到的定向原话，按行归属，不把普通群消息或恢复任务算作人在等待。"""
        return {key: item.received_ns for key, item in self.inputs.items()
                if item.addressed and not item.recovered and item.received_ns > 0
                and (row_ids is None or key in row_ids)}

    def has_addressed_after(self, row_id: int) -> bool:
        """按入库顺序检查新的定向聊天，不受客户端时钟或后续群聊预览影响。"""
        return self.latest_addressed is not None and any(
            item.addressed and item.row_id > row_id for item in self.inputs.values()
        )

    def addressed_inputs(self, *, for_notice: bool = False) -> list[tuple[int, PendingInput]]:
        """先读最新更正，时间并列时以后入库为准。通知优先返回还未展示的输入。"""
        directed = [(key, item) for key, item in self.inputs.items() if item.addressed]
        if for_notice:
            directed = [(key, item) for key, item in directed if not item.deferred and (item.row_id or item.preview)]
            directed = [(key, item) for key, item in directed if not item.notified_ns] or directed
        directed.sort(key=lambda pair: (pair[1].ts, pair[1].row_id, -pair[0]), reverse=True)
        return directed

    def addressed_ids(self) -> tuple[int, ...]:
        """私聊和群聊 @ 的持久化行号快照。"""
        return tuple(key for key, _ in self.addressed_inputs() if key > 0)

    @property
    def recovered(self) -> bool:
        return any(item.recovered for item in self.inputs.values())

    @property
    def unread(self) -> int:
        return sum(item.kind != "system" or bool(item.row_id) for item in self.inputs.values())

    def record(self, item: PendingInput, *, key: int = 0) -> None:
        key = item.row_id or key or next(_TRANSIENT_KEYS)
        self.inputs[key] = item
        if item.resume_reply:
            self.first_resume_ns = min(self.first_resume_ns or item.ts, item.ts)
        if item.kind != "system":
            self.first_unread_ts_ns = min(self.first_unread_ts_ns or item.ts, item.ts)
        if item.addressed:
            latest = self.latest_addressed
            if latest is None or (item.ts, item.row_id) >= (latest.ts, latest.row_id):
                self.latest_addressed = item
            queued = item.waiting_since_ns
            self.first_direct_queued_ns = min(self.first_direct_queued_ns or queued, queued)
        if not item.kind and (self.latest_chat is None or item.ts >= self.latest_chat.ts):
            self.latest_chat = item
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
        for key, item in self.inputs.items():
            if item.row_id and row_ids is not None:
                if item.row_id in row_ids:
                    continue
            elif through_ts is not None and item.ts <= through_ts:
                continue
            rest.record(item, key=key)
        return rest if rest.inputs else None
