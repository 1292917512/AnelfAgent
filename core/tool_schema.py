"""
工具参数 Schema 提取（签名 → ToolParam 列表）。

模型可见：常驻工具展示完整定义，其他已装配方法提供类型和约束，详细说明可按名查询。
Token 影响：低频方法省去说明、示例与标题，保留原生参数校验信息。
缓存影响：同一注册定义生成固定签名，查看详情不会改写签名。

从函数/绑定方法签名与 docstring 自动推导 LLM 工具参数：
- 跳过 self/cls 与 *args/**kwargs
- 支持 `from __future__ import annotations` 产生的字符串注解
- 支持 ``__signature__`` 声明的动态参数类型，缺少注解时才默认字符串
- 参数描述取自 Google style（Args:）或 Sphinx style（:param x:）docstring
- 支持 ``func._schema_extra`` 注入额外 JSON Schema 字段（如 items/minItems）
"""

from __future__ import annotations

import inspect
from typing import Any, Callable, Dict, List, get_type_hints

from pydantic import TypeAdapter

from core.entity import ToolParam


def native_tool_signature(tool: dict[str, Any]) -> dict[str, Any]:
    """从注册定义投影原生签名，仅在 JSON Schema 节点移除文档注解。"""
    function = tool["function"]
    return {**tool, "function": {
        **function, "description": "", "parameters": _signature_schema(function["parameters"]),
    }}


def _signature_schema(schema: Any) -> Any:
    if not isinstance(schema, dict):
        return schema
    result = {}
    for key, value in schema.items():
        if key in {"description", "title", "examples", "$comment"}:
            continue
        if isinstance(value, dict) and key in {
            "properties", "patternProperties", "$defs", "definitions", "dependentSchemas", "dependencies",
        }:
            value = {name: _signature_schema(child) for name, child in value.items()}
        elif key in {"allOf", "anyOf", "oneOf", "prefixItems", "items", "contains", "additionalItems",
                     "unevaluatedItems", "propertyNames", "additionalProperties", "unevaluatedProperties",
                     "if", "then", "else", "not", "contentSchema"}:
            value = [_signature_schema(child) for child in value] if isinstance(value, list) else _signature_schema(value)
        result[key] = value
    return result


def get_first_line(docstring: str | None) -> str:
    """提取 docstring 首行作为工具描述。"""
    if not docstring:
        return ""
    for line in docstring.strip().split("\n"):
        line = line.strip()
        if line:
            return line
    return ""


def extract_tool_params(func: Callable) -> List[ToolParam]:
    """从函数签名和 docstring 提取参数列表（含描述）。

    若函数设置了 ``_schema_extra`` 属性（dict[param_name, dict]），
    对应参数的额外 JSON Schema 字段（如 items / minItems）会合并到 ToolParam。
    """
    sig = inspect.signature(func)
    annotations = get_type_hints(func, include_extras=True)
    doc_params = parse_docstring_args(func.__doc__ or "")
    extras: Dict[str, dict] = getattr(func, "_schema_extra", {})
    params: List[ToolParam] = []
    for p_name, p in sig.parameters.items():
        if p_name in ("self", "cls"):
            continue
        # *args / **kwargs 是容错性捕获参数，不应出现在 LLM schema 中
        if p.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            continue
        annotation = annotations.get(p_name, p.annotation)
        if annotation is inspect.Parameter.empty:
            annotation = str
        adapter: TypeAdapter[Any] = TypeAdapter(annotation)
        schema = adapter.json_schema(ref_template=f"#/$defs/{p_name}_{{model}}")
        definitions = schema.get("$defs", {})
        if definitions:
            schema["$defs"] = {f"{p_name}_{key}": value for key, value in definitions.items()}
        schema.pop("title", None)
        schema.update(extras.get(p_name, {}))
        branches = [branch for branch in schema.get("anyOf", []) if branch.get("type") != "null"]
        json_type = schema.get("type", branches[0].get("type", "") if len(branches) == 1 else "")
        required = p.default is inspect.Parameter.empty
        params.append(
            ToolParam(
                name=p_name,
                description=doc_params.get(p_name, ""),
                type=json_type,
                required=required,
                default=p.default,
                schema_extra=schema,
                adapter=adapter,
            )
        )
    return params


def parse_docstring_args(docstring: str) -> Dict[str, str]:
    """从 docstring 提取参数描述（支持 Google style / Sphinx style）。"""
    result: Dict[str, str] = {}
    if not docstring:
        return result

    lines = docstring.split("\n")
    in_args = False

    for line in lines:
        stripped = line.strip()

        if stripped.lower() in ("args:", "arguments:", "parameters:"):
            in_args = True
            continue

        if in_args and stripped and not stripped.startswith("-") and ":" not in stripped:
            if not line.startswith((" ", "\t")):
                in_args = False
                continue

        if in_args and ":" in stripped:
            key, _, desc = stripped.partition(":")
            key = key.strip().lstrip("-").strip()
            if key and not key.startswith("*"):
                result[key] = desc.strip()

        if stripped.startswith(":param "):
            rest = stripped[7:]
            key, _, desc = rest.partition(":")
            key = key.strip()
            if key:
                result[key] = desc.strip()

    return result


def coerce_bool_arg(value: Any, default: bool) -> bool:
    """将工具参数稳健转为 bool（兼容 LLM 误传字符串）。

    无法识别的字符串返回调用方提供的默认值。
    """
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"1", "true", "yes", "on"}:
            return True
        if text in {"0", "false", "no", "off"}:
            return False
        return default
    return bool(value)
