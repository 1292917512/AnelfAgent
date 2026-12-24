"""工具沉睡/激活状态机。

声明 ``allow_sleep=True`` + ``sleep_brief`` 的工具默认处于沉睡状态：
不出现在 LLM 的完整 schema 中，仅在工具目录里展示简短描述（低 token）。
AI 需要时调用 ``activate_tool_group`` 唤醒整个分组。粘性模式下保持激活，
非粘性模式按对话轮数到期；执行上下文退出时统一清理其 scope 状态。

激活状态按对话 scope 隔离（不同用户/群聊互不影响），
当前 scope 通过 contextvars 绑定，异步任务间互不串扰。

模型看到：激活仅适用于目录标记[可沉睡]的分组；回执按实际模式说明常驻或到期。
Token 影响：工具摘要使用紧凑 JSON，临时会话无需专门调用关闭工具。
缓存影响：模式与轮数仅进工具结果，不注入稳定前缀；工具装配与顺序沿用原机制。
"""
from __future__ import annotations

import json
from typing import Dict, List, Optional

from core.config import get_config_int
from core.conversation_scope import current_scope
from core.entity import EntityRegistry, EntityType
from core.log import log
from core.tool_errors import ErrorCause, tool_error
from core.tool_registry import deferred_tool

_DEFAULT_ACTIVE_ROUNDS = 3
_MAX_ACTIVE_ROUNDS = 20

def current_owner_scope() -> str:
    """解析后台任务的归属会话 scope（完成通知的路由目标）。

    委托链经 usage_scope 绑定的父会话 scope 优先——子代理（reflect 一次性
    scope）内启动的后台任务必须归属发起会话，完成通知才能路由回对话；
    未绑定或绑定值非会话 scope（user_/group_）时回退当前激活 scope。
    与 llm_invoker 的 scope 解析链同构（entity_scope > usage_scope > 激活上下文）。
    """
    from agent.mind.scope_usage import current_usage_scope
    bound = current_usage_scope()
    if bound.startswith(("user_", "group_")):
        return bound
    return ToolActivationManager.current_scope()


class ToolActivationManager:
    """工具分组激活状态管理：scope -> group -> 剩余轮数。"""

    def __init__(self) -> None:
        self._scope_rounds: Dict[str, Dict[str, int]] = {}
        # 状态计数包含续期。目录只响应当前会话开关及全局成员变更。
        self._version: int = 0
        self._membership_version = 0

    @property
    def version(self) -> int:
        """当前工具集版本号（激活/续期/消耗/清除时递增）。"""
        return self._version

    def catalog_state(self, scope: str) -> tuple[int, tuple[tuple[str, bool], ...]]:
        """只比较当前会话的开关和全局装卸，不随续期和其他会话刷新。"""
        groups = self._scope_rounds.get(scope or self.current_scope(), {})
        return self._membership_version, tuple((name, rounds > 0) for name, rounds in groups.items())

    @staticmethod
    def current_scope() -> str:
        """解析当前对话 scope（未绑定时使用全局作用域）。"""
        return current_scope()

    @staticmethod
    def _clamp_rounds(rounds: Optional[int]) -> int:
        default = get_config_int("tool_gate_default_active_rounds", _DEFAULT_ACTIVE_ROUNDS)
        maximum = get_config_int("tool_gate_max_active_rounds", _MAX_ACTIVE_ROUNDS)
        value = rounds if rounds and rounds > 0 else default
        return max(1, min(value, maximum))

    def activate(self, group: str, rounds: Optional[int] = None, scope: str = "") -> int:
        """激活分组，返回实际生效轮数。"""
        scope = scope or self.current_scope()
        final_rounds = self._clamp_rounds(rounds)
        self._scope_rounds.setdefault(scope, {})[group] = final_rounds
        self._version += 1
        log(f"工具分组已激活: [{group}] scope={scope} 持续 {final_rounds} 轮", tag="门控")
        return final_rounds

    def extend(self, group: str, rounds: Optional[int] = None, scope: str = "") -> int:
        """续期已激活的分组，返回新的剩余轮数。"""
        scope = scope or self.current_scope()
        current = self._scope_rounds.get(scope, {}).get(group, 0)
        added = self._clamp_rounds(rounds)
        maximum = get_config_int("tool_gate_max_active_rounds", _MAX_ACTIVE_ROUNDS)
        final_rounds = min(current + added, maximum)
        self._scope_rounds.setdefault(scope, {})[group] = final_rounds
        self._version += 1
        log(f"工具分组已续期: [{group}] scope={scope} 剩余 {final_rounds} 轮", "DEBUG", tag="门控")
        return final_rounds

    def is_active(self, group: str, scope: str = "") -> bool:
        """分组在当前 scope 下是否处于激活状态。"""
        scope = scope or self.current_scope()
        return self._scope_rounds.get(scope, {}).get(group, 0) > 0

    def deactivate(self, group: str, scope: str = "") -> bool:
        """关闭激活分组（双向阀），返回是否确实处于激活。

        关闭会重构 tools 数组（位于请求最前），其后全部缓存前缀重写一次——
        仅当确认本阶段不再使用该分组时关闭；频繁开关比常驻更伤缓存。
        """
        scope = scope or self.current_scope()
        groups = self._scope_rounds.setdefault(scope, {})
        if groups.get(group) == 0:
            return False
        was_active = groups.get(group, 0) > 0
        groups[group] = 0
        self._version += 1
        log(f"工具分组已关闭: [{group}] scope={scope}", tag="门控")
        return was_active

    def is_deactivated(self, group: str, scope: str = "") -> bool:
        """当前会话是否明确关闭该分组，防止继承目录重新带回工具。"""
        return self._scope_rounds.get(scope or self.current_scope(), {}).get(group) == 0

    def rounds_left(self, group: str, scope: str = "") -> int:
        """分组在当前 scope 下的剩余激活轮数（0 = 沉睡）。"""
        scope = scope or self.current_scope()
        return self._scope_rounds.get(scope, {}).get(group, 0)

    def active_groups(self, scope: str = "") -> Dict[str, int]:
        """返回当前 scope 下所有激活分组及其剩余轮数。"""
        scope = scope or self.current_scope()
        return {group: rounds for group, rounds in self._scope_rounds.get(scope, {}).items() if rounds > 0}

    def consume_round(self, scope: str = "") -> List[str]:
        """对话会话结束时消耗一轮激活周期，返回本轮到期沉睡的分组列表。

        粘性模式（tool_activation_sticky，默认开）：激活的分组不再过期——
        激活/过期会改变 tools 数组（位于请求最前），每次变化重写其后全部
        缓存前缀；粘性行为让工具集只增不减，跨会话字节稳定。
        """
        from core.config import get_config_bool
        if get_config_bool("tool_activation_sticky", True):
            return []
        scope = scope or self.current_scope()
        groups = self._scope_rounds.get(scope)
        if not groups:
            return []
        expired: List[str] = []
        for group in list(groups.keys()):
            if groups[group] == 0:
                continue
            groups[group] -= 1
            if groups[group] <= 0:
                del groups[group]
                expired.append(group)
        if not groups:
            self._scope_rounds.pop(scope, None)
        if expired:
            self._version += 1
            log(f"工具分组回到沉睡: {', '.join(expired)} (scope={scope})", "DEBUG", tag="门控")
        return expired

    def clear_scope(self, scope: str) -> None:
        """清空指定 scope 的全部激活状态。"""
        if scope in self._scope_rounds:
            self._scope_rounds.pop(scope, None)
            self._version += 1

    def notify_tools_changed(self) -> None:
        """插件装卸等全局成员变更后，通知各执行会话在下一轮重新装配。"""
        self._version += 1
        self._membership_version += 1


# 全局单例
tool_activation = ToolActivationManager()


# ------------------------------------------------------------------
# AI 可调用工具：激活工具分组
# ------------------------------------------------------------------

@deferred_tool(
    name="activate_tool_group",
    group="thinking", tags=["always"], source="mind.core",
    description="激活一个沉睡的工具分组，唤醒后该分组的完整工具将在后续轮次可用。"
    "仅用于目录标记[可沉睡]的分组；其他分组用 list_entity_methods 发现。",
)
def _activate_tool_group_tool(group: str, rounds: int = 0) -> str:
    """激活沉睡的工具分组。

    Args:
        group: 要激活的工具分组名（工具目录中标记[可沉睡]的分组）
        rounds: 非粘性模式下持续的对话轮数，不传使用默认值；粘性模式不会按轮数过期。
    """
    sleepable = EntityRegistry.get_sleepable_groups()
    if group not in sleepable:
        # 分组存在但非沉睡管理：引导改用动态发现，避免 AI 反复重试激活
        has_tools = any(
            e.entity_type == EntityType.TOOL and e.enabled
            for e in EntityRegistry.get_by_group(group)
        )
        if has_tools:
            return tool_error(
                f"分组 '{group}' 的工具不受沉睡管理，无法通过 activate_tool_group 唤醒。",
                cause=ErrorCause.PARAM, retryable=False,
                hint=f"用 list_entity_methods(group=\"{group}\") 浏览方法名，传 method 查单项或 methods 查多项。",
            )
        available = ", ".join(sorted(sleepable.keys())) or "（无）"
        return tool_error(
            f"分组 '{group}' 不是可沉睡分组或不存在。",
            cause=ErrorCause.NOT_FOUND, retryable=False, available_sleeping_groups=available,
        )

    from core.config import get_config_bool

    final_rounds = tool_activation.activate(group, rounds or None)
    sticky = get_config_bool("tool_activation_sticky", True)
    from agent.mind.scope_usage import is_ephemeral_scope

    duration = "当前会话内保持激活，不按轮数过期" if sticky else f"持续 {final_rounds} 轮对话"
    if is_ephemeral_scope(current_scope()):
        duration = "本次任务退出时自动回收，无需专门关闭"

    # 返回该分组的工具摘要，让 AI 立即了解可用方法（无需再查 list_entity_methods）
    tools_summary = []
    for e in EntityRegistry.get_by_group(group):
        if e.entity_type.value != "tool" or not e.enabled:
            continue
        params = [p.name for p in e.meta.get("params", []) if p.required]
        tools_summary.append({
            "name": e.name,
            "description": e.brief_description,
            "required_params": params,
        })

    return json.dumps({
        "ok": True,
        "group": group,
        "sticky": sticky,
        **({} if sticky else {"active_rounds": final_rounds}),
        "hint": f"分组已激活，{duration}。以下是该分组的工具摘要，"
                "后续轮次可按权限原生调用，完整说明可用 list_entity_methods 传 method 或 methods 查询。",
        "tools": tools_summary,
    }, ensure_ascii=False, separators=(",", ":"))


@deferred_tool(
    name="deactivate_tool_group",
    group="thinking", tags=["always"], source="mind.core",
    description="关闭一个已激活的工具分组，其工具将从后续轮次的工具列表移除。"
    "当某个已激活分组本阶段不再使用时调用（双向切换）；"
    "不确定还会不会用就保持激活，频繁开关比重构一次工具列表更伤缓存。",
)
def _deactivate_tool_group_tool(group: str) -> str:
    """关闭已激活的工具分组。

    Args:
        group: 要关闭的工具分组名（[已激活工具分组] 中列出的分组）
    """
    if not tool_activation.is_active(group):
        active = ", ".join(sorted(tool_activation.active_groups().keys())) or "（无）"
        return json.dumps({
            "error": f"分组 '{group}' 当前未激活。",
            "active_groups": active,
            "hint": "只有 [已激活工具分组] 中列出的分组可以关闭。",
        }, ensure_ascii=False)
    tool_activation.deactivate(group)
    return json.dumps({
        "ok": True,
        "group": group,
        "hint": "分组已回到沉睡，相关工具将从下一轮的工具列表移除；"
                "需要时可用 activate_tool_group 重新激活。",
    }, ensure_ascii=False)
