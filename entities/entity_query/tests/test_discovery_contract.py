"""AI 实体发现沿用完整执行契约，歧义查询不猜测实体。"""
from __future__ import annotations

import json
from typing import Literal
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import BaseModel

from agent.context.assembly import ContextAssembly
from agent.llm.types import ChatResult, ToolCall
from agent.mind.execution.tool_execution import execute_tool_calls
from agent.mind.tool_assembly import ToolAssembly
from core.entity import EntityRegistry
from core.tool_registry import activate_group, deferred_tool, tool
from entities.entity_query.tools import get_entity_config, get_entity_status, list_entity_methods, query_entities


class _QueryOptions(BaseModel):
    mode: Literal["fast", "full"]
    limit: int = 3


@pytest.mark.parametrize("deferred", [False, True])
async def test_find_tool_from_brief_before_loading_methods(deferred: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    group = "discovery_contract"
    name = "discovery_contract_probe"
    brief = "检索试验样本"
    declare = deferred_tool if deferred else tool

    @declare(name=name, group=group, catalog_brief=brief)
    def probe(options: _QueryOptions) -> str:
        """按结构化条件筛选。"""
        return options.mode

    if deferred:
        activate_group(group)
    other = "discovery_contract_sibling"
    EntityRegistry.register_tool(name=other, func=lambda: "ok", group=group)
    try:
        tools = ToolAssembly()
        assembly = ContextAssembly(Mock(), tools)
        prompt = assembly.build_tools_block()
        assert brief in prompt and name not in prompt
        scope = "discovery-contract"
        initial = await tools.get_active_tool_schemas(scope=scope)
        available = {s["function"]["name"] for s in initial}
        assert {"query_entities", "list_entity_methods"} <= available
        assert {name, other}.isdisjoint(available)
        mind = Mock(tool_assembly=tools, memory_store=None)
        mind.model_invoker.get_context_length.return_value = 32000
        monkeypatch.setattr("agent.mind.execution.tool_execution.check_tool_permission", AsyncMock(return_value=None))

        async def lookup(arguments: dict) -> dict:
            chain: list[dict] = []
            raw_args = json.dumps(arguments)
            call = ToolCall("lookup", "list_entity_methods", raw_args,
                            ToolCall.wire_raw("lookup", "list_entity_methods", raw_args))
            await execute_tool_calls(mind, chain, ChatResult(""), [call], 0, available_tool_names=available, scope=scope)
            return json.loads(chain[-1]["content"])

        hit, = json.loads(query_entities(brief))["results"]
        assert hit["name"] == name and hit["group"] == group
        index = await lookup({"group": group})
        assert {m["name"] for m in index["methods"]} == {name, other}
        assert all(set(m) == {"name", "description"} for m in index["methods"])
        assert await tools.get_active_tool_schemas(scope=scope) == initial
        assert (await lookup({"group": group, "method": "query_entities"}))["cause"] == "not_found"
        assert not tools.get_discovered_tool_names(scope)
        detail = await lookup({"tool_args": {"group": group, "method": name}})
        assert "options" in detail["method"]["parameters"]["properties"]
        selected = await tools.get_active_tool_schemas(scope=scope)
        assert selected[:-1] == initial
        native = selected[-1]["function"]
        assert native["name"] == name and native["description"] == ""
        assert native["parameters"]["required"] == ["options"]
        assert detail["method"]["description"] == "按结构化条件筛选。"
        assert "description" in detail["method"]["parameters"]["properties"]["_timeout"]
        assert "description" not in native["parameters"]["properties"]["_timeout"]
        assert next(s["function"]["description"] for s in initial if s["function"]["name"] == "list_entity_methods")
        assert await EntityRegistry.execute_tool(name, '{"options":{"mode":"fast"}}') == "fast"
        assert assembly.build_tools_block() == prompt

        assert EntityRegistry.set_enabled(name, False, persist=False)
        assert brief not in assembly.build_tools_block()
        assert not json.loads(query_entities(brief))["results"]
    finally:
        EntityRegistry.unregister(name)
        EntityRegistry.unregister(other)


def test_discovery_preserves_nested_schema_and_enum() -> None:
    @tool(name="discovery_contract_probe", group="discovery_contract")
    def probe(options: _QueryOptions) -> str:
        return options.mode

    try:
        method = json.loads(list_entity_methods("discovery_contract", "discovery_contract_probe"))["method"]
        schema = EntityRegistry.get_tool_schema_by_names(["discovery_contract_probe"])[0]["function"]
        assert method == schema
        assert '"fast"' in json.dumps(method["parameters"])
        assert '"limit"' in json.dumps(method["parameters"])
    finally:
        EntityRegistry.unregister("discovery_contract_probe")


def test_ambiguous_entity_and_config_queries_return_candidates() -> None:
    names = ("ambiguity_probe_a", "ambiguity_probe_b")
    for name in names:
        EntityRegistry.register_tool(name=name, func=lambda: "ok", group="ambiguity")
        metadata = EntityRegistry.get(name)
        assert metadata is not None
        metadata.config_group_name = "entity/" + name
    try:
        status = json.loads(get_entity_status("ambiguity_probe"))
        config = json.loads(get_entity_config("ambiguity_probe"))
        assert status["cause"] == config["cause"] == "param"
        assert set(status["candidates"]) == set(names)
        assert set(config["candidates"]) == {"entity/" + name for name in names}
    finally:
        for name in names:
            EntityRegistry.unregister(name)


def test_tag_lookup_suggests_actual_groups_without_aliasing() -> None:
    names = ("tag_lookup_a", "tag_lookup_b", "tag_lookup_disabled")
    for name, group in zip(names, ("test_notes", "test_scheduler", "test_disabled"), strict=True):
        EntityRegistry.register_tool(name=name, func=lambda: "ok", group=group, tags=["test_heartbeat"])
    try:
        EntityRegistry.set_enabled(names[-1], False, persist=False)
        result = json.loads(list_entity_methods("test_heartbeat"))
        assert result["cause"] == "not_found"
        assert result["did_you_mean"] == ["test_notes", "test_scheduler"]
        assert "标签" in result["hint"]
        assert "methods" not in result
        assert json.loads(list_entity_methods("test_notes"))["methods"][0]["name"] == names[0]
    finally:
        for name in names:
            EntityRegistry.unregister(name)
