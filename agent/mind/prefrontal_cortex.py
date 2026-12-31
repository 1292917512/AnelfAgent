"""Prefrontal Cortex（PFC）：消息队列、待办持久化、短期记忆、媒体暂存与态势路由。

不依赖 Mind；由运行时共享，消息标签经构造注入的 ToolAssembly 激活工具。

模型看到通知的真实类别，待回复用户指定的思考和召回设置独立于通知预览。
Token 影响：沿用用户选择的召回范围和思考预算，不额外请求模型。
缓存影响：队列元数据不写入对话正文和稳定前缀。

职责：
- 消息队列管理（pending_user / pending_group / pending_analysis，按 scope 分桶隔离）
- 待办跨重启持久化（pending_tasks 表双写 + 启动 replay）
- 通用任务队列（错误反馈、AI 自主任务、画像分析等）
- 短期记忆（_temporary，按 scope 分桶）
- 待处理媒体暂存与 scope → adapter 路由表 / 未读计数 / 消息预览
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from itertools import chain
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple, Union

from agent.llm.types import ImageContent
from agent.messages import EntityData, Everything, EverythingGroup, build_entity_scope
from agent.mind.autonomous import MindTask, TaskType
from agent.mind.channel_activity import ChannelSnapshot, ScopeActivity
from agent.mind.pending_inputs import NoticeStatus, PendingConversation, PendingInput, PendingSignal
from agent.mind.perception import optional_input_step
from agent.session_memory import session_preview
from agent.storage.data_center import EverythingData
from agent.utils.unique_queue import UniqueQueue
from core.async_helper import spawn
from core.log import log
from core.tags import etag_all

if TYPE_CHECKING:
    from agent.channel.schemas import MessageSegment
    from agent.mind.tool_assembly import ToolAssembly
    from agent.storage.data_center import ConversationData
    from agent.storage.sqlite_backend import SqliteBackend


_PREVIEW_TAG_RE = re.compile(r"\[[^\]]*\]")


@dataclass(slots=True)
class _Attachments:
    images: list[ImageContent]
    segments: list[MessageSegment]


def _pfc_persist_enabled() -> bool:
    """PFC 待办跨重启持久化开关（配置 pfc_persist_enabled，默认开）。"""
    try:
        from core.config import get_config_bool
        return get_config_bool("pfc_persist_enabled", True)
    except Exception:
        return True


class PrefrontalCortex:
    """消息队列、短期记忆、通知历史与态势路由。"""

    def __init__(
            self,
            everything_data: EverythingData,
            conversation_data: Optional["ConversationData"] = None,
            *, tool_assembly: Optional["ToolAssembly"] = None,
            on_direct_input: Callable[[], None] | None = None,
    ) -> None:
        # 短期记忆按 scope 分桶（跨会话隔离，避免并行会话互相串内容）；
        # 无 scope 的写入进 "_default" 全局桶，读取时与本 scope 桶合并。
        self._temporary: dict[str, list[Dict]] = {}
        self.everything_data = everything_data
        self._conversation_data = conversation_data
        self.tool_assembly = tool_assembly

        # 消息任务队列（元素为 entity_scope 字符串，如 user_qq:123 / user_webui:u#chat_id）
        self.pending_user: UniqueQueue[str] = UniqueQueue()
        self.pending_group: UniqueQueue[str] = UniqueQueue()
        self.pending_analysis: UniqueQueue[tuple[Union[int, str], Union[int, str], str]] = UniqueQueue()
        self._attachments: dict[str, dict[int, _Attachments]] = {}

        # scope → 最新消息信号（预览 / adapter 路由 / to_me / 消息类别）/ 未读计数
        self._pending_signals: dict[str, PendingSignal] = {}
        self._presenting: Counter[tuple[str, int, int]] = Counter()
        self.channel_snapshots: dict[str, ChannelSnapshot] = {}
        self.message_revision = 0
        self.last_revision_row_id = 0
        self._on_direct_input = on_direct_input
        self._direct_input_waiters: set[asyncio.Event] = set()

        # 通用任务（错误反馈、AI 自主任务、画像分析等）
        self._general_tasks: dict[str, MindTask] = {}
        # pending_analysis 条目 (group_id, uid, adapter_key) → 持久化 task_key
        self._analysis_task_keys: dict[tuple, str] = {}

    def observe_channel(self, anything: Everything, *, window_minutes: float) -> None:
        """记录已接收消息的频道活动，不改变未读队列或当前会话。"""
        adapter_key = anything.adapter_key or ""
        scope = anything.entity_scope
        if not adapter_key or not scope:
            return
        if getattr(anything, "revision", None):
            self.last_revision_row_id = max(self.last_revision_row_id, anything._conversation_row_id)
        preview = _PREVIEW_TAG_RE.sub("", anything.get_text_content()[:80]).strip()[:50]
        now = time.time()
        snap = self.channel_snapshots.get(adapter_key)
        if snap is None:
            snap = ChannelSnapshot()
            self.channel_snapshots[adapter_key] = snap
        window = window_minutes * 60
        snap.observe(scope, ScopeActivity(
            last_time=now, last_preview=session_preview(scope, preview),
            last_row_id=getattr(anything, "_conversation_row_id", 0), adapter_key=adapter_key,
            title=session_preview(scope, (getattr(anything, "group_name", "") or "").strip()[:50]),
            sender=session_preview(scope, (getattr(anything, "user_name", "") or "").strip()[:50]),
        ), window)
        self.channel_snapshots = {
            key: value for key, value in self.channel_snapshots.items()
            if key == adapter_key or now - value.last_message_time < window
        }

    # ==================================================================
    # 待办持久化（pending_tasks 表双写，崩溃重启后 replay）
    # ==================================================================

    def _persist_db(self) -> Optional["SqliteBackend"]:
        cd = self._conversation_data
        if cd is None:
            return None
        try:
            return cd.router.sqlite
        except Exception:
            return None

    def _persist_add(self, *, scope: str, kind: str, payload: Dict[str, Any]) -> None:
        """异步双写待办（fire-and-forget；失败仅记日志，不阻塞主流程）。"""
        if not _pfc_persist_enabled():
            return
        db = self._persist_db()
        if db is None:
            return
        try:
            asyncio.get_running_loop()  # 无事件循环（同步/测试上下文）时 spawn 会炸，先探测
        except RuntimeError:
            return  # 跳过持久化

        async def _add() -> None:
            try:
                await db.add_pending_task(
                    scope=scope, kind=kind,
                    payload_json=json.dumps(payload, ensure_ascii=False, default=str),
                )
            except Exception as exc:
                log(f"待办持久化写入失败: {exc}", "DEBUG", tag="PFC")

        spawn(_add(), name="pfc.persist_add")

    def _persist_remove(self, task_key: str) -> None:
        """异步删除已消费待办（fire-and-forget）。"""
        if not task_key or not _pfc_persist_enabled():
            return
        db = self._persist_db()
        if db is None:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _del() -> None:
            try:
                await db.delete_pending_task_by_key(task_key)
            except Exception as exc:
                log(f"待办持久化删除失败: {exc}", "DEBUG", tag="PFC")

        spawn(_del(), name="pfc.persist_remove")

    def restore_persisted_tasks(self, rows: List[Dict[str, Any]]) -> int:
        """启动时 replay 持久化的待办（bootstrap 调用，同步重建内存队列）。

        复用 payload 中的 task_key：消费时按 key 删除对应行，
        行在消费前保留，replay 后再次崩溃也不会丢。
        """
        restored = 0
        for row in rows:
            try:
                payload = json.loads(row.get("payload_json") or "{}")
            except (json.JSONDecodeError, TypeError):
                continue
            key = str(payload.get("task_key") or "")
            kind = row.get("kind", "")
            if kind == "analysis":
                entry = (
                    payload.get("group_id", 0),
                    payload.get("uid", 0),
                    str(payload.get("adapter_key", "") or ""),
                )
                self.pending_analysis.append(entry)
                if key:
                    self._analysis_task_keys[entry] = key
                restored += 1
            elif kind == "general":
                try:
                    task = MindTask(
                        task_type=TaskType(payload.get("task_type", "self_task")),
                        scope=payload.get("scope", ""),
                        preview=payload.get("preview", ""),
                        adapter_key=payload.get("adapter_key", ""),
                        uid=payload.get("uid", 0),
                        group_id=payload.get("group_id", 0),
                        timestamp=payload.get("timestamp", 0.0) or 0.0,
                        metadata=payload.get("metadata", {}) or {},
                    )
                except Exception:
                    continue
                if key in self._general_tasks:
                    continue
                task.task_key = key or uuid.uuid4().hex
                self._general_tasks[task.task_key] = task
                restored += 1
        return restored

    # ==================================================================
    # 短期记忆
    # ==================================================================

    @property
    def max_temp(self) -> int:
        from agent.config import get_mind_config
        return get_mind_config().short_term_memory_size

    def get_group_recent_senders(self, scope: str) -> list[tuple[str, str]]:
        """群聊 scope 的最近发送者列表 [(uid, name), ...]（场景信息用）。"""
        signal = self._pending_signals.get(scope)
        if not signal:
            return []
        return list(dict.fromkeys(item.sender for item in signal.inputs.values() if item.sender))[-10:]

    @property
    def temporary(self) -> list[Dict]:
        """全桶展开视图（管理接口/监控用；LLM 上下文请用 get_temporary(scope)）。"""
        result: list[Dict] = []
        for bucket in self._temporary.values():
            result.extend(bucket)
        return result

    def get_temporary(self, scope: str = "") -> list[Dict]:
        """指定 scope 的短期记忆（_default 全局桶 + 本 scope 桶）。"""
        result = list(self._temporary.get("_default", []))
        if scope and scope != "_default":
            result.extend(self._temporary.get(scope, []))
        return result

    def add_temporary(self, temporary_clip: Dict, scope: str = "") -> None:
        """写入短期记忆到指定 scope 桶（空 scope 进 _default 全局桶）。

        溢出晋升：被容量截尾挤出的最老条目追加到当天 events 日期便签，
        可被文件索引检索，避免静默丢失。
        """
        key = scope or "_default"
        bucket = self._temporary.setdefault(key, [])
        bucket.append(temporary_clip)
        if len(bucket) > self.max_temp:
            overflowed = bucket[:-self.max_temp]
            self._temporary[key] = bucket[-self.max_temp:]
            self._promote_overflow(overflowed, key)

    @staticmethod
    def _promote_overflow(clips: List[Dict], bucket_key: str) -> None:
        """将溢出的短期记忆条目追加到当天 events 日期便签（尽力而为，失败仅记日志）。"""
        if not clips:
            return
        try:
            from agent.memory.notes import append_to_memory_file
            today = time.strftime("%Y-%m-%d")
            now = time.strftime("%H:%M")
            lines = [f"\n## 短期记忆溢出（{now}，桶 {bucket_key}）\n"]
            for clip in clips:
                content = str(clip.get("content", "")).strip().replace("\n", " ")[:500]
                if content:
                    lines.append(f"- {content}")
            if len(lines) > 1:
                append_to_memory_file(f"memory/events/{today}.md", "\n".join(lines) + "\n")
        except Exception as exc:
            log(f"短期记忆溢出晋升失败: {exc}", "DEBUG", tag="思维")

    def delete_temporary(self, index: int) -> bool:
        """按全桶展开视图的索引删除一条短期记忆。"""
        if index < 0:
            return False
        offset = index
        for key in list(self._temporary.keys()):
            bucket = self._temporary[key]
            if offset < len(bucket):
                bucket.pop(offset)
                if not bucket:
                    del self._temporary[key]
                return True
            offset -= len(bucket)
        return False

    def delete_temporary_in_scope(self, scope: str, index: int) -> bool:
        """按 get_temporary(scope) 视图索引删除一条（先 _default 桶后本 scope 桶）。"""
        if index < 0:
            return False
        default_bucket = self._temporary.get("_default", [])
        if index < len(default_bucket):
            default_bucket.pop(index)
            if not default_bucket:
                self._temporary.pop("_default", None)
            return True
        offset = index - len(default_bucket)
        bucket = self._temporary.get(scope, [])
        if scope and scope != "_default" and offset < len(bucket):
            bucket.pop(offset)
            if not bucket:
                self._temporary.pop(scope, None)
            return True
        return False

    def clear_temporary_in_scope(self, scope: str) -> int:
        """清空 get_temporary(scope) 视图覆盖的桶（_default 桶 + 本 scope 桶），返回清除条数。"""
        count = len(self._temporary.pop("_default", []))
        if scope and scope != "_default":
            count += len(self._temporary.pop(scope, []))
        return count

    def clear_temporary(self) -> int:
        count = sum(len(bucket) for bucket in self._temporary.values())
        self._temporary.clear()
        return count

    # ==================================================================
    # 消息入队 / 画像分析触发
    # ==================================================================

    async def append_notification(
        self, scope: str, channel: str, prompt: str, *, ts_ns: int | None = None,
    ) -> bool:
        """将一次性系统事实追加到目标历史；失败返回 False，交由调用方保留通知。"""
        router = getattr(self._conversation_data, "router", None)
        if router is None:
            return False
        try:
            from agent.messages.everything import parse_entity_scope
            from agent.storage.storage_router import StorageDomain
            scope_type, _adapter, _base_id, _session_id = parse_entity_scope(scope)
            if not scope_type:
                return False
            scope_id = scope[len(scope_type) + 1:]
            await router.append(
                StorageDomain.CONVERSATION,
                scope_type=scope_type, scope_id=scope_id,
                role="system", content=prompt, ts_ns=ts_ns if ts_ns is not None else time.time_ns(),
                adapter_key=channel or "", trigger_mind=False,
            )
            return True
        except Exception as exc:
            log(f"一次性通知写入历史失败（回退短期记忆兜底）: scope={scope} ({exc})",
                "WARNING", tag="调度")
            return False

    async def enqueue_reply(self, scope: str, channel: str, preview: str, prompt: str) -> None:
        """先写通知历史，再登记待回复队列与水位；失败保留短期记忆，由调用方唤醒。"""
        from agent.messages import is_conversation_scope
        if not is_conversation_scope(scope):
            log(
                f"拒绝入队不可路由 scope（退化为全局短期记忆）: scope={scope!r} preview={preview[:60]}",
                "WARNING", tag="调度",
            )
            self.add_temporary({"role": "system", "content": prompt})
            return
        timestamp = time.time_ns()
        if not await self.append_notification(scope, channel, prompt, ts_ns=timestamp):
            self.add_temporary({"role": "system", "content": prompt}, scope=scope)
        self.queue_notification(scope, channel, preview, ts_ns=timestamp)

    def queue_notification(self, scope: str, channel: str, preview: str, *, ts_ns: int, replay: bool = False) -> bool:
        """登记已保留的通知。重启后重建信号，同一进程仍在等待的通知只唤醒一次。"""
        if replay and (signal := self._pending_signals.get(scope)) and any(
            item.resume_reply and item.ts == ts_ns and item.preview == preview
            for item in signal.inputs.values()
        ):
            return False
        if scope.startswith("group_"):
            self.pending_group.append(scope)
        else:
            self.pending_user.append(scope)
        self.set_message_preview(scope, preview, created_ts_ns=ts_ns, kind="system", resume_reply=True)
        if channel:
            self.set_adapter_key(scope, channel)
        return True

    @contextmanager
    def watch_direct_input(self) -> Iterator[asyncio.Event]:
        """只监听登记之后新到的私聊和点名。读者自行决定在哪个边界让路。"""
        event = asyncio.Event()
        self._direct_input_waiters.add(event)
        try:
            yield event
        finally:
            self._direct_input_waiters.discard(event)

    async def add_task(
        self, anything: Everything, *following: Everything, on_queued: Callable[[], None] | None = None,
    ) -> None:
        """同批原文与媒体全部可见后唤醒调度器，画像维护在唤醒后进行。"""
        profiles: list[Everything] = []
        for message in (anything, *following):
            if self._register_input(message):
                profiles.append(message)
        if on_queued is not None:
            on_queued()
        for message in profiles:
            if isinstance(message, EverythingGroup) and message.is_group_scope:
                with optional_input_step(message, "群画像"):
                    await self._handle_group_message(message)
            with optional_input_step(message, "用户画像"):
                await self._handle_user_message(message)

    def _register_input(self, anything: Everything) -> bool:
        """登记独立的输入行和附件，返回是否需要更新画像。"""
        scope = anything.entity_scope
        row_id = anything._conversation_row_id
        if row_id and (anything.images or anything.media_segments):
            self._attachments.setdefault(scope, {})[row_id] = _Attachments(
                list(anything.images), list(anything.media_segments),
            )

        item = PendingInput.from_message(anything)
        signal = self._pending_signals.get(scope) or PendingSignal()
        signal.record(item)
        self._pending_signals[scope] = signal
        group = anything if isinstance(anything, EverythingGroup) and anything.is_group_scope else None
        (self.pending_group if group else self.pending_user).append(scope)

        with optional_input_step(anything, "工具标签"):
            self._scan_message_tags(str(anything))
        if item.addressed:
            for event in self._direct_input_waiters:
                event.set()
        if not group or item.to_me:
            self.message_revision += 1
            if self._on_direct_input is not None:
                with optional_input_step(anything, "唤醒等待"):
                    self._on_direct_input()
        return not item.kind

    def _scan_message_tags(self, content: str) -> None:
        """按消息标签唤醒工具（显式映射，全部唤醒语义在此声明）。

        [media_type:image] / [media_file:image:路径]  -> tag "media:{类型}" 工具组
        [channel:qq]                                  -> 该频道专属工具
        其余元数据标签（time/uid/kind 等）不承载工具路由。
        """
        assembly = self.tool_assembly
        if assembly is None:
            return
        channel = dict(reversed(etag_all(content, prefix_only=True))).get("channel")
        if channel:
            assembly.activate_by_tag(channel.lower())
        for key, value in etag_all(content):
            if key in ("media_type", "media_file"):
                # [media_type:image] 的 value 即媒体类型；[media_file:image:path] 取首段
                media_kind = value.split(":", 1)[0] if value else ""
                if media_kind:
                    assembly.activate_by_tag(f"media:{media_kind.lower()}")

    @staticmethod
    def _analysis_threshold() -> int:
        try:
            from agent.config import get_config_provider
            return get_config_provider().mind.conversation_analysis_threshold
        except Exception:
            return 5

    def _enqueue_analysis(
        self, group_id: Union[int, str], uid: Union[int, str], adapter_key: str = ""
    ) -> None:
        """画像分析任务入队（去重），并双写 pending_tasks 表。"""
        entry = (group_id, uid, adapter_key)
        if entry in self.pending_analysis.seen:
            return
        self.pending_analysis.append(entry)
        key = uuid.uuid4().hex
        self._analysis_task_keys[entry] = key
        if group_id not in (0, "0", "", None):
            scope = build_entity_scope("group", adapter_key, str(group_id))
        else:
            scope = build_entity_scope("user", adapter_key, str(uid))
        self._persist_add(scope=scope, kind="analysis", payload={
            "task_key": key, "group_id": group_id, "uid": uid, "adapter_key": adapter_key,
        })

    def requeue_analysis(
        self, group_id: Union[int, str], uid: Union[int, str], adapter_key: str = ""
    ) -> None:
        """分析未能执行时重新入队（去重由 _enqueue_analysis 保证）。"""
        self._enqueue_analysis(group_id, uid, adapter_key)

    async def _handle_group_message(self, anything: EverythingGroup) -> None:
        """群组消息达到阈值时加入画像分析队列，分析后重置计数实现周期性增量更新。"""
        adapter_key = str(getattr(anything, "adapter_key", "") or "")
        group_entity = await self.everything_data.get_anything(anything.group_id, 0, adapter_key)
        conv_count = group_entity.add_conversations_num()
        if conv_count >= self._analysis_threshold():
            self._enqueue_analysis(group_entity.group_id, group_entity.uid or 0, adapter_key)
            group_entity.reset_conversations_num()

    async def _handle_user_message(self, anything: Everything) -> None:
        """用户消息达到阈值时加入画像分析队列；首次出现的用户自动建档。

        达到阈值后重置计数器，实现周期性增量画像更新。
        """
        group_id = anything.group_id if isinstance(anything, EverythingGroup) else 0
        adapter_key = str(getattr(anything, "adapter_key", "") or "")
        if anything.uid is None:
            return
        user_entity = await self.everything_data.get_anything(group_id, anything.uid, adapter_key)
        conv_count = user_entity.add_conversations_num()
        has_personality = bool(user_entity.personality.get("personality"))

        if conv_count == 1 and not has_personality and user_entity.conversation_count == 1:
            self._enqueue_analysis(group_id, user_entity.uid or 0, adapter_key)
        elif conv_count >= self._analysis_threshold():
            self._enqueue_analysis(group_id, user_entity.uid or 0, adapter_key)
            user_entity.reset_conversations_num()

    # ==================================================================
    # 消息任务消费
    # ==================================================================

    def restore_input(self, row: dict) -> bool:
        """重建原始待回复记录，不重写历史、不再次触发画像或工具。"""
        from agent.messages import is_conversation_scope

        scope = build_entity_scope(row["scope_type"], "", row["scope_id"])
        if not is_conversation_scope(scope):
            return False
        signal = self._pending_signals.setdefault(scope, PendingSignal())
        if row["id"] in signal.inputs:
            return False
        group = row["scope_type"] == "group"
        tags = dict(reversed(etag_all(row["content"], prefix_only=True)))
        to_me = tags.get("to_me") == "1"
        uid = tags.get("uid", "")
        signal.record(PendingInput(
            row["ts_ns"], "" if row.get("memory_excluded") else row["content"][:300], row["adapter_key"],
            row_id=row["id"], recovered=True, to_me=to_me, addressed=not group or to_me,
            message_id=tags.get("message_id", ""),
            sender=(uid, tags.get("name", "")) if group and uid and uid != "0" else None,
        ))
        (self.pending_group if group else self.pending_user).append(scope)
        return True

    async def acknowledge_delivery(self, scope: str, row_ids: frozenset[int]) -> None:
        """仅结算成功跨会话投递时已完整展示的来信。"""
        db = self._persist_db()
        if db is not None:
            from core.activity import current_activity_id
            await db.acknowledge_inputs(scope, row_ids, turn_id=current_activity_id.get(), delivered=row_ids)
        self.consume_scope_task(scope, row_ids=row_ids)
        self._release_attachments(scope, row_ids)

    def discard_input(self, scope: str, row_id: int) -> None:
        """仅移除明确撤销的来信及其附件。"""
        row_ids = frozenset({row_id})
        self.consume_scope_task(scope, row_ids=row_ids)
        self._release_attachments(scope, row_ids)
        snapshot = next((snap for snap in self.channel_snapshots.values() if scope in snap.active_scopes), None)
        if snapshot and snapshot.active_scopes[scope].last_row_id == row_id:
            snapshot.discard(scope)

    async def pop_analysis_task(self) -> Optional[EntityData]:
        """身份加载成功后再确认待办，读取失败保留原持久化键。"""
        if self.pending_analysis.is_empty():
            return None
        with self.pending_analysis.claim_left() as entry:
            entity = await self.everything_data.get_anything(*entry)
            if entity is None:
                raise LookupError("画像分析实体尚不可用")
            # 同一人的身份和计数跨群共享，分析材料来自本次排队的会话。
            if entity.group_id != entry[0]:
                entity = entity.model_copy(update={"group_id": entry[0]})
        self._persist_remove(self._analysis_task_keys.pop(entry, ""))
        return entity

    # ==================================================================
    # 通用任务队列
    # ==================================================================

    def add_general_task(self, task: MindTask) -> None:
        key = uuid.uuid4().hex
        self._general_tasks[key] = replace(task, task_key=key)
        self._persist_add(scope=task.scope or "global", kind="general", payload={
            "task_key": key,
            "task_type": task.task_type.value,
            "scope": task.scope,
            "preview": task.preview,
            "adapter_key": task.adapter_key,
            "uid": task.uid,
            "group_id": task.group_id,
            "timestamp": task.timestamp,
            "metadata": task.metadata,
        })

    def peek_general_tasks(self) -> list[MindTask]:
        return list(self._general_tasks.values())

    def get_pending_message_previews(self) -> Dict[str, Tuple[str, str]]:
        """待处理消息预览快照：{scope: (preview, adapter_key)}。"""
        return {
            scope: (session_preview(scope, signal.preview), signal.adapter_key)
            for scope, signal in self._pending_signals.items()
        }

    def consume_general_task(self, index: int) -> bool:
        if not 0 <= index < len(self._general_tasks):
            return False
        return bool(self.acknowledge_general_tasks({list(self._general_tasks)[index]}))

    def clear_general_tasks(self) -> int:
        return self.acknowledge_general_tasks(set(self._general_tasks))

    def acknowledge_general_tasks(self, keys: set[str]) -> int:
        """只确认决策输入中的待办，按键处理并发增删。"""
        removed = 0
        for key in keys:
            if self._general_tasks.pop(key, None) is not None:
                self._persist_remove(key)
                removed += 1
        return removed

    # ==================================================================
    # 态势感知 / 路由
    # ==================================================================

    def pending_scopes(self) -> list[str]:
        """按等待时间快照排队会话，无需解析身份或读取正文。"""
        def waiting_since(scope: str) -> int:
            signal = self._pending_signals.get(scope)
            return signal.waiting_since_ns if signal else 0

        return sorted(chain(self.pending_user.queue, self.pending_group.queue), key=waiting_since)

    @contextmanager
    def presenting_notifications(self, messages: list[dict]) -> Iterator[None]:
        """只读跟踪在途请求中的完整来信。取消、失败和重试都不改变待办的展示进度。"""
        keys = [(source["scope"], source["id"], source["ts_ns"]) for message in messages
                if (source := message.get("_source")) and source.get("origin") == "cross_channel_narrative"
                and source.get("id") and source.get("scope") and source.get("ts_ns")]
        self._presenting.update(keys)
        try:
            yield
        finally:
            for key in keys:
                self._presenting[key] -= 1
                if not self._presenting[key]:
                    del self._presenting[key]

    def observe_notifications(self, messages: list[dict]) -> None:
        """模型完成一次调用后确认可见范围。通知预览不授予投递确认权，也不消费来信。"""
        now = time.time_ns()
        for message in messages:
            source = message.get("_source") or {}
            origin = source.get("origin")
            if origin not in {"cross_channel_narrative", "session_notification"}:
                continue
            for scope, key, ts in source.get("previews", ()):
                if signal := self._pending_signals.get(scope):
                    signal.observe_notice(key, ts, now, full=False)
            if signal := self._pending_signals.get(source.get("scope", "")):
                signal.observe_notice(source.get("id") or source.get("input_key", 0), source.get("ts_ns", 0), now,
                                      full=origin == "cross_channel_narrative")

    def peek_all_tasks(self) -> List[Tuple[str, str, str, str]]:
        """查看所有待处理消息任务（不消费）。

        返回 (scope, base_uid, base_group_id, preview) 四元组；
        base id 从 scope 解析（不含 adapter 前缀与 #session 后缀），私聊项 group_id 为 "0"，反之亦然。
        """
        from agent.messages import parse_entity_scope

        result: List[Tuple[str, str, str, str]] = []
        for scope in self.pending_scopes():
            _, _, identity, _ = parse_entity_scope(scope)
            uid, gid = (identity, "0") if scope in self.pending_user.seen else ("0", identity)
            signal = self._pending_signals.get(scope)
            result.append((scope, uid, gid, session_preview(scope, signal.preview) if signal else ""))
        return result

    def pending_conversations(self) -> list[PendingConversation]:
        """对话工具和面板使用相同的来信、等待时间与展示状态，不读取历史或推进水位。"""
        now = time.time_ns()
        result: list[PendingConversation] = []
        for scope, uid, group_id, preview in self.peek_all_tasks():
            signal = self._pending_signals.get(scope)
            status = signal.notice_status() if signal else NoticeStatus()
            since = signal.waiting_since_ns if signal else 0
            unhandled = signal.oldest_unhandled() if signal and status.count else None
            latest = signal.latest_addressed if signal else None
            entry: PendingConversation = {
                "scope": scope, "uid": uid, "group_id": group_id,
                "preview": session_preview(scope, latest.preview) if latest else preview,
                "adapter_key": self.get_adapter_key(scope), "unread": self.get_unread_count(scope),
                "state": status.state if status.count else "activity", "direct_count": status.count,
                "kind": ("mention" if scope in self.pending_group.seen else "direct") if status.count else "activity",
                "waiting_seconds": max(0, (now - since) // 1_000_000_000) if since else 0,
                "unhandled_seconds": max(0, (now - unhandled[1].waiting_since_ns) // 1_000_000_000) if unhandled else 0,
                "unseen_seconds": max(0, (now - status.next_notice_ns) // 1_000_000_000)
                if status.count and status.state == "pending" else 0,
                "first_shown_seconds": max(0, (status.presented_ns - since) // 1_000_000_000)
                if status.presented_ns and since else None,
            }
            if signal and status.count and status.state == "pending" and self._presenting:
                since_unseen = self._unseen_since(scope, signal)
                entry["unseen_seconds"] = max(0, (now - since_unseen) // 1_000_000_000) if since_unseen else 0
                if not since_unseen:
                    entry["state"] = "presenting"
            result.append(entry)
        return result

    def consume_scope_task(
        self, scope: str, *, through_ts: int | None = None, row_ids: frozenset[int] | None = None,
    ) -> bool:
        """领取整项或确认指定输入，部分确认保留原排队位置。"""
        if not scope:
            return False
        signal = self._pending_signals.get(scope)
        if signal and (through_ts is not None or row_ids is not None):
            rest = signal.remaining(row_ids, through_ts)
            if rest:
                self._pending_signals[scope] = rest
                return False
        self._pending_signals.pop(scope, None)
        removed_user = self._consume_from_queue(self.pending_user, scope)
        removed_group = self._consume_from_queue(self.pending_group, scope)
        return removed_user or removed_group

    def get_unread_count(self, scope: str) -> int:
        """指定 scope 的未读消息数（消费后清零）。"""
        signal = self._pending_signals.get(scope)
        return signal.unread if signal else 0

    @staticmethod
    def _consume_from_queue(queue: UniqueQueue, key: str) -> bool:
        """从去重队列中消费元素。"""
        if key in queue.seen:
            queue.seen.discard(key)
            try:
                queue.queue.remove(key)
            except ValueError:
                log("_consume_from_queue 异常已忽略", "DEBUG")
            return True
        return False

    def has_pending_scope(self, scope: str) -> bool:
        return scope in self.pending_user.seen or scope in self.pending_group.seen

    def _direct_signals(self) -> Iterator[tuple[str, PendingSignal]]:
        for scope in chain(self.pending_user.queue, self.pending_group.queue):
            signal = self._pending_signals.get(scope)
            if signal and signal.first_direct_queued_ns > 0:
                yield scope, signal

    def _unseen_since(self, scope: str, signal: PendingSignal) -> int:
        """只计没有被展示、也没有随请求在途的定向消息，含同一会话中新来的更正。"""
        return min((item.waiting_since_ns for item in signal.inputs.values()
                    if item.addressed and not item.notified_ns
                    and (scope, item.row_id, item.ts) not in self._presenting), default=0)

    def has_pending_direct_input(self) -> bool:
        return any(self._direct_signals())

    def next_direct_input(self) -> tuple[str, int, int] | None:
        """冻结一条未延后的定向来信。只记录作用域、输入键和版本，认领仍在回复入口。"""
        oldest: tuple[int, str, int, int] | None = None
        for scope, signal in self._direct_signals():
            if candidate := signal.oldest_unhandled():
                key, item = candidate
                if oldest is None or item.waiting_since_ns < oldest[0]:
                    oldest = item.waiting_since_ns, scope, key, item.ts
        return oldest[1:] if oldest is not None else None

    def pending_inbox_stats(self) -> tuple[int, int, int]:
        """会话数、最长未结算秒数、最长未展示秒数。只读队列元数据，不取正文和历史。"""
        count = len(self.pending_user) + len(self.pending_group)
        if not count:
            return 0, 0, 0
        now = time.time_ns()
        oldest = unseen = now
        for scope, signal in self._direct_signals():
            oldest = min(oldest, signal.waiting_since_ns)
            if since := self._unseen_since(scope, signal):
                unseen = min(unseen, since)
        return count, (now - oldest) // 1_000_000_000, (now - unseen) // 1_000_000_000

    def has_pending_tasks(self) -> bool:
        return (
                not self.pending_user.is_empty()
                or not self.pending_group.is_empty()
                or bool(self._general_tasks)
        )

    def set_adapter_key(self, scope: str, adapter_key: str) -> None:
        """注册 scope → adapter_key 映射（支撑主动消息路由）。"""
        if scope and adapter_key:
            signal = self._pending_signals.get(scope) or PendingSignal()
            signal.adapter_key = adapter_key
            self._pending_signals[scope] = signal

    def get_adapter_key(self, scope: str) -> str:
        signal = self._pending_signals.get(scope)
        return signal.adapter_key if signal else ""

    def get_pending_signal(self, scope: str) -> Optional[PendingSignal]:
        """取 scope 的最新消息信号（无登记返回 None）。"""
        return self._pending_signals.get(scope)

    def known_scopes(self) -> set[str]:
        """已知会话 scope 全集（待回复队列 + 消息路由登记）。"""
        scopes: set[str] = set(self.pending_user.queue)
        scopes.update(self.pending_group.queue)
        scopes.update(
            scope for scope, signal in self._pending_signals.items() if signal.adapter_key
        )
        return scopes

    def set_message_preview(
        self, scope: str, preview: str, *, created_ts_ns: int | None = None, kind: str = "", resume_reply: bool = False,
    ) -> None:
        """登记待处理预览与到达水位，保留异步写入期间更新的消息。"""
        if scope:
            signal = self._pending_signals.get(scope) or PendingSignal()
            if created_ts_ns is not None and kind and (signal.inputs or signal.created_ts_ns <= created_ts_ns):
                signal.record(PendingInput(created_ts_ns, preview, signal.adapter_key, kind=kind,
                                           resume_reply=resume_reply))
            elif created_ts_ns is None or created_ts_ns >= signal.created_ts_ns:
                signal.created_ts_ns = created_ts_ns or signal.created_ts_ns
                signal.preview, signal.kind = preview, kind
            self._pending_signals[scope] = signal

    # ==================================================================
    # 媒体收集
    # ==================================================================

    def _release_attachments(self, scope: str, row_ids: frozenset[int]) -> None:
        pending = self._attachments.get(scope)
        if pending:
            for row_id in row_ids:
                pending.pop(row_id, None)
            if not pending:
                del self._attachments[scope]

    @contextmanager
    def collect_attachments(
        self, scope: str, *, row_ids: frozenset[int],
    ) -> Iterator[tuple[dict[int, list[ImageContent]], list[MessageSegment]]]:
        """只消费成功并入当前快照的附件；准备失败时整批保留。"""
        pending = self._attachments.get(scope, {})
        ready = {key: item for key, item in pending.items() if key in row_ids}
        yield (
            {key: item.images for key, item in ready.items() if item.images},
            [segment for item in ready.values() for segment in item.segments],
        )
        if ready:
            self._release_attachments(scope, frozenset(ready))
