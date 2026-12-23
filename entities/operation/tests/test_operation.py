"""操作实体（entities/operation）单元测试：目录持久化 / 执行降级 / MCP 网关 / 历史。"""

from __future__ import annotations

import json

import pytest

from entities.operation import desktop, executor, framework


@pytest.fixture
def operations_file(tmp_path, monkeypatch):
    target = tmp_path / "operations.json"
    monkeypatch.setattr(framework, "_store_path", lambda: target)
    return target


class TestCatalog:
    def test_builtin_desktop_actions_listed(self, operations_file):
        specs = framework.list_operations()
        ids = [s.id for s in specs]
        assert "desktop.click" in ids and "desktop.type" in ids
        assert all(not s.removable for s in specs if s.kind == "desktop")

    def test_annotation_and_disable_persist(self, operations_file):
        assert framework.set_annotation("desktop.click", "常用左键点击")
        assert framework.set_enabled("desktop.hotkey", False)
        data = json.loads(operations_file.read_text("utf-8"))
        assert data["annotations"]["desktop.click"] == "常用左键点击"
        assert "desktop.hotkey" in data["disabled"]
        spec = framework.get_operation("desktop.click")
        assert spec.annotation == "常用左键点击"
        assert framework.get_operation("desktop.hotkey").enabled is False

    def test_annotation_clears_with_empty(self, operations_file):
        framework.set_annotation("desktop.click", "有")
        assert framework.set_annotation("desktop.click", "")
        assert framework.get_operation("desktop.click").annotation == ""

    def test_annotation_rejects_unknown_op(self, operations_file):
        assert framework.set_annotation("desktop.nope", "x") is False

    def test_mcp_register_override_and_remove(self, operations_file):
        spec = framework.register_mcp_operation(
            server="playwright", tool="playwright__browser_navigate",
            annotation="打开网页", description="Navigate to a URL",
            params=[{"name": "url", "type": "string", "required": True}],
        )
        assert spec.id == "mcp.playwright.browser_navigate"
        # 同 id 覆盖更新
        framework.register_mcp_operation(
            server="playwright", tool="playwright__browser_navigate",
            annotation="导航到网址",
        )
        assert framework.get_operation(spec.id).annotation == "导航到网址"
        assert len([s for s in framework.list_operations() if s.id == spec.id]) == 1
        assert framework.remove_operation(spec.id) is True
        assert framework.get_operation(spec.id) is None

    def test_builtin_not_removable(self, operations_file):
        assert framework.remove_operation("desktop.click") is False


class TestExecutor:
    async def test_disabled_operation_rejected(self, operations_file):
        framework.set_enabled("desktop.click", False)
        outcome = await executor.execute("desktop.click", {"x": 1, "y": 2})
        assert outcome["ok"] is False and "停用" in outcome["error"]

    async def test_unknown_operation(self, operations_file):
        outcome = await executor.execute("mcp.no.nope", {})
        assert outcome["ok"] is False

    @pytest.mark.skipif(desktop.runtime_ready(), reason="本机装有 pyautogui")
    async def test_desktop_missing_runtime_hint(self, operations_file):
        outcome = await executor.execute("desktop.click", {"x": 1, "y": 2})
        assert outcome["ok"] is False and "uv sync" in outcome["error"]

    async def test_mcp_via_gateway_and_history(self, operations_file, monkeypatch):
        framework.register_mcp_operation(
            server="srv", tool="srv__do_thing", annotation="做事",
        )
        calls: list = []

        async def _call(tool: str, args: dict, server: str, original: str) -> str:
            calls.append((tool, args, server, original))
            return json.dumps({"success": True, "result": "干完了"})

        gateway = executor.McpGateway(
            call=_call,
            connected_servers=lambda: {"srv": ["srv__do_thing"]},
            server_status=lambda: [{"name": "srv", "connected": True, "tool_count": 1}],
        )
        monkeypatch.setattr(executor, "mcp_gateway", lambda: gateway)

        outcome = await executor.execute("mcp.srv.do_thing", {"k": 1})
        assert outcome["ok"] is True and outcome["result"] == "干完了"
        assert calls == [("srv__do_thing", {"k": 1}, "srv", "")]
        entry = executor.history(1)[0]
        assert entry["op"] == "mcp.srv.do_thing" and entry["ok"] is True
        assert executor.seconds_since_activity() < 5  # 执行触发活跃窗口

    @pytest.mark.parametrize("payload", [
        {"success": False, "error": "boom"},
        {"ok": False, "message": "boom"},
        {"error": "boom", "outcome": "unknown", "retryable": False},
    ])
    async def test_mcp_error_result_maps_to_failure(self, operations_file, monkeypatch, payload):
        framework.register_mcp_operation(server="srv", tool="srv__bad")

        async def _call(tool: str, args: dict, server: str, original: str) -> str:
            return json.dumps(payload)

        gateway = executor.McpGateway(
            call=_call, connected_servers=lambda: {}, server_status=lambda: [],
        )
        monkeypatch.setattr(executor, "mcp_gateway", lambda: gateway)
        outcome = await executor.execute("mcp.srv.bad", {})
        assert outcome["ok"] is False and "boom" in outcome["error"]
        assert executor.history(1)[0]["ok"] is False
        if "outcome" in payload:
            assert outcome["outcome"] == "unknown" and outcome["retryable"] is False

    @pytest.mark.parametrize("raw", ['[]', 'null', '"done"', 'plain result'])
    async def test_mcp_non_object_results_are_valid(self, operations_file, monkeypatch, raw):
        from unittest.mock import AsyncMock

        framework.register_mcp_operation(server="srv", tool="srv__read")
        gateway = executor.McpGateway(
            call=AsyncMock(return_value=raw), connected_servers=lambda: {}, server_status=lambda: [],
        )
        monkeypatch.setattr(executor, "mcp_gateway", lambda: gateway)
        outcome = await executor.execute("mcp.srv.read")
        assert outcome == {"ok": True, "result": raw}

    async def test_mcp_gateway_absent(self, operations_file):
        framework.register_mcp_operation(server="srv", tool="srv__x")
        outcome = await executor.execute("mcp.srv.x", {})
        assert outcome["ok"] is False and "网关" in outcome["error"]


class TestContextProvider:
    async def test_idle_window_zero_injection(self, operations_file, monkeypatch):
        """静默期（活跃窗口外）零注入——操作语境才触发态势。"""
        from entities.operation.context import OperationProvider

        monkeypatch.setattr(executor, "seconds_since_activity", lambda: float("inf"))
        assert await OperationProvider().provide("scope") is None

    async def test_active_window_renders_linked_ops(self, operations_file, monkeypatch):
        from entities.operation.context import OperationProvider

        framework.register_mcp_operation(
            server="playwright", tool="playwright__browser_navigate",
            annotation="打开网页",
        )
        monkeypatch.setattr(executor, "seconds_since_activity", lambda: 10.0)
        snap = await OperationProvider().provide("user_webui:u1")
        assert snap is not None
        text = snap.content or ""
        assert "mcp.playwright.browser_navigate" in text
        assert "打开网页" in text
        assert "mcp:playwright" in text  # 关联指向执行工具组
        assert "桌面操控" in text  # 纪律行（就绪时）或不可用提示

    async def test_unregistered_servers_not_listed(self, operations_file, monkeypatch):
        """未关联 server 的工具清单不进注入（只列关联，不列目录）。"""
        from entities.operation.context import OperationProvider

        gateway = executor.McpGateway(
            call=None, connected_servers=lambda: {"huge": [f"t{i}" for i in range(194)]},
            server_status=lambda: [],
        )
        monkeypatch.setattr(executor, "mcp_gateway", lambda: gateway)
        monkeypatch.setattr(executor, "seconds_since_activity", lambda: 10.0)
        snap = await OperationProvider().provide("scope")
        text = (snap.content if snap else "") or ""
        assert "huge" not in text


async def test_link_uses_same_persisted_schema_and_route_for_web_and_ai(operations_file, monkeypatch):
    from unittest.mock import AsyncMock

    from helpers.mcp_fakes import make_tool

    from entities.mcp.bridge import MCPBridge
    from entities.operation import tools
    from entities.operation.service import OperationService

    bridge = MCPBridge()
    server = "catalog-test"
    original = "anelf.catalog__select"
    try:
        bridge._sessions[server] = object()
        tool, = bridge._register_tool_entries(server, [make_tool(original, input_schema={
            "type": "object", "required": ["name"], "properties": {"name": {"type": "string"}},
        })])
        call = AsyncMock(return_value="done")
        monkeypatch.setattr(bridge, "_call_bound_tool", call)
        gateway = executor.McpGateway(bridge.call_tool, bridge.get_connected_servers, bridge.list_available_servers)
        monkeypatch.setattr(executor, "mcp_gateway", lambda: gateway)
        svc = OperationService()
        assert "error" in json.loads(tools.register_mcp_operation(server, "select"))
        linked = json.loads(tools.register_mcp_operation(server, original, "选择"))
        op_id = linked["op_id"]
        assert linked["params"] == svc.mcp_tools(server)[0]["params"]
        stored = framework.get_operation(op_id)
        assert stored.params[0]["name"] == "name" and stored.original_tool == original
        assert json.loads(tools.update_operation(op_id, enabled=False))["ok"]
        assert json.loads(tools.update_operation(op_id, note="更新"))["ok"]
        assert not framework.get_operation(op_id).enabled
        assert svc.register_mcp(server, tool, "新名称")["op_id"] == op_id
        assert not (await svc.execute(op_id))["ok"]
        assert svc.update(op_id, enabled=True, note=None)["ok"]
        assert (await svc.execute(op_id, {"name": "ok"}))["ok"]
        call.assert_awaited_once_with(server, original, {"name": "ok"})
        bridge._tool_server_map[tool] = "other"
        assert (await svc.execute(op_id))["retryable"] is False
        assert call.await_count == 1
    finally:
        if "tool" in locals():
            bridge._tool_server_map[tool] = server
        bridge._sessions.clear()
        bridge._cleanup_server_entities(server)
        bridge.shutdown()


def test_storage_failure_is_not_success_or_permission_reset(operations_file, monkeypatch):
    from entities.operation import tools
    from entities.operation.service import OperationService

    operations_file.write_text("invalid", encoding="utf-8")
    assert not framework.get_operation("desktop.click").enabled
    assert "error" in json.loads(tools.update_operation("desktop.click", enabled=True))
    assert operations_file.read_text(encoding="utf-8") == "invalid"
    operations_file.write_text("{}", encoding="utf-8")

    def fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr(framework, "atomic_write_text", fail)
    assert "error" in json.loads(tools.update_operation("desktop.click", enabled=False))
    assert not OperationService().update("desktop.click", enabled=False, note="test")["ok"]


async def test_status_pages_without_reprobing_or_repeating_mcp_content(operations_file, monkeypatch):
    from unittest.mock import AsyncMock

    from entities.operation import tools

    owners = {f"server{i}": [f"tool{n}" for n in range(73)] for i in range(15)}
    gateway = executor.McpGateway(
        call=AsyncMock(), connected_servers=lambda: owners,
        server_status=lambda: [{"name": name, "url": "private-url"} for name in owners],
    )
    monkeypatch.setattr(executor, "mcp_gateway", lambda: gateway)
    probe = AsyncMock(return_value={"desktop": {}})
    monkeypatch.setattr(executor, "local_status", probe)
    executor._record("mcp.test", "mcp", {"arg": "private-arg"}, {"ok": True, "result": "private-body"})
    raw = await tools.operation_status()
    page = json.loads(raw)["mcp"]
    assert "private-" not in raw
    assert len(page["servers"]) == 12 and len(page["more_tools"]) == 12
    assert sum(map(len, page["tools"].values())) == 32
    last = json.loads(await tools.operation_status(offset=page["next_offset"]))["mcp"]
    assert len(last["servers"]) == 3 and "next_offset" not in last
    seen = []
    offset = 0
    while True:
        page = json.loads(await tools.operation_status("server14", offset))["mcp"]
        seen.extend(page["tools"]["server14"])
        if "next_offset" not in page:
            break
        offset = page["next_offset"]
        assert offset == len(seen) <= len(owners["server14"])
    assert seen == owners["server14"]
    assert json.loads(await tools.operation_status(offset=-1))["cause"] == "param"
    assert json.loads(await tools.operation_status("missing"))["cause"] == "not_found"
    probe.assert_awaited_once()


def test_recent_actions_use_receipts_and_most_recent_successful_route(monkeypatch):
    from collections import deque
    from unittest.mock import AsyncMock

    from entities.operation.context import _render_operations, _render_recent

    monkeypatch.setattr(executor, "_history", deque())
    ops = [framework.OperationSpec(id=f"mcp.test.{tool}", kind="mcp", title=tool, description="",
                                   server="test", tool=tool) for tool in ("offline", "b", "a")]
    gateway = executor.McpGateway(AsyncMock(), lambda: {"test": ["a", "b"]}, lambda: [])
    monkeypatch.setattr(executor, "mcp_gateway", lambda: gateway)
    for tool in ("a", "b", "a"):
        executor._record(f"mcp.test.{tool}", "mcp", {}, {
            "error": "remote-body", "outcome": "unknown", "retryable": False, "status": "external-text",
        })
    executor._record("desktop.type", "desktop", {}, {
        "status": "cancelled", "completed": 1, "total": 2, "input_outcome": "partial",
        "verification": "cancelled", "input_released": False,
    })
    rendered = _render_operations(ops)
    assert rendered.index("mcp.test.a") < rendered.index("mcp.test.b") < rendered.index("mcp.test.offline")
    assert "未确认可用" in rendered
    recent = _render_recent()
    assert "remote-body" not in recent and "external-text" not in recent
    assert all(word in recent for word in ("结果未知", "不可自动重试", "1/2", "输入释放未确认", "partial"))
