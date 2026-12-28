"""频道工具桥接（agent.channel.tool_bridge）单元测试。

覆盖：@channel_tool 标记扫描、通用能力工具合并/路由、特有工具命名与 tag、
敏感门控、注册/注销生命周期、forward_message 别名映射。
"""

from __future__ import annotations

import json
from typing import Any, Set

import pytest

import agent.channel.manager as mgr
from agent.channel.base import BaseChannel, ChannelConfig
from agent.channel.channel_types import ChannelCapability
from agent.channel.context import bind_current_channel
from agent.channel.schemas import (
    ChannelInfo,
    ChannelUser,
    HealthStatus,
    SendRequest,
    SendResponse,
)
from agent.channel.tool_bridge import (
    _collect_marked_methods,
    _sensitive_check,
    channel_tool,
    register_channel_tools,
    unregister_channel_tools,
)
from core.config import ConfigManager
from core.entity import EntityRegistry
from core.tool_gate import tool_gate


class _FakeConfig(ChannelConfig):
    pass


class FakeChannel(BaseChannel[_FakeConfig]):
    """测试频道：声明部分能力并标记特有/通用方法。"""

    channel_id = "fake"
    display_name = "Fake"
    capabilities: Set[ChannelCapability] = {
        ChannelCapability.SEND_TEXT,
        ChannelCapability.DELETE_MESSAGE,
        ChannelCapability.BAN_USER,
        ChannelCapability.FORWARD_MESSAGE,
    }
    _Configs = _FakeConfig

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        pass

    async def forward_message(self, request: SendRequest) -> SendResponse:
        return SendResponse(success=True, message_id="m1")

    async def get_self_info(self) -> ChannelUser:
        return ChannelUser(user_id="bot", user_name="bot")

    async def get_user_info(self, user_id: str, channel_id: str) -> ChannelUser:
        return ChannelUser(user_id=user_id, user_name=user_id)

    async def get_channel_info(self, channel_id: str) -> ChannelInfo:
        return ChannelInfo(channel_id=channel_id)

    async def health_check(self) -> HealthStatus:
        return HealthStatus(healthy=True)

    @channel_tool(description="撤回消息", catalog_brief="撤回频道消息")
    async def delete_message(self, chat_id: str, message_id: str, **kwargs: Any) -> str:
        """撤回消息。"""
        return json.dumps({"success": True, "deleted": message_id, "channel_type": kwargs.get("channel_type")})

    @channel_tool(sensitive=True)
    async def ban_user(self, chat_id: str, user_id: str, duration: int = 60, **kwargs: Any) -> str:
        """禁言用户。

        Args:
            chat_id: 群号
            user_id: 用户 ID
            duration: 禁言秒数
        """
        return json.dumps({"success": True, "banned": user_id, "duration": duration})

    @channel_tool(outbound=True)
    async def forward_msg(self, chat_id: str, from_chat_id: str, message_id: str, **kwargs: Any) -> str:
        """转发消息。"""
        return json.dumps({"success": True, "forwarded": message_id})

    @channel_tool(outbound=True, history_label="[戳一戳]")
    async def send_poke(self, chat_id: str, user_id: str, **kwargs: Any) -> str:
        """戳一戳（特有投递工具：无能力映射，注册为 {channel}_send_poke）。"""
        return json.dumps({"success": True, "poked": user_id})

    @channel_tool(catalog_brief="执行频道特有操作")
    async def do_special(self, target: str) -> str:
        """特有方法。

        Args:
            target: 目标
        """
        return json.dumps({"success": True, "target": target})


class FakeChannel2(FakeChannel):
    """第二频道：同名能力实现，验证通用工具合并与多支持者优先级。"""

    channel_id = "fake2"
    capabilities: Set[ChannelCapability] = {
        ChannelCapability.SEND_TEXT,
        ChannelCapability.DELETE_MESSAGE,
    }


@pytest.fixture()
def channel_manager():
    """提供干净的 ChannelManager 单例与桥接状态，并在测试后清理。"""
    old = mgr._channel_manager
    tool_gate.invalidate()
    mgr._channel_manager = mgr.ChannelManager()
    cm = mgr.get_channel_manager()
    created: list[FakeChannel] = []
    yield cm, created
    for ch in created:
        unregister_channel_tools(ch.channel_id)
    mgr._channel_manager = old
    tool_gate.invalidate()


def _make(cm: Any, created: list, cls: Any = FakeChannel) -> Any:
    ch = cls.__new__(cls)
    BaseChannel.__init__(ch)
    created.append(ch)
    cm.register(ch)
    return ch


def _registered(name: str) -> bool:
    return name in EntityRegistry.get_all_names()


class TestCollectMarked:
    def test_collects_decorated_methods(self, channel_manager) -> None:
        cm, created = channel_manager
        ch = _make(cm, created)
        marked = _collect_marked_methods(ch)
        for name in ("delete_message", "ban_user", "forward_msg", "do_special"):
            assert name in marked

    def test_sensitive_meta(self, channel_manager) -> None:
        cm, created = channel_manager
        ch = _make(cm, created)
        marked = _collect_marked_methods(ch)
        assert marked["ban_user"][1].sensitive is True
        assert marked["do_special"][1].sensitive is False


class TestSpecificTools:
    def test_named_with_channel_prefix(self, channel_manager) -> None:
        cm, created = channel_manager
        _make(cm, created)
        assert _registered("fake_do_special")

    def test_schema_has_no_channel_id(self, channel_manager) -> None:
        cm, created = channel_manager
        _make(cm, created)
        schemas = {s["function"]["name"]: s for s in EntityRegistry.get_tool_schemas()}
        props = schemas["fake_do_special"]["function"]["parameters"]["properties"]
        assert "target" in props
        assert "channel_id" not in props

    def test_tagged_with_channel_id(self, channel_manager) -> None:
        cm, created = channel_manager
        _make(cm, created)
        hit = [s["function"]["name"] for s in EntityRegistry.get_tool_schema_by_tags(["fake"])]
        assert "fake_do_special" in hit

    @pytest.mark.asyncio
    async def test_execute_bound_method(self, channel_manager) -> None:
        cm, created = channel_manager
        _make(cm, created)
        res = json.loads(await EntityRegistry.execute_tool("fake_do_special", '{"target":"x"}'))
        assert res["success"] is True
        assert res["target"] == "x"


class TestCommonTools:
    def test_capability_tool_registered(self, channel_manager) -> None:
        cm, created = channel_manager
        _make(cm, created)
        for name in ("delete_message", "ban_user", "forward_message"):
            assert _registered(name), name
        group = next(g for g in EntityRegistry.get_entity_catalog() if g["group"] == "channel_ops")
        assert {"撤回频道消息", "执行频道特有操作"} <= set(group["tool_briefs"])

    def test_capability_tag(self, channel_manager) -> None:
        cm, created = channel_manager
        _make(cm, created)
        hit = [s["function"]["name"] for s in EntityRegistry.get_tool_schema_by_tags(["delete_message"])]
        assert "delete_message" in hit

    def test_schema_has_channel_id_first(self, channel_manager) -> None:
        cm, created = channel_manager
        _make(cm, created)
        schemas = {s["function"]["name"]: s for s in EntityRegistry.get_tool_schemas()}
        params = schemas["ban_user"]["function"]["parameters"]
        props = list(params["properties"])
        assert props[0] == "channel_id"
        assert "duration" in props
        assert set(params["required"]) == {"target_id", "user_id"}

    def test_alias_forward_message_maps_to_forward_msg(self, channel_manager) -> None:
        cm, created = channel_manager
        _make(cm, created)
        schemas = {s["function"]["name"]: s for s in EntityRegistry.get_tool_schemas()}
        props = schemas["forward_message"]["function"]["parameters"]["properties"]
        assert "from_chat_id" in props

    def test_undeclared_capability_not_registered(self, channel_manager) -> None:
        """FakeChannel 未声明 SEND_VIDEO，不应产生 send_video 工具或 fake_send_video。"""
        cm, created = channel_manager
        _make(cm, created)
        assert not _registered("send_video")
        assert not _registered("fake_send_video")

    @pytest.mark.asyncio
    async def test_route_via_contextvar(self, channel_manager) -> None:
        cm, created = channel_manager
        _make(cm, created)
        bind_current_channel("fake")
        res = json.loads(await EntityRegistry.execute_tool(
            "delete_message", '{"chat_id":"group:123","message_id":"9"}'))
        assert res["success"] is True
        assert res["deleted"] == "9"
        # group: 前缀解析后 channel_type 自动注入
        assert res["channel_type"] == "group"

    @pytest.mark.asyncio
    async def test_target_id_alias_maps_to_chat_id(self, channel_manager) -> None:
        """schema 层统一暴露 target_id，调用时映射回适配器方法的 chat_id。"""
        cm, created = channel_manager
        _make(cm, created)
        bind_current_channel("fake")
        res = json.loads(await EntityRegistry.execute_tool(
            "delete_message", '{"target_id":"group:123","message_id":"9"}'))
        assert res["success"] is True
        assert res["deleted"] == "9"
        assert res["channel_type"] == "group"

    @pytest.mark.asyncio
    async def test_route_explicit_channel_id(self, channel_manager) -> None:
        cm, created = channel_manager
        _make(cm, created)
        _make(cm, created, FakeChannel2)
        res = json.loads(await EntityRegistry.execute_tool(
            "delete_message", '{"channel_id":"fake2","chat_id":"1","message_id":"2"}'))
        assert res["success"] is True
        assert res["channel_id"] == "fake2"

    @pytest.mark.asyncio
    async def test_route_no_channel_error(self, channel_manager) -> None:
        cm, created = channel_manager
        _make(cm, created)
        res = json.loads(await EntityRegistry.execute_tool(
            "delete_message", '{"chat_id":"1","message_id":"2"}'))
        assert res["success"] is False
        assert "fake" in res["supporting_channels"]

    @pytest.mark.asyncio
    async def test_route_unsupported_channel_error(self, channel_manager) -> None:
        cm, created = channel_manager
        _make(cm, created)
        _make(cm, created, FakeChannel2)
        res = json.loads(await EntityRegistry.execute_tool(
            "ban_user", '{"channel_id":"fake2","chat_id":"1","user_id":"2"}'))
        assert res["success"] is False
        assert res["supporting_channels"] == ["fake"]


class TestSensitiveGate:
    def test_default_enabled(self) -> None:
        ConfigManager.set("channel_tools_allow_sensitive", True)
        assert _sensitive_check() is True

    def test_disabled_via_config(self) -> None:
        ConfigManager.set("channel_tools_allow_sensitive", False)
        try:
            assert _sensitive_check() is False
        finally:
            ConfigManager.set("channel_tools_allow_sensitive", True)

    @pytest.mark.asyncio
    async def test_sensitive_tool_filtered_when_disabled(self, channel_manager) -> None:
        cm, created = channel_manager
        _make(cm, created)
        ConfigManager.set("channel_tools_allow_sensitive", False)
        try:
            active = await EntityRegistry.get_active_tools(["ban_user", "delete_message"])
            names = [t.name for t in active]
            assert "ban_user" not in names
            assert "delete_message" in names
        finally:
            ConfigManager.set("channel_tools_allow_sensitive", True)


class TestLifecycle:
    def test_unregister_removes_specific(self, channel_manager) -> None:
        cm, created = channel_manager
        _make(cm, created)
        assert _registered("fake_do_special")
        unregister_channel_tools("fake")
        assert not _registered("fake_do_special")

    def test_unregister_rebuilds_common(self, channel_manager) -> None:
        cm, created = channel_manager
        _make(cm, created)
        _make(cm, created, FakeChannel2)
        unregister_channel_tools("fake2")
        assert _registered("delete_message")  # fake 仍支持
        unregister_channel_tools("fake")
        assert not _registered("delete_message")

    def test_register_idempotent(self, channel_manager) -> None:
        cm, created = channel_manager
        ch = _make(cm, created)
        register_channel_tools(ch)
        assert _registered("fake_do_special")
        assert _registered("delete_message")

    def test_manager_unregister_cleans_tools(self, channel_manager) -> None:
        cm, created = channel_manager
        _make(cm, created)
        cm.unregister("fake")
        assert not _registered("fake_do_special")
        assert not _registered("delete_message")


class TestOutboundPipeline:
    """会话投递类工具（outbound）经统一发送管道收口：出站事实面 + 历史固化。"""

    @pytest.fixture(autouse=True)
    def _pipeline_stubs(self, monkeypatch: pytest.MonkeyPatch):
        import agent.channel.outbound_guard as outbound_guard
        import agent.channel.output_tools as output_tools
        from agent.channel.channel_types import ChannelStatus

        outbound_guard._recent.clear()
        monkeypatch.setattr(outbound_guard, "_reply_scopes_provider", None)
        monkeypatch.setattr(outbound_guard, "get_config_bool", lambda key, default: True)
        monkeypatch.setattr(
            outbound_guard, "get_config_int",
            lambda key, default: 180,
        )

        async def _fail_open(_scope: str):
            return None

        monkeypatch.setattr(outbound_guard, "target_has_interaction", _fail_open)
        recorded: list[tuple] = []

        async def _record(target_id, content, channel_type, session_id="", adapter_key="", **kwargs) -> bool:
            recorded.append((target_id, content, channel_type, adapter_key))
            return True

        monkeypatch.setattr(output_tools, "_record_sent_reply", _record)

        # 出站管道要求频道 RUNNING：FakeChannel 未走 start()，替身化为运行态
        monkeypatch.setattr(
            FakeChannel, "status", property(lambda self: ChannelStatus.RUNNING),
        )
        self._recorded = recorded
        yield
        outbound_guard._recent.clear()

    def test_declared_and_common_senders_share_delivery_checks(self, channel_manager) -> None:
        from agent.channel.delivery import is_delivery_tool

        cm, created = channel_manager
        _make(cm, created)
        assert is_delivery_tool("fake_send_poke")
        assert is_delivery_tool("forward_message")
        assert not is_delivery_tool("delete_message")
        assert not is_delivery_tool("fake_do_special")

    @pytest.mark.asyncio
    async def test_specific_outbound_routes_through_pipeline(self, channel_manager) -> None:
        """outbound 特有工具：经 execute_send_action（登记 + 历史固化），频道方法被调用。"""
        import agent.channel.outbound_guard as outbound_guard

        cm, created = channel_manager
        _make(cm, created)
        bind_current_channel("fake")
        res = json.loads(await EntityRegistry.execute_tool(
            "fake_send_poke", '{"target_id":"123","user_id":"42"}'))
        assert res["success"] is True
        assert res["poked"] == "42"
        assert self._recorded == [("123", "[戳一戳]", "private", "fake")]
        # 出站登记（thinker 为 _global——无思维会话绑定）
        assert "user_fake:123" in outbound_guard._recent

    @pytest.mark.asyncio
    async def test_specific_outbound_blocked_by_guard(self, channel_manager) -> None:
        """命中出站事实面回执时频道方法不触达。"""
        import agent.channel.outbound_guard as outbound_guard

        cm, created = channel_manager
        _make(cm, created)
        outbound_guard.bind_reply_scopes(lambda: frozenset({"user_fake:123"}))
        bind_current_channel("fake")
        res = json.loads(await EntityRegistry.execute_tool(
            "fake_send_poke", '{"target_id":"123","user_id":"42"}'))
        assert res["success"] is False
        assert res["guard"] == "reply_active"

    @pytest.mark.asyncio
    async def test_common_outbound_capability_routes_through_pipeline(self, channel_manager) -> None:
        """通用投递能力（forward_message）同样经统一管道。"""
        import agent.channel.outbound_guard as outbound_guard

        cm, created = channel_manager
        _make(cm, created)
        bind_current_channel("fake")
        res = json.loads(await EntityRegistry.execute_tool(
            "forward_message", '{"target_id":"123","from_chat_id":"456","message_id":"9"}'))
        assert res["success"] is True
        assert self._recorded == [("123", "[转发消息]", "private", "fake")]
        assert "user_fake:123" in outbound_guard._recent

    @pytest.mark.asyncio
    async def test_non_outbound_tool_bypasses_pipeline(self, channel_manager) -> None:
        """非投递类工具（delete_message）不经出站管道，不登记。"""
        import agent.channel.outbound_guard as outbound_guard

        cm, created = channel_manager
        _make(cm, created)
        bind_current_channel("fake")
        res = json.loads(await EntityRegistry.execute_tool(
            "delete_message", '{"target_id":"123","message_id":"9"}'))
        assert res["success"] is True
        assert "user_fake:123" not in outbound_guard._recent


async def test_common_tool_address_validation_returns_structured_error(channel_manager):
    from agent.channel.tool_bridge import _make_common_handler

    cm, created = channel_manager
    _make(cm, created)
    handler = _make_common_handler("delete_message", "delete_message")
    result = json.loads(await handler(channel_id="fake", target_id="user_different:shared", message_id="m1"))
    assert result["success"] is False
    assert result["cause"] == "param"
