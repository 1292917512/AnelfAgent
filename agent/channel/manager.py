"""频道管理器 -- 频道注册中心 + 入站分发 + 默认回复路由。

替代 AdapterManager（OutputProtocol 部分）和 Action 类。
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any, Dict, Optional, Type

from agent.media_api import unregister_media_components
from core.entity import BaseEntity, EntityRegistry, EntityType
from core.log import log
from core.registration import import_registered_module, registration_transaction
from core.tags import strip_message_meta_tags

from .base import BaseChannel, ChannelStatus
from .config import channels_dir, config_key, is_channel_enabled, register_channel_schema

if TYPE_CHECKING:
    from agent.llm.types import ImageContent

    from .schemas import AdapterMessage, MessageSegment


def list_configured_channels() -> Dict[str, bool]:
    """扫描 channels/ 下所有频道目录，返回 {channel_id: enabled}（含未注册频道）。

    enabled 读统一配置，缺省时使用频道声明的默认值。
    """
    result: Dict[str, bool] = {}
    root = channels_dir()
    if not root.is_dir():
        return result
    for item in sorted(root.iterdir()):
        if not item.is_dir() or item.name.startswith("_"):
            continue
        if not (item / "adapter.py").exists():
            continue
        result[item.name] = is_channel_enabled(item.name)
    return result


def set_channel_enabled(channel_id: str, enabled: bool) -> bool:
    """持久化频道启用状态到统一配置（<channel_id>_enabled 键）。

    已实例化的频道经 ConfigManager 变更监听自动热更内存配置，无需手动同步。
    """
    from core.config import ConfigManager

    ConfigManager.set_persisted({config_key(channel_id, "enabled"): bool(enabled)})
    return True


def load_channel_class(channel_id: str) -> Optional[Type[BaseChannel]]:
    """导入频道 adapter 模块并解析频道类。

    ``CHANNEL_CLASS`` 标准符号优先，缺失时回退扫描模块内的 BaseChannel 子类；
    目录/模块缺失或导入失败返回 None。
    """
    if not (channels_dir() / channel_id / "adapter.py").exists():
        return None
    try:
        mod = import_registered_module(f"channels.{channel_id}.adapter", owner=f"channels.{channel_id}")
    except Exception as exc:
        log(f"频道模块加载失败: {channel_id} - {exc}", "ERROR", tag="通道")
        return None
    channel_cls: Optional[Type[BaseChannel]] = getattr(mod, "CHANNEL_CLASS", None)
    if channel_cls is None:
        for attr_name in dir(mod):
            attr = getattr(mod, attr_name)
            if isinstance(attr, type) and issubclass(attr, BaseChannel) and attr is not BaseChannel:
                channel_cls = attr
                break
    return channel_cls


def get_channel_display(channel_id: str) -> tuple[str, int]:
    """读取频道声明的展示名与排序权重，未实例化时直接读类属性。"""
    channel = get_channel_manager().get(channel_id) or load_channel_class(channel_id)
    return getattr(channel, "display_name", channel_id), int(getattr(channel, "display_order", 100))


def get_channel_display_order(channel_id: str) -> int:
    """读取频道自声明的展示排序权重。"""
    return get_channel_display(channel_id)[1]


class ChannelManager(BaseEntity):
    """频道注册中心 + 入站分发 + 默认回复路由。"""

    _entity_type = EntityType.SERVICE
    _entity_description = "频道管理器 — 管理所有通信频道的注册、路由和生命周期"

    def __init__(self) -> None:
        self._channels: Dict[str, BaseChannel] = {}
        self._channel_map: dict[tuple[str, str], set[str]] = {}
        self._channel_map_max: int = 1000
        self._operation_locks: Dict[str, asyncio.Lock] = {}
        self._desired_running: Dict[str, bool] = {}
        super().__init__()

    # ------------------------------------------------------------------
    # 频道注册
    # ------------------------------------------------------------------

    def register(self, channel: BaseChannel) -> None:
        """注册频道并自动注册其能力工具到 EntityRegistry。"""
        cid = channel.channel_id
        if cid in self._channels:
            log(f"频道 {cid} 已注册，跳过", "WARNING", tag="通道")
            return
        self._channels[cid] = channel
        log(f"频道已注册: {cid} ({channel.display_name})", tag="通道")
        try:
            from .tool_bridge import register_channel_tools
            register_channel_tools(channel)
        except Exception as exc:
            log(f"频道能力工具注册失败: {exc}", "WARNING", tag="通道")

    def register_lightweight(self, channel: Any) -> None:
        """注册轻量频道（仅需 channel_id 和 send_text），跳过能力工具注册。"""
        cid = channel.channel_id
        if cid in self._channels:
            return
        self._channels[cid] = channel
        name = getattr(channel, "display_name", cid)
        log(f"轻量频道已注册: {cid} ({name})", tag="通道")

    def unregister(self, channel_id: str, *, replacing: bool = False) -> None:
        """回收实例、监听和工具；替换实例时保留启停意图与已学习的路由。"""
        channel = self._channels.pop(channel_id, None)
        if channel:
            if not replacing:
                unregister_media_components(f"channels.{channel_id}")
            try:
                from core.config import ConfigManager
                ConfigManager.remove_listener(channel._config_key_prefix, channel._on_config_changed)
            except Exception as exc:
                log(f"频道配置监听移除失败: {channel_id} -> {exc}", "DEBUG", tag="通道")
            try:
                from .tool_bridge import unregister_channel_tools
                unregister_channel_tools(channel_id)
            except Exception as exc:
                log(f"频道工具注销失败: {exc}", "WARNING", tag="通道")
            if isinstance(channel, BaseEntity):
                EntityRegistry.unregister(channel.get_entity_name())
            if not replacing:
                self._desired_running.pop(channel_id, None)
                self._channel_map = {k: v for k, v in self._channel_map.items() if k[0] != channel_id}
            log(f"频道已注销: {channel_id}", tag="通道")

    def get(self, channel_id: str) -> Optional[BaseChannel]:
        return self._channels.get(channel_id)

    def list_channels(self) -> Dict[str, BaseChannel]:
        return dict(self._channels)

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    async def start_all(self) -> None:
        """并发启动所有已注册频道（跳过 deferred_start），总耗时由最慢的单个频道决定。"""
        import asyncio
        tasks = [
            self.start_channel(cid)
            for cid, ch in self._channels.items()
            if not getattr(ch, '_deferred_start', False)
        ]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def stop_all(self) -> None:
        for cid in list(self._channels):
            await self.stop_channel(cid)

    def should_restart(self, channel_id: str, channel: BaseChannel) -> bool:
        """看门狗仅重试仍受管理且没有收到停止意图的实例。"""
        return self._channels.get(channel_id) is channel and self._desired_running.get(channel_id, True)

    def _operation_lock(self, channel_id: str) -> asyncio.Lock:
        return self._operation_locks.setdefault(channel_id, asyncio.Lock())

    async def reload_channel(self, channel_id: str) -> None:
        """串行替换频道源码与实例，与启停和看门狗共用锁且不覆盖停止意图。"""
        from .reload import reload_channel

        async with self._operation_lock(channel_id):
            self._desired_running.setdefault(channel_id, is_channel_enabled(channel_id))
            await reload_channel(self, channel_id)

    async def start_channel(self, channel_id: str) -> bool:
        self._desired_running[channel_id] = True
        async with self._operation_lock(channel_id):
            if not self._desired_running.get(channel_id, False):
                return False
            return await self._start_channel(channel_id)

    async def restart_channel(self, channel_id: str, expected: BaseChannel) -> bool:
        """在锁内核对实例与停止意图，仅恢复仍需运行的故障频道。"""
        async with self._operation_lock(channel_id):
            if not self.should_restart(channel_id, expected):
                return False
            return await self._start_channel(channel_id)

    async def _start_channel(self, channel_id: str) -> bool:
        channel = self._channels.get(channel_id)
        if not channel:
            return False
        initial_status = channel.status
        if initial_status in (ChannelStatus.RUNNING, ChannelStatus.RECONNECTING):
            return True
        if initial_status == ChannelStatus.ERROR and not await self._stop_channel(channel_id):
            return False
        try:
            channel._status = ChannelStatus.STARTING
            await channel.start()
            if channel._status == ChannelStatus.STARTING:
                channel._status = ChannelStatus.RUNNING
            if channel.status not in (ChannelStatus.RUNNING, ChannelStatus.RECONNECTING):
                raise RuntimeError(f"启动结束时频道状态为 {channel.status.value}")
            try:
                from .tool_bridge import register_channel_tools
                register_channel_tools(channel)
            except Exception as exc:
                log(f"频道能力工具注册失败: {exc}", "WARNING", tag="通道")
            return True
        except asyncio.CancelledError:
            await self._cleanup_failed_start(channel_id)
            raise
        except Exception as exc:
            await self._cleanup_failed_start(channel_id)
            log(f"频道启动失败: {channel_id} -> {exc}", "ERROR", tag="通道")
            return False

    async def _cleanup_failed_start(self, channel_id: str) -> None:
        channel = self._channels[channel_id]
        try:
            await asyncio.wait_for(self._stop_channel(channel_id), timeout=5.0)
        except asyncio.TimeoutError:
            log(f"频道启动失败后的资源清理超时: {channel_id}", "ERROR", tag="通道")
        finally:
            channel._status = ChannelStatus.ERROR

    async def stop_channel(self, channel_id: str) -> bool:
        self._desired_running[channel_id] = False
        async with self._operation_lock(channel_id):
            return await self._stop_channel(channel_id)

    async def _stop_channel(self, channel_id: str) -> bool:
        channel = self._channels.get(channel_id)
        if not channel:
            return False
        try:
            await channel.stop()
            channel._status = ChannelStatus.STOPPED
            try:
                from .tool_bridge import unregister_channel_tools
                unregister_channel_tools(channel_id)
            except Exception as exc:
                log(f"频道工具注销失败: {exc}", "WARNING", tag="通道")
            return True
        except asyncio.CancelledError:
            channel._status = ChannelStatus.ERROR
            raise
        except Exception as exc:
            channel._status = ChannelStatus.ERROR
            log(f"频道停止失败: {channel_id} -> {exc}", "ERROR", tag="通道")
            return False
        finally:
            unregister_media_components(f"channels.{channel_id}")

    async def activate_channel(self, channel_id: str) -> bool:
        """动态加载并启动一个未注册的频道（启动期因 enabled=false 被跳过的频道）。

        已注册时退化为 start_channel；目录/模块/频道类缺失或启动失败返回 False。
        """
        self._desired_running[channel_id] = True
        async with self._operation_lock(channel_id):
            if not self._desired_running.get(channel_id, False):
                return False
            return await self._activate_channel(channel_id)

    async def _activate_channel(self, channel_id: str) -> bool:
        registered = self._channels.get(channel_id)
        if registered is not None:
            return await self._start_channel(channel_id)

        channel_dir = channels_dir() / channel_id
        if not (channel_dir / "adapter.py").exists():
            log(f"频道激活失败，目录或 adapter.py 不存在: {channel_id}", "WARNING", tag="通道")
            return False
        # 确保配置 schema/store/watcher 已注册（幂等）——启动后被跳过的频道
        # 或运行时新增的频道目录可能尚未接入统一配置面
        if not register_channel_schema(channel_id):
            return False
        channel_cls = load_channel_class(channel_id)
        if channel_cls is None:
            log(f"频道类未找到: {channel_id}", "ERROR", tag="通道")
            return False

        try:
            # 配置在 BaseChannel.__init__ 中从 ConfigManager 物化（<id>_<field> 键）
            with registration_transaction(f"channels.{channel_id}"):
                channel = channel_cls()
            self.register(channel)
        except Exception as exc:
            log(f"频道实例化失败: {channel_id} - {exc}", "ERROR", tag="通道")
            return False
        return await self._start_channel(channel_id)

    # ------------------------------------------------------------------
    # 入站分发（平台 → AgentApp）
    # ------------------------------------------------------------------

    async def dispatch_inbound(self, channel: BaseChannel, message: Any, *following: AdapterMessage) -> None:
        """同一会话的连续消息一次交给运行时，每条消息保留独立身份和应答状态。"""
        from agent.runtime.agent_app import get_agent_app

        from .schemas import AdapterMessage

        if not isinstance(message, AdapterMessage):
            return
        if any((m.channel.channel_type, m.channel.channel_id, m.session_id, m.sender.user_id) !=
               (message.channel.channel_type, message.channel.channel_id, message.session_id, message.sender.user_id)
               for m in following):
            raise ValueError("合并感知仅限同一发送者和会话")
        first = self._inbound_payload(channel, message)
        if following:
            first["following"] = tuple(self._inbound_payload(channel, m) for m in following)
        await get_agent_app().send_message(**first, wait_for_ingest=True)

    def _inbound_payload(self, channel: BaseChannel, message: AdapterMessage) -> dict[str, Any]:
        from .schemas import ChannelType

        cid = channel.channel_id
        log(f"收到入站消息: [{cid}] {message.sender.user_name}({message.sender.user_id}): {message.content[:80]}", "DEBUG", tag="通道")
        qualify = getattr(channel, "qualify_target", str)
        user_id = qualify(message.sender.user_id)
        target = qualify(message.channel.channel_id)
        group = message.channel.channel_type == ChannelType.GROUP
        self._remember_route(cid, target, group)

        images, media_segments = self._extract_attachments(message)

        return dict(
            user_id=user_id,
            content=message.content,
            user_name=message.sender.user_name or user_id,
            group_id=target if group else 0,
            group_name=message.channel.channel_name if message.channel.channel_name != message.channel.channel_id else "",
            source_timestamp=message.timestamp,
            received_ns=message.received_ns,
            addressed_by=message.addressed_by,
            revision=message.revision,
            to_me=message.is_to_me,
            images=images,
            media_segments=media_segments,
            adapter_key=cid,
            message_id=message.message_id,
            session_id=message.session_id or target,
            reply_to_id=message.reply_to_id,
            reply_content=message.reply_content,
            trigger_mind=message.trigger_mind,
            message_kind=getattr(message.kind, "value", message.kind)
            if getattr(message, "kind", None) else "chat",
        )

    # ------------------------------------------------------------------
    # 默认回复路由（Mind → 来源频道）
    # ------------------------------------------------------------------

    async def reply(self, anything: Any, content: str) -> None:
        """将 Mind 的回复路由到来源频道的 send_text。"""
        channel = self._resolve_channel(anything)
        if not channel:
            log("无法路由回复：未找到来源频道", "ERROR", tag="通道")
            raise RuntimeError("无法路由回复：未找到来源频道")
        log(f"发送回复: [{channel.channel_id}] {content[:80]}", "DEBUG", tag="通道")

        from agent.messages import EverythingGroup
        if isinstance(anything, EverythingGroup) and anything.group_id not in (0, "0", "", None):
            chat_id = str(anything.group_id)
            channel_type = "group"
        else:
            chat_id = str(anything.uid)
            channel_type = "private"

        reply_to = getattr(anything, "adapter_message_id", None) or None
        session_id = str(getattr(anything, "session_id", "") or "")
        # 剥离 LLM 可能模仿历史格式带入的元数据标签（[message_id:xxx] 等）
        content = strip_message_meta_tags(content)
        await channel.send_text(
            chat_id, content, reply_to=reply_to, channel_type=channel_type,
            session_id=session_id,
        )

    async def stream_end(self, full_text: str, anything: Any = None) -> None:
        """流式回复结束，发送最终内容。"""
        if full_text.strip():
            await self.reply(anything, full_text)

    # ------------------------------------------------------------------
    # 内部辅助
    # ------------------------------------------------------------------

    def _remember_route(self, channel_id: str, target_id: str, group: bool) -> None:
        key = (channel_id, target_id)
        kinds = self._channel_map.pop(key, set())
        kinds.add("group" if group else "private")
        self._channel_map[key] = kinds
        if len(self._channel_map) > self._channel_map_max:
            self._channel_map.pop(next(iter(self._channel_map)))

    def resolve_channel_type(self, channel_id: str, target_id: str) -> str:
        """裸 ID 只在目标类型明确时解析，同号群和个人由调用方选定。"""
        kinds = self._channel_map.get((channel_id, target_id))
        channel = self._channels.get(channel_id)
        known_group = getattr(channel, "is_known_group", None)
        if (not kinds or "group" not in kinds) and known_group and known_group(target_id):
            self._remember_route(channel_id, target_id, True)
            kinds = self._channel_map.get((channel_id, target_id))
        if kinds and len(kinds) > 1:
            raise ValueError(f"目标同时是群和个人，请指定 group:{target_id} 或 user:{target_id}")
        return next(iter(kinds)) if kinds else "private"

    def _resolve_channel(self, anything: Any) -> Optional[BaseChannel]:
        """从消息对象解析来源频道。解析失败时返回 None（拒绝发送）。"""
        adapter_key = getattr(anything, "adapter_key", None)
        if adapter_key:
            return self._channels.get(adapter_key)
        group_id = str(getattr(anything, "group_id", "") or "")
        target_id = group_id if group_id not in {"", "0"} else str(getattr(anything, "uid", "") or "")
        candidates = {
            cid for cid, address in self._channel_map
            if target_id and address == target_id and cid in self._channels
        }
        if len(candidates) == 1:
            return self._channels[next(iter(candidates))]
        log(
            f"回复路由解析失败：无法从消息对象确定来源频道 "
            f"(target={target_id}, matches={len(candidates)})",
            "WARNING", tag="通道",
        )
        return None

    @staticmethod
    def _extract_attachments(message: AdapterMessage) -> tuple[list[ImageContent], list[MessageSegment]]:
        """可读图片交给视觉模型，下载信息与相册关系保留在附件段。"""
        from agent.llm.types import ImageContent
        from agent.messages.media import segment_source

        from .schemas import SegmentType

        images: list[ImageContent] = []
        attachments: list[MessageSegment] = []
        for segment in message.segments:
            if segment.type == SegmentType.IMAGE:
                if source := segment_source(segment):
                    images.append(ImageContent(data=source, is_url=source.startswith(("http://", "https://"))))
                # 可读原图供视觉使用。可重取的文件 ID 和组号仍需随原文持久化。
                if segment.file_id and (not source or segment.download_tool or segment.media_group_id):
                    attachments.append(segment)
            elif segment.type in (SegmentType.VOICE, SegmentType.AUDIO, SegmentType.VIDEO, SegmentType.FILE):
                attachments.append(segment)
        return images, attachments

    def get_status_info(self) -> Dict[str, Any]:
        return {
            "channels": {
                cid: ch.get_status_info() for cid, ch in self._channels.items()
            },
            "route_map_size": len(self._channel_map),
        }


# ======================================================================
# 全局单例
# ======================================================================

_channel_manager: Optional[ChannelManager] = None


def get_channel_manager() -> ChannelManager:
    global _channel_manager
    if _channel_manager is None:
        _channel_manager = ChannelManager()
    return _channel_manager
