"""为长会话构造模型请求中的工具目录，实际执行仍只认当轮装配结果。

模型看到：原有工具与固定入口，新增方法的参数签名紧随发现或激活回执。
Token：固定入口约百个 token，参数传法由入口声明，每批仅附短提示和新增签名。
缓存：增量签名不改变 tools 和前面的历史。固定入口跟随首个发现工具，原生扩展只需追加。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from agent.context.compressor import ContextCompressor
from agent.context.prompt_layers import DEFERRED_TOOL_MIN_HISTORY, is_prompt_cache_enabled
from agent.llm.config import API_TYPE_OPENAI
from agent.llm.protocol import ChatProtocol
from agent.llm.types import ToolCall
from core.config import get_config, get_config_bool
from core.entity import EntityRegistry
from core.log import log
from core.tool_arguments import parse_tool_arguments

if TYPE_CHECKING:
    from agent.mind.execution.state import ExecutionContext


_ENTRY = "call_loaded_tool"
_DISCOVERY = {"list_entity_methods", "activate_tool_group"}
_SCHEMA = {
    "type": "function",
    "function": {
        "name": _ENTRY,
        "description": "仅调用[动态方法]列出的方法，name 填完整方法名，arguments 填参数对象，无参填 {}。其余工具直接调用。",
        "strict": False,
        "parameters": {
            "type": "object",
            "properties": {"name": {"type": "string"}, "arguments": {"type": "object", "additionalProperties": True}},
            "required": ["name", "arguments"],
        },
    },
}


@dataclass(frozen=True, slots=True)
class _Batch:
    end: int
    anchor: dict | None
    signatures: dict[str, dict]
    message: dict
    tokens: int

    def attached(self, chain: list[dict]) -> bool:
        return not self.end or (self.end <= len(chain) and chain[self.end - 1] is self.anchor)


def _typed_parameter(param: object) -> bool:
    """保留标量、可选值及同构数组。对象、引用和未知参数形态仍走原生签名。"""
    if not isinstance(param, dict):
        return False
    if param.keys() & {"$ref", "allOf", "oneOf", "prefixItems", "properties"}:
        return False
    if "anyOf" in param:
        variants = param["anyOf"]
        return isinstance(variants, list) and bool(variants) and all(_typed_parameter(value) for value in variants)
    if param.get("type") == "array":
        return _typed_parameter(param.get("items", {}))
    return param.get("type") in ("string", "boolean", "integer", "number", "null")


def _signatures(catalog: dict[str, dict], extensions: frozenset[str]) -> dict[str, dict]:
    """同一分组若需保留原生工具，整组直调，避免拆分后仍要重算历史。"""
    result = {}
    direct_groups = set()
    groups = {}
    for name, tool in catalog.items():
        if name not in extensions:
            continue
        entity = EntityRegistry.get(name)
        if entity is None:
            continue
        groups[name] = entity.group
        fn = tool["function"]
        params = fn.get("parameters")
        if (tool.keys() == {"type", "function"} and tool["type"] == "function"
                and fn.keys() <= {"name", "parameters", "description"} and not fn.get("description")
                and isinstance(params, dict) and params.keys() <= {"type", "properties", "required"}
                and params.get("type") == "object"
                and isinstance(params.get("properties"), dict)
                and all(_typed_parameter(param) for param in params["properties"].values())):
            result[name] = params
        else:
            direct_groups.add(entity.group)
    return {name: params for name, params in result.items() if groups[name] not in direct_groups}


def _eligible(ctx: ExecutionContext) -> bool:
    from agent.mind.model_route import execution_client
    client = execution_client(ctx.mind.models)
    cfg = getattr(client, "config", None)
    if (getattr(cfg, "api_type", None) != API_TYPE_OPENAI or (ctx.options or {}).get("_model_id")
            or not ctx.current_scope or not is_prompt_cache_enabled()
            or not get_config_bool("tool_order_deterministic", True) or not get_config_bool("tool_order_frozen", True)):
        return False
    model = getattr(cfg, "model", "").casefold()
    if not model:
        return False
    names = str(get_config("tool_deferred_models", "") or "").casefold().split(",")
    allowed = {name.strip() for name in names}
    if model in allowed:
        return True
    protocol = getattr(client, "active_chat_protocol", None)
    return isinstance(protocol, ChatProtocol) and f"{protocol.value}:{model}" in allowed


class ToolView:
    """一次执行中的模型视图。签名仅在组装请求时插入，不写入会话历史或继承目录。"""

    def __init__(self) -> None:
        self.tools: list[dict] | None = None
        # 同一条回复的后续请求沿用已降级的工具目录，不影响并发会话或下一条回复。
        self.builtin_disabled: set[str] = set()
        self._batches: list[_Batch] = []
        self._deferred: set[str] = set()
        self._budget: int | None = None
        self._failed = False
        self._catalog: list[dict] | None = None
        self._blocked: frozenset[str] = frozenset()

    def prepare(self, ctx: ExecutionContext) -> None:
        """只移动精简、非严格的函数签名，始终保留真实工具定义、选择器与模式边界。"""
        if self._budget == 0:
            return
        if self._failed or not _eligible(ctx) or EntityRegistry.get(_ENTRY) is not None:
            self.tools = None
            self._batches.clear()
            return
        # 装配及媒体更新整体替换目录。工具链只追加时，重用本轮签名和预算核算。
        if (self.tools is not None and self._catalog is ctx.active_tools and self._blocked == ctx.blocked_tools
                and all(batch.attached(ctx.tool_chain) for batch in self._batches)):
            return
        catalog = {tool["function"]["name"]: tool for tool in ctx.active_tools}
        anchor = next((name for name in catalog if name in _DISCOVERY and name not in ctx.blocked_tools), None)
        if _ENTRY in catalog or anchor is None:
            self.tools = None
            self._batches.clear()
            return
        if self._budget is None:
            history = ContextCompressor.estimate_tokens(ctx.base_messages + ctx.tool_chain)
            self._budget = history // 4 if history >= DEFERRED_TOOL_MIN_HISTORY else 0
            if not self._budget:
                return

        self._catalog, self._blocked = ctx.active_tools, ctx.blocked_tools
        self._deferred.clear()
        extensions = ctx.mind.tool_assembly.extension_names(ctx.current_scope) - ctx.blocked_tools - _DISCOVERY
        if self.tools:
            # 父任务继承的原生方法也保持直调，即使本轮刚激活同组。
            extensions = extensions.difference(tool["function"]["name"] for tool in self.tools)
        signatures = _signatures(catalog, extensions)
        chain = ctx.tool_chain
        self._batches = [
            batch for batch in self._batches if batch.attached(chain)
            and all(signatures.get(name) == params for name, params in batch.signatures.items())
        ]
        for batch in self._batches:
            self._deferred.update(batch.signatures)
        added = {name: params for name, params in signatures.items() if name not in self._deferred}
        if added:
            message = {
                "role": "system", "_layer": "tool_chain", "_source": {"origin": "tool_signatures"},
                "content": "[动态方法] 仅用 call_loaded_tool 调用，每次一个方法。\n"
                           + json.dumps(added, ensure_ascii=False, separators=(",", ":")),
            }
            tokens = ContextCompressor.estimate_tokens([message])
            if tokens + sum(batch.tokens for batch in self._batches) <= self._budget:
                self._batches.append(_Batch(len(chain), chain[-1] if chain else None, added, message, tokens))
                self._deferred.update(added)
        # 发现工具是启用入口的必要条件，沿用其冻结位置，续接任务也能重建相同顺序。
        self.tools = []
        for name, tool in catalog.items():
            if name not in self._deferred:
                self.tools.append(tool)
            if name == anchor:
                self.tools.append(_SCHEMA)

    def render(self, chain: list[dict]) -> list[dict]:
        """沿用已有回执的插入位置。替换历史后将丢失锚点的签名放在新链尾部。"""
        if not self._batches:
            return chain
        result: list[dict] = []
        start = 0
        for batch in self._batches:
            end = max(start, batch.end) if batch.attached(chain) else len(chain)
            result.extend(chain[start:end])
            result.append(batch.message)
            start = end
        return result + chain[start:]

    def is_schema_error(self, error: Exception) -> bool:
        """仅识别端点明确拒绝本次入口定义，其他错误交给模型恢复链。"""
        if self.tools is None or self._failed or getattr(error, "status_code", None) not in (400, 422):
            return False
        message = str(error).casefold()
        return _ENTRY in message and ("schema" in message or "additionalproperties" in message)

    def fallback_on_schema_error(self, error: Exception) -> bool:
        """允许本次执行改用原生目录再请求一次。"""
        if not self.is_schema_error(error):
            return False
        self._failed = True
        log("端点拒绝动态方法入口，本次执行恢复原生工具签名", "WARNING", tag="思维")
        return True

    @staticmethod
    def for_inheritance(messages: list[dict]) -> list[dict]:
        """继承者会重新装配自己的目录，不能带入本轮专有的调用指引。"""
        return [m for m in messages if (m.get("_source") or {}).get("origin") != "tool_signatures"]

    def resolve(self, call: ToolCall) -> ToolCall:
        """保留供应商原始调用供回放，只把当前可见的有效封装还原为本地调用。"""
        if call.name != _ENTRY or self.tools is None:
            return call
        try:
            args = parse_tool_arguments(call.arguments)
            if (args.keys() == {"name", "arguments"}
                    and isinstance(args["name"], str) and args["name"] in self._deferred
                    and isinstance(args["arguments"], dict)):
                params = json.dumps(args["arguments"], ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                return replace(call, name=args["name"], arguments=params)
        except (ValueError, TypeError, RecursionError) as exc:
            log(f"动态方法参数解析失败: {type(exc).__name__}", "DEBUG", tag="思维")
        # 入口不在本地目录中，预检将拒绝本次调用，后续轮次恢复原生签名。
        self._failed = True
        return call
