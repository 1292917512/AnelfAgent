"""按协议投影可选的供应商内置工具。原始本地目录始终由调用方持有。

模型看到当前协议允许的内置声明和未被替代的本地函数。降级时恢复原目录。
Token 只随工具定义与实际请求变化，不注入额外提示。
缓存沿用调用方的工具顺序，仅在能力变化时切换工具前缀。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from agent.llm.protocol import BUILTIN_TOOL_TYPES, ChatProtocol, TransportMode, get_provider_capability
from agent.llm.providers.catalog import CATALOG

if TYPE_CHECKING:
    from agent.llm.config import LLMClientConfig


@dataclass(slots=True)
class BuiltinPlan:
    """只对真正下发的声明执行同名替换。工具参数不写回共享配置。"""

    declarations: list[dict[str, Any]] = field(default_factory=list)
    patch: dict[str, Any] = field(default_factory=dict)
    skipped: bool = False
    manual: bool = False

    @property
    def names(self) -> frozenset[str]:
        return frozenset(tool["type"] for tool in self.declarations)

    def merge(self, tools: list[dict], *, responses: bool) -> list[dict]:
        names = self.names
        if not names:
            return tools
        merged = []
        for tool in tools:
            function = tool.get("function")
            name = function.get("name") if isinstance(function, dict) else tool.get("name")
            if tool.get("type") not in ("function", "custom") or name not in names:
                merged.append(tool)
        if responses:
            merged.extend(self.declarations)
        return merged


def plan_tools(
    cfg: LLMClientConfig, protocol: ChatProtocol, choice: Any, *, disabled: bool = False,
    overrides: dict[str, Any] | None = None,
) -> BuiltinPlan:
    """先决定本次允许的工具，再做协议转换。强制本地调用和禁止调用均不启用可选能力。"""
    plan = BuiltinPlan()
    if not cfg.builtin_tools or disabled:
        return plan
    provider = CATALOG[cfg.api_type]
    account = provider.account
    forced = choice.get("type") if isinstance(choice, dict) else choice
    if forced not in (None, "auto") and (
        account or protocol != ChatProtocol.RESPONSES or forced not in BUILTIN_TOOL_TYPES
    ):
        return plan
    chat = {}
    if protocol == ChatProtocol.CHAT_COMPLETIONS:
        chat = {spec.name: spec for spec in provider.chat_tools(cfg.base_url)}
        supported = frozenset(chat) & BUILTIN_TOOL_TYPES
    elif account:
        supported = account.builtin_tools
    else:
        native = get_provider_capability(cfg.api_type).builtin_tools == TransportMode.NATIVE
        supported = BUILTIN_TOOL_TYPES if native else frozenset()

    explicit = dict(overrides or {})
    if isinstance(extra := explicit.pop("extra_body", None), dict):
        explicit.update(extra)
    explicit.update({**cfg.extra_params, **cfg.extra_body, **cfg.request_params})
    for declaration in cfg.normalized_builtin_tools():
        name = declaration["type"]
        if name not in supported:
            plan.skipped = True
            continue
        if spec := chat.get(name):
            if spec.flag in explicit:
                if not explicit[spec.flag]:
                    continue
                # 手工打开的能力不能靠移除自动声明来关闭。
                plan.manual = True
            plan.patch[spec.flag] = True
            if spec.options and isinstance(declaration.get(spec.options), dict):
                plan.patch[spec.options] = dict(declaration[spec.options])
        plan.declarations.append(declaration)
    return plan
