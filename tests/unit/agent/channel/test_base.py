"""BaseChannel v2 抽象基类测试。"""

import json
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from agent.channel.base import BaseChannel, ChannelConfig, ChannelMetadata
from agent.channel.channel_types import ChannelCapability, ChannelStatus
from agent.channel.group_trigger import GroupMentionConfig, sample_unmentioned_group_message
from agent.channel.schemas import (
    AdapterChannel,
    ChannelInfo,
    ChannelType,
    ChannelUser,
    HealthStatus,
    SendRequest,
    SendResponse,
    SendSegment,
)


class DummyConfig(ChannelConfig):
    """测试用配置。"""


def test_percent_is_bounded_and_replays_keep_the_same_wakeup() -> None:
    for invalid in (-1, 100.01, float("nan")):
        with pytest.raises(ValidationError):
            GroupMentionConfig(unmentioned_trigger_percent=invalid)
    messages = [str(i) for i in range(1000)]
    selected = [mid for mid in messages if sample_unmentioned_group_message(12.5, "room", mid)]
    assert 70 < len(selected) < 180
    assert selected == [mid for mid in messages if sample_unmentioned_group_message(12.5, "room", mid)]


def test_selected_group_chat_still_queues_during_reflection() -> None:
    from agent.messages import EverythingGroup
    from agent.mind.perception import should_enqueue_external_message

    msg = EverythingGroup(text_content="普通消息", group_id="group", to_me=False, trigger_mind=True)
    assert should_enqueue_external_message(msg, reflecting=True)
    msg.trigger_mind = False
    assert not should_enqueue_external_message(msg, reflecting=False)
    msg.trigger_mind = True
    msg.message_kind = "event"
    assert not should_enqueue_external_message(msg, reflecting=True)


def test_legacy_route_must_be_unique_and_group_cache_is_bounded() -> None:
    from types import SimpleNamespace

    from agent.channel.manager import ChannelManager

    manager = ChannelManager()
    a, b = DummyChannel(), DummyChannel()
    manager._channels.update({"one": a, "two": b})
    manager._channel_map_max = 2
    manager._remember_route("one", "same", True)
    assert manager._resolve_channel(SimpleNamespace(group_id="same")) is a
    manager._remember_route("two", "same", True)
    assert manager._resolve_channel(SimpleNamespace(group_id="same")) is None
    assert manager._resolve_channel(SimpleNamespace(adapter_key="missing", group_id="same")) is None
    assert manager._resolve_channel(SimpleNamespace(adapter_key="two", group_id="same")) is b
    manager._remember_route("two", "new", True)
    assert manager.resolve_channel_type("one", "same") == "private"


class DummyChannel(BaseChannel[DummyConfig]):
    """测试用频道（最简实现）。"""

    channel_id = "dummy"
    display_name = "Dummy"
    capabilities = {ChannelCapability.SEND_TEXT}
    metadata = ChannelMetadata(name="Dummy", description="Test", version="1.0.0")
    _Configs = DummyConfig

    async def start(self) -> None:
        self._status = ChannelStatus.RUNNING

    async def stop(self) -> None:
        self._status = ChannelStatus.STOPPED

    async def forward_message(self, request: SendRequest) -> SendResponse:
        return SendResponse(success=True, message_id="test-123")

    async def get_self_info(self) -> ChannelUser:
        return ChannelUser(
            platform=self.channel_id,
            user_id="dummy_bot",
            user_name="Dummy Bot",
            is_bot=True,
        )

    async def get_user_info(self, user_id: str, channel_id: str) -> ChannelUser:
        return ChannelUser(platform=self.channel_id, user_id=user_id, user_name=user_id)

    async def get_channel_info(self, channel_id: str) -> ChannelInfo:
        return ChannelInfo(
            channel_id=channel_id,
            channel_name="Dummy Channel",
            channel_type=ChannelType.PRIVATE,
        )

    async def health_check(self) -> HealthStatus:
        return HealthStatus(healthy=True, detail="OK")


@pytest.mark.asyncio
async def test_channel_instantiation():
    """测试频道实例化。"""
    ch = DummyChannel()
    assert ch.channel_id == "dummy"
    assert ch.display_name == "Dummy"
    assert ChannelCapability.SEND_TEXT in ch.capabilities
    assert ch.metadata.name == "Dummy"
    assert ch.metadata.version == "1.0.0"


@pytest.mark.asyncio
async def test_channel_lifecycle():
    """测试频道生命周期。"""
    ch = DummyChannel()
    assert ch.status == ChannelStatus.STOPPED

    await ch.start()
    assert ch.status == ChannelStatus.RUNNING

    await ch.stop()
    assert ch.status == ChannelStatus.STOPPED


@pytest.mark.asyncio
async def test_forward_message():
    """测试统一发送入口。"""
    ch = DummyChannel()
    req = SendRequest(
        adapter_key="dummy",
        channel=AdapterChannel(channel_id="test", channel_type=ChannelType.PRIVATE),
        segments=[SendSegment(type="text", content="Hello")],
    )
    resp = await ch.forward_message(req)
    assert resp.success
    assert resp.message_id == "test-123"


@pytest.mark.asyncio
async def test_send_text_convenience():
    """测试 send_text 便捷方法（内部走 forward_message）。"""
    ch = DummyChannel()
    result = await ch.send_text("test", "Hello")
    import json
    data = json.loads(result)
    assert data["success"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "media"),
    [
        ("send_photo", "image.png"),
        ("send_video", "video.mp4"),
        ("send_audio", "audio.mp3"),
        ("send_voice", "voice.ogg"),
        ("send_file", "report.pdf"),
    ],
)
async def test_media_convenience_preserves_session(method: str, media: str):
    ch = DummyChannel()
    ch.forward_message = AsyncMock(return_value=SendResponse(success=True, message_id="mid"))

    result = await getattr(ch, method)(
        "group-1", media, channel_type="group", session_id="topic-1",
    )

    assert json.loads(result)["success"] is True
    request = ch.forward_message.await_args.args[0]
    assert request.channel.channel_type == ChannelType.GROUP
    assert request.extra["session_id"] == "topic-1"


@pytest.mark.asyncio
async def test_info_queries():
    """测试信息查询。"""
    ch = DummyChannel()

    me = await ch.get_self_info()
    assert me.platform == "dummy"
    assert me.is_bot is True

    user = await ch.get_user_info("user_1", "channel_1")
    assert user.user_id == "user_1"

    channel = await ch.get_channel_info("channel_1")
    assert channel.channel_id == "channel_1"
    assert channel.channel_type == ChannelType.PRIVATE


@pytest.mark.asyncio
async def test_health_check():
    """测试健康探针。"""
    ch = DummyChannel()
    health = await ch.check_health()
    assert health.healthy is True
    assert health.latency_ms is not None


@pytest.mark.asyncio
async def test_config_loading():
    """测试配置加载。"""
    ch = DummyChannel()
    cfg = ch.get_config()
    assert isinstance(cfg, DummyConfig)
    assert cfg.enabled is True  # 默认值


@pytest.mark.asyncio
async def test_get_status_info():
    """测试状态信息。"""
    ch = DummyChannel()
    info = ch.get_status_info()
    assert info["key"] == "dummy"
    assert info["name"] == "Dummy"
    assert info["status"] == "stopped"
    assert "capabilities" in info
    assert "metadata" in info


class SegmentMapChannel(BaseChannel[DummyConfig]):
    """走 _forward_via_segment_map 模板的测试频道（scripted 结果可控）。"""

    channel_id = "segmap"
    display_name = "SegMap"
    capabilities = {ChannelCapability.SEND_TEXT, ChannelCapability.SEND_PHOTO}
    metadata = ChannelMetadata(name="SegMap", description="Test", version="1.0.0")
    _Configs = DummyConfig
    _SEGMENT_SENDERS = {"text": "send_text", "image": "send_photo"}

    fail_on: set = set()

    async def start(self) -> None:
        self._status = ChannelStatus.RUNNING

    async def stop(self) -> None:
        self._status = ChannelStatus.STOPPED

    async def forward_message(self, request: SendRequest) -> SendResponse:
        return await self._forward_via_segment_map(request)

    async def send_text(self, chat_id: str, text: str, **kwargs):
        if "text" in self.fail_on:
            return json.dumps({"success": False, "error": "网络不可达"}, ensure_ascii=False)
        return json.dumps({"success": True, "message_id": f"mid-{text[:4]}"}, ensure_ascii=False)

    async def send_photo(self, chat_id: str, photo: str, caption: str = "", **kwargs):
        if "image" in self.fail_on:
            return json.dumps({"success": False, "error": "文件过大", "code": 413, "hint": "缩小图片"}, ensure_ascii=False)
        return json.dumps({"success": True, "message_id": "mid-img"}, ensure_ascii=False)

    async def send_voice(self, chat_id: str, voice: str, **kwargs):
        """无平台消息 ID 的频道形态（成功但无 message_id）。"""
        return json.dumps({"success": True}, ensure_ascii=False)

    async def get_self_info(self) -> ChannelUser:
        return ChannelUser(platform="segmap", user_id="bot", user_name="Bot")

    async def get_channel_info(self, channel_id: str) -> ChannelInfo:
        return ChannelInfo(channel_id=channel_id, channel_name="t", channel_type=ChannelType.PRIVATE)

    async def health_check(self) -> HealthStatus:
        return HealthStatus(healthy=True)


def _seg_request(*seg_types: str) -> SendRequest:
    segments = [
        SendSegment(type=t, content="正文" if t == "text" else "", file_path="/tmp/x" if t != "text" else "")
        for t in seg_types
    ]
    return SendRequest(
        adapter_key="segmap",
        channel=AdapterChannel(channel_id="c1", channel_type=ChannelType.PRIVATE),
        segments=segments,
    )


class TestSegmentMapFailures:
    """段分发模板的失败显式化契约（不静默跳过、不静默吞错）。"""

    async def test_unmapped_segment_type_explicitly_fails(self):
        """频道未声明支持的段类型：显式失败并列明，而非静默跳过。"""
        ch = SegmentMapChannel()
        ch.fail_on = set()
        resp = await ch.forward_message(_seg_request("text", "video"))
        assert resp.success is False
        assert "video" in resp.error
        assert resp.message_ids  # 已成功的 text 段 id 仍随响应返回

    async def test_inherited_convenience_sender_does_not_recurse(self):
        ch = SegmentMapChannel()
        ch._SEGMENT_SENDERS = {**ch._SEGMENT_SENDERS, "video": "send_video"}
        resp = await ch.forward_message(_seg_request("video"))
        assert resp.success is False
        assert "无发送实现" in (resp.error or "")

    async def test_sender_exception_keeps_processing_later_segments(self):
        ch = SegmentMapChannel()

        async def failed_photo(chat_id: str, photo: str, **kwargs):
            raise RuntimeError("平台断连")

        ch.send_photo = failed_photo
        resp = await ch.forward_message(_seg_request("image", "text"))
        assert resp.success is False
        assert "平台断连" in (resp.error or "")
        assert resp.outcome == "partial" and resp.completed_segments == [2]
        assert resp.confirmed_content == "正文"
        assert resp.message_ids == ["mid-正文"]

    async def test_send_failure_reported_with_reason(self):
        ch = SegmentMapChannel()
        ch.fail_on = {"image"}
        resp = await ch.forward_message(_seg_request("text", "image"))
        assert resp.success is False
        assert "文件过大" in resp.error
        assert (resp.parts_completed, resp.parts_total, resp.completed_segments) == (1, 2, [1])
        assert (resp.retryable, resp.code, resp.hint) == (False, 413, "缩小图片")
        assert resp.message_ids == ["mid-正文"]

    async def test_all_segments_success(self):
        ch = SegmentMapChannel()
        ch.fail_on = set()
        resp = await ch.forward_message(_seg_request("text", "image"))
        assert resp.success is True
        assert resp.message_ids == ["mid-正文", "mid-img"]
        assert resp.message_id == "mid-正文"

    async def test_empty_segments_still_ok(self):
        """空段请求（如审批提示已分流场景）保持成功空响应。"""
        ch = SegmentMapChannel()
        ch.fail_on = set()
        resp = await ch.forward_message(_seg_request())
        assert resp.success is True
        assert resp.message_id is None and not resp.message_ids

    async def test_session_id_is_forwarded_to_segment_sender(self):
        ch = SegmentMapChannel()
        received = {}

        async def send(chat_id, text, **kwargs):
            received.update(kwargs)
            return json.dumps({"success": True})

        ch.send_text = send
        request = _seg_request("text")
        request.extra["session_id"] = "notification"
        resp = await ch.forward_message(request)
        assert resp.success is True
        assert received["session_id"] == "notification"

    async def test_success_without_message_id_is_success(self):
        """无平台 ID 的频道：success 即送达，不因缺 message_id 误判失败。"""
        ch = SegmentMapChannel()
        ch.fail_on = set()
        ch._SEGMENT_SENDERS = {**ch._SEGMENT_SENDERS, "voice": "send_voice"}
        resp = await ch.forward_message(_seg_request("text", "voice"))
        assert resp.success is True
        assert resp.message_ids == ["mid-正文"]  # 有 ID 的段照常收集

    async def test_invalid_json_result_is_failure(self):
        ch = SegmentMapChannel()
        ch.fail_on = set()
        async def _bad(chat_id, text, **kwargs):
            return "not-json"
        ch.send_text = _bad
        resp = await ch.forward_message(_seg_request("text"))
        assert resp.success is False
        assert "返回格式异常" in resp.error

    async def test_failed_sender_retains_partial_platform_ids(self):
        ch = SegmentMapChannel()

        async def partial(chat_id, text, **kwargs):
            return json.dumps({
                "success": False, "error": "后续段失败",
                "message_ids": ["platform-part-1"], "delivered_chunks": 1,
            }, ensure_ascii=False)

        ch.send_text = partial
        resp = await ch.forward_message(_seg_request("text"))
        assert resp.success is False
        assert resp.message_ids == ["platform-part-1"]
        assert resp.message_id == "platform-part-1"
