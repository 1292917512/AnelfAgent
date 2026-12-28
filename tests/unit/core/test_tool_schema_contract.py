"""声明的参数结构、模型 schema 与执行入口必须一致。"""

from __future__ import annotations

import inspect
import json
from enum import Enum
from typing import Annotated, Any, Literal

import pytest
from pydantic import BaseModel, Field

from core.entity import EntityRegistry
from core.tool_schema import extract_tool_params, native_tool_signature, parse_docstring_args


class Target(BaseModel):
    name: str
    count: Annotated[int, Field(ge=1)]


class Mode(str, Enum):
    FAST = "fast"


async def structured_probe(options: list[str] | None, target: Target, mode: Literal["fast", "full"] = "fast") -> str:
    return json.dumps({"options": options, "target": target.model_dump(), "mode": mode})


@pytest.fixture(autouse=True)
def registered_probe():
    EntityRegistry.register_tool(
        name="_schema_probe", func=structured_probe, params=extract_tool_params(structured_probe),
    )
    yield
    EntityRegistry.unregister("_schema_probe")


def test_argument_descriptions_keep_continuations_and_stop_at_sections() -> None:
    def example(query: str, depth: str) -> None:
        """查询。

        Args:
            query (str): 完整问题
                示例: 标记 project:jade
            depth: shallow 查事实，
                deep 追关系，
                overview 综合摘要。

        Returns:
            depth: 实际范围
        """

    assert {p.name: p.description for p in extract_tool_params(example)} == {
        "query": "完整问题 示例: 标记 project:jade",
        "depth": "shallow 查事实， deep 追关系， overview 综合摘要。",
    }
    assert parse_docstring_args("Arguments:\n- mode: 可选\n  续行\n- tags: user:x") == {
        "mode": "可选 续行", "tags": "user:x",
    }
    assert parse_docstring_args(":param str key: a:b\n    c:d\n:type key: str\n:param n: 1") == {
        "key": "a:b c:d", "n": "1",
    }


def test_complete_argument_docs_control_display_without_changing_positional_calls() -> None:
    def search(query: str, limit: int = 5, depth: str = "shallow") -> tuple[str, int, str]:
        """查询。

        Args:
            depth: 搜索深度
            query: 问题
            limit: 条数上限
        """
        return query, limit, depth

    assert [p.name for p in extract_tool_params(search)] == ["query", "depth", "limit"]
    assert search("q", 3, "deep") == search(query="q", depth="deep", limit=3)
    search.__doc__ = "Args:\n    depth: 搜索深度"
    assert [p.name for p in extract_tool_params(search)] == ["query", "limit", "depth"]


def test_nested_schema_and_optional_array():
    schema = EntityRegistry.get_tool_schema_by_names(["_schema_probe"])[0]["function"]["parameters"]
    options = schema["properties"]["options"]
    assert options["anyOf"] == [{"items": {"type": "string"}, "type": "array"}, {"type": "null"}]
    assert schema["properties"]["target"]["properties"]["count"]["minimum"] == 1
    assert schema["properties"]["mode"]["enum"] == ["fast", "full"]


def test_native_signature_keeps_named_properties_and_literal_values():
    literal = {"description": "literal data", "title": "literal title"}
    nested = {"type": "object", "description": "help", "properties": {
        "description": {"type": "string", "title": "label"},
        "title": {"const": literal, "default": literal},
    }, "required": ["description"]}
    parameters = {"$defs": {"description": nested}, "oneOf": [{"$ref": "#/$defs/description"}],
                  "items": [{"anyOf": [nested, {"type": "null"}]}], "examples": [literal]}
    full = {"type": "function", "function": {"name": "probe", "description": "usage",
                                             "strict": True, "parameters": parameters}}
    native = native_tool_signature(full)["function"]
    clean = native["parameters"]
    definition = clean["$defs"]["description"]
    assert native["strict"] and native["description"] == ""
    assert "description" not in definition and "examples" not in clean
    assert definition["properties"] == {"description": {"type": "string"}, "title": {"const": literal, "default": literal}}
    assert definition["required"] == ["description"] and clean["oneOf"] == parameters["oneOf"]
    assert clean["items"][0]["anyOf"] == [definition, {"type": "null"}]
    assert nested["description"] == "help" and parameters["examples"] == [literal]


@pytest.mark.parametrize("tags", [[], ["always"]])
async def test_native_catalog_refreshes_contracts_but_only_publishes_always_docs(tags: list[str]) -> None:
    name = "_schema_reload_probe"
    try:
        for description in ("first help", "new help"):
            EntityRegistry.register_tool(name=name, func=structured_probe, description=description,
                                         tags=tags, params=extract_tool_params(structured_probe))
            native, = await EntityRegistry.get_active_tool_schema_by_names([name], native=True)
            full, = EntityRegistry.get_tool_schema_by_names([name])
            assert full["function"]["description"] == description
            assert native["function"]["description"] == (description if tags else "")
            if description == "first help":
                first = native
        assert (first == native) is (not tags)
        EntityRegistry.register_tool(name=name, func=lambda: "", tags=tags)
        updated, = await EntityRegistry.get_active_tool_schema_by_names([name], native=True)
        assert updated["function"]["parameters"] != native["function"]["parameters"]
    finally:
        EntityRegistry.unregister(name)


@pytest.mark.parametrize("deferred", [False, True])
def test_replay_contract_is_host_metadata_and_preserves_model_schema(deferred):
    from core.tool_registry import activate_group, deferred_tool, tool

    def probe(value: str) -> str:
        """Return a value."""
        return value

    schemas = []
    decorator = deferred_tool if deferred else tool
    for replay_safe in (False, True):
        try:
            decorator(name="_replay_contract", group="_replay_contract", concurrency_safe=True,
                      replay_safe=replay_safe)(probe)
            if deferred:
                activate_group("_replay_contract")
            entity = EntityRegistry.get("_replay_contract")
            assert entity.meta.get("replay_safe", False) is replay_safe
            schemas.append(EntityRegistry.get_tool_schema_by_names(["_replay_contract"]))
        finally:
            EntityRegistry.unregister("_replay_contract")
    assert schemas[0] == schemas[1]


@pytest.mark.parametrize("arguments,expected", [
    ({"count": 3, "enabled": True, "ratio": 0.25}, {"count": 3, "enabled": True, "ratio": 0.25}),
    ({"count": "12", "enabled": "false", "ratio": "0.75"}, {"count": 12, "enabled": False, "ratio": 0.75}),
    ({"count": 8.0, "enabled": 1, "ratio": 2}, {"count": 8, "enabled": True, "ratio": 2.0}),
])
async def test_dynamic_signature_preserves_parameter_types(
    monkeypatch: pytest.MonkeyPatch, arguments: dict[str, Any], expected: dict[str, Any],
) -> None:
    def generated(**kwargs: Any) -> str:
        assert isinstance(kwargs["target"], str)
        assert type(kwargs["count"]) is int
        assert type(kwargs["enabled"]) is bool
        assert type(kwargs["ratio"]) is float
        return json.dumps(kwargs)

    monkeypatch.setattr(generated, "__signature__", inspect.Signature([
        inspect.Parameter("target", inspect.Parameter.KEYWORD_ONLY),
        inspect.Parameter("count", inspect.Parameter.KEYWORD_ONLY, annotation=int, default=20),
        inspect.Parameter("enabled", inspect.Parameter.KEYWORD_ONLY, annotation=bool, default=False),
        inspect.Parameter("ratio", inspect.Parameter.KEYWORD_ONLY, annotation=float, default=0.5),
    ]), raising=False)
    EntityRegistry.register_tool(name="_schema_probe", func=generated, params=extract_tool_params(generated))
    schema = EntityRegistry.get_tool_schema_by_names(["_schema_probe"])[0]["function"]["parameters"]
    properties = schema["properties"]
    assert properties["target"]["type"] == "string"
    assert properties["count"]["type"] == "integer"
    assert properties["enabled"]["type"] == "boolean"
    assert properties["ratio"]["type"] == "number"
    params = {param.name: param for param in extract_tool_params(generated)}
    assert params["target"].required
    assert params["count"].default == 20
    assert params["enabled"].default is False
    assert params["ratio"].default == 0.5
    result = json.loads(await EntityRegistry.execute_tool(
        "_schema_probe", json.dumps({"target": 110, **arguments}),
    ))
    assert result == {"target": "110", **expected}


def test_nested_definitions_have_resolvable_distinct_parameter_names():
    def batch(first: list[Target], second: dict[str, Target]) -> None:
        pass

    EntityRegistry.register_tool(name="_schema_probe", func=batch, params=extract_tool_params(batch))
    schema = EntityRegistry.get_tool_schema_by_names(["_schema_probe"])[0]["function"]["parameters"]
    for key, inner in (("first", "items"), ("second", "additionalProperties")):
        reference = schema["properties"][key][inner]["$ref"]
        assert reference == f"#/$defs/{key}_Target"
        assert f"{key}_Target" in schema["$defs"]


async def test_valid_nested_value_reaches_typed_handler():
    result = json.loads(await EntityRegistry.execute_tool(
        "_schema_probe", json.dumps({"options": ["a", "b"], "target": {"name": "x", "count": 2}}),
    ))
    assert result["options"] == ["a", "b"]
    assert result["target"] == {"name": "x", "count": 2}


@pytest.mark.parametrize("changes,location", [
    ({"options": "a,b"}, "options"),
    ({"options": [1]}, "options[0]"),
    ({"target": {"name": "x", "count": 0}}, "target[count]"),
    ({"mode": "unknown"}, "mode"),
])
async def test_invalid_nested_value_has_actionable_error(changes, location):
    arguments = {"options": None, "target": {"name": "x", "count": 1}, **changes}
    result = json.loads(await EntityRegistry.execute_tool("_schema_probe", json.dumps(arguments)))
    assert result["cause"] == "param"
    assert location in result["error"]
    assert result["diagnostic"]["call_id"]


async def test_invalid_parameter_reports_json_type_without_its_value() -> None:
    for value, kind in (({}, "object"), (["private"], "array"), (None, "null")):
        args = {"target": {"name": "x", "count": 1}, "options": None, "mode": value}
        result = json.loads(await EntityRegistry.execute_tool("_schema_probe", json.dumps(args)))
        assert result["code"] == "TOOL_ARGUMENTS_INVALID"
        assert f"mode 收到 {kind}" in result["error"]
        assert "private" not in result["error"]


def test_ui_options_are_arrays():
    from entities.ui.tools import ui_ask

    options = next(param for param in extract_tool_params(ui_ask) if param.name == "options")
    assert options.type == "array"


async def test_json_collections_and_enums_are_converted_to_declared_python_types():
    async def batch(coordinates: tuple[int, int], flags: set[str], mode: Mode) -> str:
        assert isinstance(coordinates, tuple)
        assert isinstance(flags, set)
        assert mode is Mode.FAST
        return "ok"

    EntityRegistry.register_tool(name="_schema_probe", func=batch, params=extract_tool_params(batch))
    assert await EntityRegistry.execute_tool("_schema_probe", json.dumps({
        "coordinates": [1, 2], "flags": ["a", "a"], "mode": "fast",
    })) == "ok"


def test_different_module_cannot_replace_same_source_tool():
    def intruder() -> str:
        return "wrong"

    intruder.__module__ = "entities.another.tools"
    assert not EntityRegistry.register_tool(name="_schema_probe", func=intruder)
    assert EntityRegistry.get("_schema_probe").func is structured_probe
