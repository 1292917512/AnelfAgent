"""长会话模型目录、原始回放与执行事实的边界。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from types import SimpleNamespace

import pytest
from helpers.think_loop_fakes import FakeMind, end_reply_result, run_think_loop, tool_result

from agent.context.compressor import ContextCompressor, _extract_file_operations
from agent.context.message_schema import normalize_for_send
from agent.context.tool_pairing import orphan_tool_call_ids, tool_result_functions
from agent.judgment.evidence import conversation_evidence
from agent.llm.config import LLMClientConfig
from agent.llm.protocol import ChatProtocol
from agent.llm.types import ToolCall
from agent.mind.execution.state import ThinkMode
from agent.mind.execution.tool_execution import _precheck_tool_call
from agent.mind.execution.tool_view import ToolView
from agent.mind.llm_invoker import ModelInvoker
from agent.mind.think_session import think_session
from agent.mind.tool_activation import tool_activation
from agent.mind.tool_assembly import ToolAssembly
from core.config import ConfigManager
from core.entity import EntityRegistry, ToolParam
from core.event_bus import EVENT_THINKING_LLM_END, event_bus

_SCOPE = "reflect:test-tool-view"
_RECEIPT = '{"group":"view_records","method":{"name":"view_lookup"}}'
_MODEL = LLMClientConfig(model="test-view-model", name="test")
_HISTORY = [{"role": "user", "content": "封存记录 A-5172，历史批次已完成。\n" * 1300}]


def _names(tools: list[dict]) -> set[str]:
    return {tool["function"]["name"] for tool in tools}


@pytest.fixture
def assembly() -> Iterator[ToolAssembly]:
    ConfigManager.set("tool_deferred_models", _MODEL.model)
    added = []
    for name, group, tags in [
        ("list_entity_methods", "entity", ["always"]), ("end_reply", "thinking", ["always"]),
        ("view_lookup", "view_records", []), ("view_alt", "view_records", []),
        ("view_awake", "view_sleep", []),
    ]:
        if EntityRegistry.get(name) is not None:
            continue
        assert EntityRegistry.register_tool(
            name, lambda: "ok", group=group, tags=tags, params=[ToolParam(name="key")],
            allow_sleep=group == "view_sleep", sleep_brief="查询" if group == "view_sleep" else "",
            meta={"concurrency_safe": True},
        )
        added.append(name)
    try:
        yield ToolAssembly()
    finally:
        tool_activation.clear_scope(_SCOPE)
        for name in added:
            EntityRegistry.unregister(name)


async def _context(ta: ToolAssembly) -> SimpleNamespace:
    return SimpleNamespace(
        mind=SimpleNamespace(models=SimpleNamespace(llm=SimpleNamespace(config=_MODEL)), tool_assembly=ta),
        base_messages=_HISTORY, current_scope=_SCOPE, options=None, blocked_tools=frozenset(),
        tool_chain=[], active_tools=await ta.get_active_tool_schemas(scope=_SCOPE),
    )


async def test_anchored_additions_expiry_and_rebuild(assembly: ToolAssembly) -> None:
    ctx = await _context(assembly)
    view = ToolView()
    view.prepare(ctx)
    initial = view.tools
    assert initial and "call_loaded_tool" in _names(initial)
    assembly.record_method_lookup(_RECEIPT, _names(ctx.active_tools), scope=_SCOPE)
    ctx.tool_chain.append({"role": "tool", "content": _RECEIPT})
    ctx.active_tools = await assembly.get_active_tool_schemas(scope=_SCOPE)
    view.prepare(ctx)
    first = view.render(ctx.tool_chain)
    assert view.tools == initial and len(first) == 2 and "view_lookup" in first[-1]["content"]
    assert "view_lookup" in _names(ctx.active_tools)
    assert not assembly.extension_names("reflect:other")

    tool_activation.activate("view_sleep", scope=_SCOPE)
    ctx.active_tools = await assembly.get_active_tool_schemas(scope=_SCOPE)
    ctx.tool_chain.append({"role": "tool", "content": "已激活"})
    view.prepare(ctx)
    second = view.render(ctx.tool_chain)
    assert view.tools == initial and second[:2] == first and "view_awake" in second[-1]["content"]
    assert len(second) == 4 and len(ctx.tool_chain) == 2
    assert sum(batch.tokens for batch in view._batches) == ContextCompressor.estimate_tokens(second[1::2])
    assert all("call_loaded_tool" in msg["content"] for msg in second[1::2])

    ctx.tool_chain = [{"role": "user", "content": "压缩后保留的消息"}]
    view.prepare(ctx)
    rebuilt = view.render(ctx.tool_chain)
    assert len(rebuilt) == 2 and all(name in rebuilt[1]["content"] for name in ("view_lookup", "view_awake"))
    tool_activation.deactivate("view_sleep", scope=_SCOPE)
    ctx.active_tools = await assembly.get_active_tool_schemas(scope=_SCOPE)
    view.prepare(ctx)
    assert "view_awake" not in str(view.render(ctx.tool_chain))
    assert view.tools == initial and "view_awake" not in _names(ctx.active_tools)
    tool_activation.activate("view_sleep", scope=_SCOPE)
    resumed = ToolView()
    ctx.active_tools = await assembly.get_active_tool_schemas(scope=_SCOPE)
    resumed.prepare(ctx)
    assert resumed.tools == initial and "view_awake" in str(resumed.render(ctx.tool_chain))
    assembly.clear_dynamic_tools(_SCOPE, force=True)
    assert not assembly.extension_names(_SCOPE)


async def test_original_tools_preserved_when_not_applicable(assembly: ToolAssembly) -> None:
    ctx = await _context(assembly)
    original = ToolView()
    original.prepare(ctx)
    assert original.tools
    prefix = original.tools
    for change in (
        {"base_messages": [{"role": "user", "content": "短消息"}]},
        {"options": {"_model_id": "other"}},
        {"active_tools": ctx.active_tools + [{"function": {"name": "call_loaded_tool"}}]},
        {"active_tools": [{"function": {"name": "view_lookup"}}]},
    ):
        view = ToolView()
        view.prepare(SimpleNamespace(**{**vars(ctx), **change}))
        assert view.tools is None
    assembly.record_method_lookup(
        '{"group":"view_records","method_details":[{"name":"view_lookup"},{"name":"view_alt"}]}',
        _names(ctx.active_tools), scope=_SCOPE,
    )
    ctx.active_tools = await assembly.get_active_tool_schemas(scope=_SCOPE)
    for override in ({"strict": True}, {"parameters": {"type": "object", "properties": {"opt": {"type": "object"}}}}):
        tools = [
            {**tool, "function": {**tool["function"], **override}} if tool["function"]["name"] == "view_alt" else tool
            for tool in ctx.active_tools
        ]
        view = ToolView()
        extended = SimpleNamespace(**{**vars(ctx), "active_tools": tools})
        view.prepare(extended)
        assert view.tools and {"view_lookup", "view_alt"} <= _names(view.tools)
        assert view.tools[:len(prefix)] == prefix
        original.prepare(extended)
        assert original.tools == view.tools
        assert view.render([]) == []


def test_compression_and_judgment_use_actual_methods_in_each_batch() -> None:
    chain: list[dict] = []
    for name, path in (("read_file", "a.md"), ("edit_file", "b.md")):
        raw = ToolCall.from_function("same", "call_loaded_tool", json.dumps({
            "name": name, "arguments": {"file_path": path},
        })).raw
        resolved = {"same": {"name": name, "arguments": json.dumps({"file_path": path})}}
        chain.extend([
            {"role": "assistant", "tool_calls": [raw], "_source": {"origin": "tool_dispatch", "resolved": resolved}},
            {"role": "tool", "tool_call_id": "same", "content": "ok"},
        ])
    assert _extract_file_operations(chain) == {"read": ["a.md"], "written": ["b.md"]}
    for text in (ContextCompressor._render_for_summary(chain), ContextCompressor._fallback_summary(chain),
                 str(conversation_evidence(chain))):
        assert "read_file" in text and "edit_file" in text and "call_loaded_tool" not in text
    assert all(m["tool_calls"][0]["function"]["name"] == "call_loaded_tool" for m in normalize_for_send(chain)[::2])


async def test_live_switch_and_rejected_schema_fall_back_to_native(assembly: ToolAssembly) -> None:
    assembly.record_method_lookup(_RECEIPT, set(), scope=_SCOPE)
    ctx = await _context(assembly)
    view = ToolView()
    view.prepare(ctx)
    assert view.tools and "view_lookup" not in _names(view.tools)
    ConfigManager.set("tool_deferred_models", "")
    view.prepare(ctx)
    assert view.tools is None and not view.render([])
    ConfigManager.set("tool_deferred_models", "other, TEST-VIEW-MODEL")
    view.prepare(ctx)
    assert view.tools and "view_lookup" not in _names(view.tools)

    ConfigManager.set("tool_deferred_models", "responses:test-view-model")
    ctx.mind.models.llm.active_chat_protocol = ChatProtocol.RESPONSES
    view.prepare(ctx)
    assert view.tools
    ctx.mind.models.llm.active_chat_protocol = ChatProtocol.CHAT_COMPLETIONS
    view.prepare(ctx)
    assert view.tools is None and not view.render([])
    ConfigManager.set("tool_deferred_models", "chat_completions:test-view-model")
    view.prepare(ctx)
    assert view.tools

    class Rejected(Exception):
        status_code = 400

    assert not view.fallback_on_schema_error(Rejected("Invalid schema for end_reply"))
    assert not view.fallback_on_schema_error(Rejected("content policy"))
    rejection = Rejected("Invalid schema for function call_loaded_tool")
    assert view.fallback_on_schema_error(rejection) and not view.fallback_on_schema_error(rejection)
    view.prepare(ctx)
    assert view.tools is None and "view_lookup" in _names(ctx.active_tools) and not view.render([])


async def test_stream_schema_rejection_rebuilds_native_before_failover(
    assembly: ToolAssembly, monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Rejected(Exception):
        status_code = 422

    mind = FakeMind(tool_results={"view_lookup": '{"ok":true}'})
    mind.tool_assembly = assembly
    mind.models.llm = SimpleNamespace(config=_MODEL)
    mind.models.config = mind.config
    invoker = ModelInvoker(mind.models)
    mind.model_invoker = invoker
    attempts: list[set[str]] = []

    async def stream(messages: list[dict], tools: list[dict], **kwargs: object) -> object:
        attempts.append(_names(tools))
        has_signatures = any("[动态方法]" in (m.get("content") or "") for m in messages)
        if len(attempts) == 1:
            assert has_signatures
            raise Rejected("Invalid schema for call_loaded_tool")
        assert not has_signatures
        return tool_result("", ["view_lookup"]) if len(attempts) == 2 else end_reply_result()

    monkeypatch.setattr(invoker, "chat_stream_once", stream)
    with think_session(assembly, _SCOPE, with_token=False):
        assembly.record_method_lookup(_RECEIPT, set(), scope=_SCOPE)
        tools = await assembly.get_active_tool_schemas(scope=_SCOPE)
        await run_think_loop(mind, mode=ThinkMode.REFLECT, tools=tools, base_messages=_HISTORY)
    assert attempts == [(_names(tools) - {"view_lookup"}) | {"call_loaded_tool"}, _names(tools), _names(tools)]
    assert mind.executed_tools == ["view_lookup", "end_reply"]


async def test_invalid_or_blocked_call_never_dispatches_and_recovers_native(assembly: ToolAssembly) -> None:
    assembly.record_method_lookup(_RECEIPT, set(), scope=_SCOPE)
    ctx = await _context(assembly)
    for name, args, blocked in [
        ("view_lookup", "not an object", False), ("view_lookup", {}, True),
        ("view_alt", {}, False), ("end_reply", {}, False), ("call_loaded_tool", {}, False),
    ]:
        ctx.blocked_tools = frozenset({"view_lookup"} if blocked else {})
        view = ToolView()
        view.prepare(ctx)
        tc = ToolCall.from_function("id", "call_loaded_tool", json.dumps({"name": name, "arguments": args}))
        assert view.resolve(tc) is tc
        assert _precheck_tool_call(tc, _names(ctx.active_tools), ctx.blocked_tools, None)
        view.prepare(ctx)
        assert view.tools is None and not view.render([])


async def test_catalog_refresh_and_over_budget_signatures(assembly: ToolAssembly) -> None:
    assembly.record_method_lookup(_RECEIPT, set(), scope=_SCOPE)
    ctx = await _context(assembly)
    view = ToolView()
    view.prepare(ctx)
    assert view.render([]) and view.tools and "view_lookup" not in _names(view.tools)
    initial = view.tools
    view.prepare(ctx)
    assert view.tools is initial
    schema = next(t for t in ctx.active_tools if t["function"]["name"] == "view_lookup")
    for choices in (["new_value"], [str(i) for i in range(6000)]):
        params = {"type": "object", "properties": {"sku": {"type": "string", "enum": choices}}}
        changed = {**schema, "function": {**schema["function"], "parameters": params}}
        ctx.active_tools = [changed if t["function"]["name"] == "view_lookup" else t for t in ctx.active_tools]
        view.prepare(ctx)
        if len(choices) == 1:
            assert view.tools == initial and "new_value" in view.render([])[0]["content"]
        else:
            assert view.tools and "view_lookup" in _names(view.tools) and not view.render([])


async def test_stream_and_batch_share_real_calls_but_replay_original_wire(
    assembly: ToolAssembly, monkeypatch: pytest.MonkeyPatch,
) -> None:
    mind = FakeMind(tool_results={"list_entity_methods": _RECEIPT, "view_lookup": '{"ok":true}'})
    mind.tool_assembly = assembly
    mind.models.llm = SimpleNamespace(config=_MODEL)
    mind.models.config = mind.config
    invoker = ModelInvoker(mind.models)
    mind.model_invoker = invoker
    calls = [ToolCall.from_function(str(i), "call_loaded_tool", json.dumps({
        "name": "view_lookup", "arguments": {"key": str(i)},
    })) for i in range(2)]
    result = tool_result("", [])
    result.tool_calls = calls
    result.responses_output = [{"type": "function_call", "call_id": tc.id, **tc.raw["function"]} for tc in calls]
    rounds = [tool_result("", ["list_entity_methods"]), result, end_reply_result()]
    requests: list[tuple[list[dict], list[dict]]] = []
    observed: list[dict] = []
    reads_done = asyncio.Event()
    execute = mind.execute_tool

    async def record_execution(call: ToolCall) -> str:
        output = await execute(call)
        if mind.executed_tools.count("view_lookup") == 2:
            reads_done.set()
        return output

    async def stream(messages: list[dict], tools: list[dict], **kwargs: object) -> object:
        requests.append((messages, tools))
        current = rounds.pop(0)
        if current is result:
            ready = kwargs["on_tool_call_ready"]
            assert callable(ready)
            for call in calls:
                ready(call)
            await asyncio.wait_for(reads_done.wait(), timeout=5)
        return current

    async def observe(payload: dict) -> None:
        observed.append(payload)

    monkeypatch.setattr(mind, "execute_tool", record_execution)
    monkeypatch.setattr(invoker, "chat_stream_once", stream)
    monkeypatch.setattr("agent.mind.llm_invoker._llm_end_transcript_hook_registered", lambda: True)
    event_bus.on(EVENT_THINKING_LLM_END, observe, owner="test:tool-view")
    chain: list[dict] = []
    completion: dict = {}
    try:
        with think_session(assembly, _SCOPE, with_token=False):
            tools = await assembly.get_active_tool_schemas(scope=_SCOPE)
            await run_think_loop(mind, mode=ThinkMode.REFLECT, tools=tools, chain=chain,
                                 base_messages=_HISTORY, completion=completion)
    finally:
        event_bus.off_by_owner("test:tool-view")
    assert mind.executed_tools == ["list_entity_methods", "view_lookup", "view_lookup", "end_reply"]
    assert len(requests) == 3 and requests[0][1] == requests[1][1] == requests[2][1]
    assert all("[工具顺序]" in messages[-1]["content"] for messages, _ in requests)
    assert "call_loaded_tool" in _names(requests[0][1]) and "view_lookup" not in _names(requests[1][1])
    assert "view_lookup" in _names(completion["tools"]) and not assembly.extension_names(_SCOPE)
    assert observed[1]["tool_calls"] == ["view_lookup", "view_lookup"]
    assert "view_lookup" in _names(observed[1]["tools"])
    assert all((m.get("_source") or {}).get("origin") != "tool_signatures" for m in observed[1]["messages"])
    wire = normalize_for_send(chain)
    assert not orphan_tool_call_ids(wire) and all("_source" not in m for m in wire)
    assistant = next(m for m in wire if m.get("responses_output"))
    assert assistant["tool_calls"] == [tc.raw for tc in calls] and assistant["responses_output"] == result.responses_output
    functions = [f for f in tool_result_functions(chain).values() if f["name"] == "view_lookup"]
    assert [json.loads(f["arguments"]) for f in functions] == [{"key": "0"}, {"key": "1"}]
