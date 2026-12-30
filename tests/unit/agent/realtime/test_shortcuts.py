"""按键定稿、Mind 正常工具轮和隔离桌面子进程的联合验证。"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from helpers.think_loop_fakes import FakeMind, FakeToolAssembly, end_reply_result, run_think_loop
from rt_fakes import RATE, FakeApp, FakeSink, FakeStreamAsrProvider, make_delivery, pcm_tone, wait_for

from agent.audio import get_audio_registry
from agent.llm.types import ToolCall
from agent.messages import MessageAssistant
from agent.mind.interrupt import InterruptRegistry
from agent.mind.think_session import think_session
from agent.mind.tool_assembly import ToolAssembly
from agent.realtime import engine as rt
from agent.realtime.session import CallMode
from agent.realtime.shortcuts import Command, LastScroll, parse_shortcut, unique_field
from agent.vision.tools import vision_look
from core.desktop_window import WindowGeometry
from core.entity import EntityRegistry
from core.tool_context import tool_request
from core.tool_errors import ErrorCause, tool_error
from entities.operation import desktop, tools
from entities.operation.tests.conftest import controls as controls
from entities.operation.tests.conftest import framed_worker as framed_worker
from entities.operation.tests.conftest import isolated_worker as isolated_worker


def test_only_complete_low_risk_utterances_are_candidates() -> None:
    for text in ["往下滚一点！", "再往下些", "向下滚动", "请下滚", "Scroll down."]:
        assert parse_shortcut(text) == Command("scroll", amount=-3)
    assert parse_shortcut("上滚一点") == Command("scroll", amount=3)
    assert parse_shortcut("查找搜索框") == Command("find", "搜索")
    assert parse_shortcut("聚焦搜索框") == Command("focus", "搜索")
    assert parse_shortcut("Focus search") == Command("focus", "search")
    previous = LastScroll(WindowGeometry(9, 55, 0, 0, 100, 80), 3)
    assert parse_shortcut("再来一次", previous) == Command("repeat")
    assert parse_shortcut("再来一次") is None
    assert parse_shortcut("再来一次", LastScroll(previous.window, 3, expires=0)) is None
    for text in ["不要下滚", "“向下滚动”", "输入下滚", "怎么向下滚动？", "下滚并提交", "回车", "删除",
                 "点击购买", "输入密码", "告诉我停止按钮在哪", "找邮箱框吗", "聚焦密码框", "查找并发送"]:
        assert parse_shortcut(text) is None


def test_selection_requires_unique_exact_editable_control_in_complete_listing() -> None:
    row = {"name": "搜索", "actions": ["focus", "type"], "control_ref": "only"}
    receipt = {"ok": True, "controls": [row], "truncated": False}
    assert unique_field(receipt, "搜索") == "only"
    assert not unique_field({**receipt, "truncated": True}, "搜索")
    assert not unique_field({**receipt, "controls": [row, row]}, "搜索")
    for changed in ({"actions": ["focus"]}, {"name": "搜索其他人"}, {"focused": True}, {"name": None}):
        assert not unique_field({**receipt, "controls": [{**row, **changed}]}, "搜索")


@pytest.mark.usefixtures("clean_registries")
@pytest.mark.parametrize("case", ["focus", "find", "scroll", "discover", "repeat", "switch", "ambiguous",
                                  "unavailable", "deny", "opt_out", "changed", "merged", "ordinary",
                                  "arguments", "gap", "inspect_switch"])
async def test_voice_uses_standard_reply_tools(
    case: str, app: FakeApp, framed_worker: tuple[Path, dict[str, Any], Path], controls: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log, display, state = framed_worker
    window = WindowGeometry(9, 55, -150, 0, 100, 90)
    display.update(window=window.anchor, size=[520, 220])
    state.write_text(json.dumps(display))
    current = [window]
    monkeypatch.setattr("agent.realtime.shortcuts.active_window", lambda: current[0])
    engine = rt.RealtimeEngine()
    monkeypatch.setattr(rt, "_engine", engine)
    monkeypatch.setattr(engine, "_speaker_facts", AsyncMock(return_value=None))
    session = await engine.start("c", make_delivery(), FakeSink().as_sink(), RATE, CallMode.PTT)
    scope = engine._scope_of(session)
    text = {"find": "查找搜索框", "scroll": "向下滚动", "discover": "向下滚动",
            "repeat": "再来一次", "ordinary": "这个故事后来怎样了"}.get(
        case, "聚焦搜索框")
    if case == "ambiguous":
        data = json.loads(controls[0].read_text())
        data["items"].append({"id": 8, "role": "edit", "name": "搜索"})
        controls[0].write_text(json.dumps(data))
    if case != "opt_out":
        assert engine.desktop_mode("c", True)
    if case == "repeat":
        session.last_scroll = LastScroll(window, 3)
    get_audio_registry().reset()
    get_audio_registry().register(FakeStreamAsrProvider(text))
    approved: list[str] = []
    calls: list[str] = []

    async def permission(tc: ToolCall, *_: Any) -> str | None:
        approved.append(tc.name)
        if tc.name == "desktop_inspect" and case == "inspect_switch":
            current[0] = WindowGeometry(10, 56, 0, 0, 100, 90)
        if tc.name == "desktop_act":
            if case == "arguments":
                tc.arguments = '{"action":"key","keys":"enter"}'
            if case == "gap":
                engine.input_gap("c")
            if case == "switch":
                current[0] = WindowGeometry(10, 56, 0, 0, 100, 90)
            if case == "deny":
                return tool_error("拒绝口令", cause=ErrorCause.PERMISSION)
        return None

    async def execute(tc: ToolCall) -> str:
        calls.append(tc.name)
        if tc.name == "end_reply":
            return '{"ok":true}'
        if tc.name == "list_entity_methods":
            from entities.entity_query.tools import list_entity_methods
            return list_entity_methods(**json.loads(tc.arguments))
        method = {"vision_look": vision_look, "desktop_inspect": tools.desktop_inspect, "desktop_act": tools.desktop_act}
        return await method[tc.name](**json.loads(tc.arguments))

    monkeypatch.setattr("agent.mind.execution.tool_execution.check_tool_permission", permission)
    monkeypatch.setattr(EntityRegistry, "execute_tool_call", execute)
    available = [] if case == "unavailable" else ["desktop_inspect", "desktop_act", "vision_look"]
    assembly = FakeToolAssembly(available)
    if case == "discover":
        assembly = FakeToolAssembly(["list_entity_methods", "desktop_act"])
        catalog = ToolAssembly()
        schema = {"type": "function", "function": {"name": "vision_look"}}
        monkeypatch.setattr(EntityRegistry, "get_tool_schema_by_names",
                            lambda names, *, group: [schema] if names == ["vision_look"] and group == "vision" else [])

        def discover(result: str, available_tool_names: set[str], *, scope: str) -> None:
            catalog.record_method_lookup(result, available_tool_names, scope=scope)
            if "vision_look" in catalog.get_discovered_tool_names(scope):
                assembly.schemas.append(schema)
                assembly.tools_version += 1

        monkeypatch.setattr(assembly, "record_method_lookup", discover)
    mind = FakeMind(rounds=[end_reply_result()], tool_assembly=assembly)
    chain: list[dict[str, Any]] = []
    try:
        await engine.ptt_press("c")
        for _ in range(22):
            await engine.accept_pcm("c", pcm_tone(20))
        await engine.ptt_release("c")
        await wait_for(lambda: bool(app.messages))
        message_id = app.messages[-1]["message_id"]
        target = MessageAssistant(uid="u1", adapter_key="webui")
        target._trace_message_id = message_id
        target._trace_input_preview = text if case != "changed" else "不要操作"
        target._reply_input_ids = frozenset({1, 2} if case == "merged" else {1})
        with think_session(mind.tool_assembly, scope, with_token=False), tool_request(
                scope, message_id=message_id), InterruptRegistry().execution("test", scope):
            await run_think_loop(mind, anything=target, chain=chain, adapter_key="webui",
                                 base_messages=[{"role": "user", "content": text}])
            if case in {"focus", "find", "deny", "ambiguous", "scroll", "repeat", "discover"}:
                duplicate = await desktop.get_controller().run("key", {"keys": "enter"})
                assert duplicate["input_outcome"] == "not_started"
        assert mind.llm_calls == 1
        assert [m["tool_call_id"] for m in chain if m.get("role") == "tool"] == [
            c["id"] for m in chain for c in m.get("tool_calls", [])]
        if case in {"ordinary", "merged", "changed", "opt_out", "unavailable"}:
            assert calls == ["end_reply"]
        elif case == "inspect_switch":
            assert calls == ["end_reply"] and approved == ["desktop_inspect", "end_reply"]
        elif case in {"scroll", "repeat", "discover"}:
            lookup = ["list_entity_methods"] if case == "discover" else []
            assert calls == [*lookup, "vision_look", "desktop_act", "end_reply"]
            notch = 120 if sys.platform == "win32" else 1
            assert [json.loads(line) for line in log.read_text().splitlines() if "scroll" in line] == [
                ["scroll", notch if case == "repeat" else -notch]] * 3
        elif case == "focus":
            assert calls == ["desktop_inspect", "desktop_act", "end_reply"]
            assert json.loads(controls[0].read_text())["focused"] == 2
        else:
            assert calls == ["desktop_inspect", "end_reply"]
            assert ("desktop_act" in approved) == (case in {"switch", "deny", "arguments", "gap"})
            assert "focused" not in json.loads(controls[0].read_text())
        assert set(calls) <= set(approved)
        if case not in {"scroll", "repeat", "discover"}:
            assert not log.exists()
    finally:
        await engine.shutdown_all_sessions()
