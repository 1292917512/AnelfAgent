"""ToolAssembly — 工具装配：召回、tag 激活、动态发现、schema 合并与门控。

模型可见：普通目录按常驻、频道、标签和动态发现装配，专用任务可只展示指定方法。
Token 影响：固定目录省去无关常驻签名，每个被省略的方法通常节约数十到数百 token。
缓存影响：固定目录按声明顺序独立复用，不改变普通会话的常驻前缀。
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Set
from copy import deepcopy
from typing import TYPE_CHECKING, Optional

from core.entity import EntityRegistry
from core.log import log
from core.tool_results import parse_tool_result_json

if TYPE_CHECKING:
    from agent.channel.manager import ChannelManager


def align_selected_tool_prefix(selected: list[dict], parent_order: tuple[str, ...]) -> list[dict]:
    """按父轮顺序排列本轮已选 schema；首个缺失项之后保留本轮原有优先级。"""
    from core.config import get_config_bool

    if not (get_config_bool("tool_order_deterministic", True) and get_config_bool("tool_order_frozen", True)):
        return selected
    remaining = {tool["function"]["name"]: tool for tool in selected}
    prefix = []
    for name in parent_order:
        tool = remaining.pop(name, None)
        if tool is None:
            break
        prefix.append(tool)
    return [*prefix, *remaining.values()]


async def inherit_tool_catalog(previous: list[dict], selected: list[dict], *, scope: str = "") -> list[dict]:
    """延续已见工具的顺序，刷新注册定义并追加新工具；失效工具立即移除。

    模型可见的目录在轮内保持稳定，降低前缀漂移；不改变执行权限或增加上下文消息。
    """
    names = list(dict.fromkeys(tool.get("function", {}).get("name", "") for tool in previous))
    current = await EntityRegistry.get_active_tool_schema_by_names(names, native=True)
    retained = {tool["function"]["name"] for tool in current}
    catalog = current + [tool for tool in selected if tool.get("function", {}).get("name") not in retained]
    from agent.mind.tool_activation import tool_activation
    return deepcopy([
        tool for tool in catalog
        if not ((entity := EntityRegistry.get(tool["function"]["name"]))
                and tool_activation.is_deactivated(entity.group, scope)
                and EntityRegistry.is_sleepable(entity))
    ])


class _ToolSelection:
    """按来源去重候选名，统一处理显式唤醒、沉睡与调用前置条件。"""

    def __init__(self) -> None:
        self.names: dict[str, None] = {}
        self.common: set[str] = set()
        self.scoped: set[str] = set()
        self.awake: set[str] = set()
        self.counts: dict[str, int] = {}

    def add(
        self, schemas: list[dict], source: str = "", *, scoped: bool = False, wake: bool = False,
    ) -> None:
        before = len(self.names)
        for schema in schemas:
            name = schema["function"]["name"]
            if wake:
                self.awake.add(name)
            if name not in self.names:
                self.names[name] = None
                if scoped:
                    self.scoped.add(name)
        if source and len(self.names) > before:
            self.counts[source] = len(self.names) - before

    def add_common(self) -> None:
        self.add(EntityRegistry.get_tool_schema_by_tags(["always"]), "always")
        self.common.update(self.names)

    async def active(self, scope: str) -> list[dict]:
        from agent.mind.tool_activation import tool_activation

        sleepable = EntityRegistry.get_sleepable_groups()
        names = []
        for name in self.names:
            entity = EntityRegistry.get(name) if sleepable or name in self.common else None
            if entity is not None and entity.check_fn is not None:
                self.common.discard(name)
            if entity is not None and entity.group in sleepable and EntityRegistry.is_sleepable(entity):
                if name not in self.awake and not tool_activation.is_active(entity.group, scope):
                    continue
                # 显式可沉睡的 always 工具仅在部分会话可用。
                self.common.discard(name)
                self.scoped.add(name)
            names.append(name)
        return await EntityRegistry.get_active_tool_schema_by_names(names, native=True)


class ToolAssembly:
    """工具召回、活跃目录装配与空闲清理。"""

    def __init__(self, channel_manager: Optional["ChannelManager"] = None) -> None:
        self._channel_manager = channel_manager
        # 工具召回：tool_name → 累计命中次数
        self._tool_recall: dict[str, int] = {}
        # 因标签匹配而激活的工具名（整个思维会话有效，会话结束后清理）
        self._tag_activated_tools: set[str] = set()
        # 通过 list_entity_methods 动态发现的工具名（整个思维会话有效，会话结束后清理）
        self._discovered_tools: set[str] = set()
        self._scope_discovered_tools: dict[str, set[str]] = {}
        self._scope_frozen_tool_names: dict[str, list[str]] = {}
        self._scope_extensions: dict[str, frozenset[str]] = {}
        self._scope_order: dict[str, None] = {}
        # 跨会话的变更计数供查询，轮内重建按 catalog_revision 判断。
        self._tools_version: int = 0
        # 无 scope 的调用独立保留顺序，只记名字，使用时重新检查可用性。
        self._frozen_tool_names: list[str] = []
        self._clear_pending = False

    @property
    def tools_version(self) -> int:
        """动态工具集版本号（tag 激活/动态发现变化时递增）。"""
        return self._tools_version

    @property
    def activation_version(self) -> int:
        """共享激活状态的变更计数，包括不影响工具目录的续期。"""
        from agent.mind.tool_activation import tool_activation
        return tool_activation.version

    def catalog_revision(self, scope: str) -> tuple[object, ...]:
        """本轮可见目录的变化源。插件热更新全局生效，发现与激活按会话隔离。"""
        from agent.mind.tool_activation import tool_activation

        return (
            EntityRegistry.catalog_cache_key(), tool_activation.catalog_state(scope),
            frozenset(self._tag_activated_tools), frozenset(self.get_discovered_tool_names(scope)),
        )

    def active_groups(self) -> dict[str, int]:
        """当前会话已激活分组的只读快照。"""
        from agent.mind.tool_activation import tool_activation
        return tool_activation.active_groups()

    @property
    def tool_recall_top_n(self) -> int:
        from agent.config import get_mind_config
        return get_mind_config().tool_recall_top_n

    # ==================================================================
    # tag 激活 / 媒体工具
    # ==================================================================

    def activate_by_tag(self, tag_query: str) -> None:
        """按 tag 查询 EntityRegistry，将匹配的工具加入激活集。"""
        matched = EntityRegistry.get_by_tag(tag_query)
        for entity in matched:
            if entity.enabled and entity.func is not None:
                if entity.name not in self._tag_activated_tools:
                    self._tag_activated_tools.add(entity.name)
                    self._tools_version += 1
                    log(f"标签激活工具: [{tag_query}] -> {entity.name}", "DEBUG", tag="PFC")

    def activate_media_tools(self, images: Collection[object], media_segments: list) -> None:
        """按消息实际携带的媒体激活对应媒体工具（recognize_image / voice_to_text 等）。

        图片/媒体段是结构化字段而非文本标签（[media_type:*] 标签在入库时才生成），
        文本标签扫描覆盖不到，需按媒体对象显式激活。
        """
        if images:
            self.activate_by_tag("media:image")
        for seg in media_segments or []:
            seg_type = getattr(seg, "type", None)
            type_name = seg_type.value if seg_type is not None and hasattr(seg_type, "value") else str(seg_type or "")
            if type_name:
                self.activate_by_tag(f"media:{type_name}")

    # ==================================================================
    # 召回：热工具 / 频道 / 标签 / 动态发现
    # ==================================================================

    def record_tool_use(self, tool_name: str) -> None:
        """记录工具使用，命中计数 +1。"""
        prev = self._tool_recall.get(tool_name, 0)
        self._tool_recall[tool_name] = prev + 1
        log(f"工具命中: {tool_name} ({prev} -> {prev + 1})", "DEBUG", tag="PFC")

    def get_hot_tool_names(self) -> list[str]:
        """返回 top-N 热工具名（按命中次数选取，按名称排序返回保证字节序稳定）。"""
        if not self._tool_recall:
            return []
        sorted_tools = sorted(self._tool_recall.items(), key=lambda x: x[1], reverse=True)
        hot = sorted(name for name, _ in sorted_tools[:self.tool_recall_top_n])
        if hot:
            recall_detail = ", ".join(f"{n}({self._tool_recall[n]})" for n in hot)
            log(f"热工具 top-{self.tool_recall_top_n}: [{recall_detail}]", "DEBUG", tag="PFC")
        return hot

    def get_hot_tool_schemas(self) -> list[dict]:
        """返回 top-N 热工具的 schema。"""
        names = self.get_hot_tool_names()
        if not names:
            return []
        return EntityRegistry.get_tool_schema_by_names(names)

    def get_channel_tool_schemas(self, adapter_key: str) -> list[dict]:
        """根据频道能力集，按 capability 值作为 tag 搜索全局工具。

        每个 ChannelCapability 的 value（如 "send_text"、"edit_message"）
        会作为 tag 在 EntityRegistry 中搜索，匹配到的工具全部加入。
        被该频道按频道禁用的公共能力工具在此过滤（专属工具由实体
        enabled 状态过滤）。
        """
        if not adapter_key or not self._channel_manager:
            return []
        channel = self._channel_manager.get(adapter_key)
        if not channel:
            return []
        from agent.channel.tool_bridge import is_channel_tool_enabled

        cap_tags = [c.value for c in channel.capabilities]
        schemas = [
            s for s in EntityRegistry.get_tool_schema_by_tags(cap_tags)
            if is_channel_tool_enabled(adapter_key, s.get("function", {}).get("name", ""))
        ]
        if schemas:
            names = [s.get("function", {}).get("name", "") for s in schemas]
            log(f"频道工具 [{adapter_key}] ({len(cap_tags)} 能力): {', '.join(names)}", "DEBUG", tag="PFC")
        return schemas

    def resolve_tag_tool_schemas(self) -> list[dict]:
        """返回当前因标签匹配而激活的工具 schema。"""
        if not self._tag_activated_tools:
            return []
        return EntityRegistry.get_tool_schema_by_names(sorted(self._tag_activated_tools))

    def get_discovered_tool_names(self, scope: str) -> Collection[str]:
        """读取指定会话发现的工具名。空 scope 使用无会话调用的记录。"""
        return self._scope_discovered_tools.get(scope, ()) if scope else self._discovered_tools

    def record_method_lookup(self, result: str, available_tool_names: Set[str], *, scope: str) -> None:
        """只登记最终回执中点名返回的有效方法，简表、缺失及省略列表不参与发现。"""
        receipt = parse_tool_result_json(result)
        if not isinstance(receipt, dict) or not isinstance(group := receipt.get("group"), str):
            return
        details = [receipt["method"]] if "method" in receipt else receipt.get("method_details")
        if not isinstance(details, list):
            return
        known = self.get_discovered_tool_names(scope)
        names = {
            name for item in details
            if isinstance(item, dict) and isinstance(name := item.get("name"), str)
            and name not in available_tool_names and name not in known
        }
        if not names:
            return
        schemas = EntityRegistry.get_tool_schema_by_names(sorted(names), group=group)
        if not schemas:
            return
        self._touch_scope(scope)
        discovered = self._scope_discovered_tools.setdefault(scope, set()) if scope else self._discovered_tools
        discovered.update(schema["function"]["name"] for schema in schemas)
        self._tools_version += 1

    def _touch_scope(self, scope: str) -> None:
        """保留最近 128 个会话的工具目录，限制跨回复缓存占用。"""
        from agent.llm.scope_usage import is_ephemeral_scope
        from core.conversation_scope import current_scope

        if not scope or (is_ephemeral_scope(scope) and current_scope() == scope):
            return
        self._scope_order.pop(scope, None)
        self._scope_order[scope] = None
        while len(self._scope_order) > 128:
            oldest = next(iter(self._scope_order))
            self._scope_order.pop(oldest)
            self._drop_scope_catalog(oldest)

    def _drop_scope_catalog(self, scope: str) -> None:
        self._scope_discovered_tools.pop(scope, None)
        self._scope_frozen_tool_names.pop(scope, None)
        self._scope_extensions.pop(scope, None)

    def clear_when_idle(self, active_scopes: Set[str], idle: asyncio.Event) -> None:
        """在所有回复退出后清理目录；共享活跃集合随会话更新，后台等待只登记一次。"""
        if not active_scopes:
            self.clear_dynamic_tools()
            return
        if self._clear_pending:
            return
        self._clear_pending = True
        log(f"延迟清理动态工具：仍有活跃会话 {sorted(active_scopes)}", "DEBUG", tag="思维")

        async def wait_and_clear() -> None:
            try:
                await idle.wait()
                if not active_scopes:
                    self.clear_dynamic_tools()
            finally:
                self._clear_pending = False

        asyncio.create_task(wait_and_clear(), name="agent.mind.clear_dynamic_tools")

    def clear_dynamic_tools(self, scope: str = "", *, force: bool = False) -> None:
        """清理动态目录；长期会话可保留前缀，一次性反思强制释放自身状态。"""
        from core.config import get_config_bool
        if not force and get_config_bool("tool_dynamic_sticky", True):
            return
        if scope:
            self._drop_scope_catalog(scope)
            self._scope_order.pop(scope, None)
            self._tools_version += 1
            return
        self._tag_activated_tools.clear()
        self._discovered_tools.clear()
        self._scope_discovered_tools.clear()
        self._scope_frozen_tool_names.clear()
        self._scope_extensions.clear()
        self._scope_order.clear()
        self._frozen_tool_names.clear()
        self._tools_version += 1

    # ==================================================================
    # 活跃工具集合并
    # ==================================================================

    async def get_active_tool_schemas(self, adapter_key: str = "", scope: str = "") -> list[dict]:
        """合并返回当前所有活跃工具 schema（always + 频道 + 标签 + 热召回 + 动态发现 + 已激活分组）。

        合并结果经两道门控过滤：
        1. 沉睡过滤：已激活分组和频道显式声明的分组直接可见，其余遵循沉睡状态
        2. check_fn 门控：前置条件不满足的工具被过滤（core.tool_gate）
        """
        from agent.channel.reply_policy import get_reply_policy
        from core.config import get_config_bool

        self._touch_scope(scope)
        policy = get_reply_policy(adapter_key, self._channel_manager)
        if policy.initial_tools is not None:
            return await self._get_scoped_tool_schemas(policy.initial_tools, policy.tool_groups, scope)

        selection = _ToolSelection()
        selection.add_common()
        for group in policy.tool_groups:
            selection.add(EntityRegistry.get_tool_schemas_by_group(group), f"channel_group:{group}", scoped=True, wake=True)
        if adapter_key:
            selection.add(self.get_channel_tool_schemas(adapter_key), f"channel:{adapter_key}", scoped=True)
            selection.add(EntityRegistry.get_tool_schema_by_tags([adapter_key]), f"channel_tag:{adapter_key}", scoped=True)
        selection.add(self.resolve_tag_tool_schemas(), "tag_match")
        frozen = self._scope_frozen_tool_names.setdefault(scope, []) if scope else self._frozen_tool_names
        deterministic = get_config_bool("tool_order_deterministic", True)
        freeze_order = deterministic and get_config_bool("tool_order_frozen", True)
        # 已冻结的会话沿用首轮热工具，其他会话的使用次数不追加新方法。
        if not (freeze_order and frozen):
            selection.add(self.get_hot_tool_schemas(), "hot_recall")

        self._add_dynamic(selection, scope)
        if frozen:
            carryover = [name for name in frozen if name not in selection.names]
            if carryover:
                selection.add(EntityRegistry.get_tool_schema_by_names(carryover), "frozen_carryover")

        all_schemas = await selection.active(scope)
        source_counts = selection.counts
        if len(all_schemas) != len(selection.names):
            source_counts["gated"] = len(all_schemas) - len(selection.names)
        if freeze_order:
            all_schemas = self._apply_append_only_freeze(
                all_schemas, selection.scoped, frozen_names=frozen, common=selection.common,
            )
        else:
            all_schemas.sort(key=lambda s: self._tool_sort_key(
                s, selection.scoped, deterministic=deterministic, common=selection.common,
            ))

        sources = ", ".join(f"{k}={v}" for k, v in source_counts.items())
        tool_names = [s.get("function", {}).get("name", "") for s in all_schemas]
        log(f"活跃工具集: {len(all_schemas)} 个 ({sources}) [{', '.join(tool_names)}]", "DEBUG", tag="PFC")

        return all_schemas

    def extension_names(self, scope: str) -> frozenset[str]:
        """仅由点名查询或分组激活追加的候选名，实际可用性仍以请求当轮的目录为准。"""
        return self._scope_extensions.get(scope, frozenset())

    def _add_dynamic(self, selection: _ToolSelection, scope: str, *, restricted: bool = False) -> None:
        from agent.mind.tool_activation import tool_activation

        discovered = () if restricted and not scope else self.get_discovered_tool_names(scope)
        groups = tool_activation.active_groups(scope)
        previous = self.extension_names(scope)
        if not (discovered or groups or previous):
            return
        existing = set(selection.names)
        if discovered:
            selection.add(EntityRegistry.get_tool_schema_by_names(sorted(discovered)), "discovered", scoped=True)
        for group in groups:
            selection.add(EntityRegistry.get_tool_schemas_by_group(group), f"activated:{group}", scoped=True)
        if scope:
            # 冻结结转中已有的常规工具不能因为后来激活同组而降级。
            frozen = set(self._scope_frozen_tool_names.get(scope, ()))
            retained = (previous & frozen) - existing
            added = selection.names.keys() - existing - frozen
            self._scope_extensions[scope] = retained.union(added)

    async def _get_scoped_tool_schemas(
        self, initial_tools: tuple[str, ...], tool_groups: tuple[str, ...], scope: str,
    ) -> list[dict]:
        """频道声明的精简目录，仅由同 scope 显式发现/激活扩展，门控仍然生效。"""
        from core.config import get_config_bool

        selection = _ToolSelection()
        selection.add(EntityRegistry.get_tool_schema_by_names(list(initial_tools)))
        selection.common.update(selection.names)
        self._add_dynamic(selection, scope, restricted=True)
        for group in tool_groups:
            selection.awake.update(s["function"]["name"] for s in EntityRegistry.get_tool_schemas_by_group(group))
        schemas = await selection.active(scope)
        deterministic = get_config_bool("tool_order_deterministic", True)
        if deterministic and get_config_bool("tool_order_frozen", True):
            schemas = self._apply_append_only_freeze(
                schemas, selection.scoped, frozen_names=self._scope_frozen_tool_names.setdefault(scope, []),
                common=selection.common,
            )
        else:
            schemas.sort(key=lambda s: self._tool_sort_key(
                s, selection.scoped, deterministic=deterministic, common=selection.common,
            ))
        log(f"会话工具集: {len(schemas)} 个 (scope={scope})", "DEBUG", tag="PFC")
        return schemas

    @staticmethod
    async def get_fixed_tool_schemas(names: tuple[str, ...], *, scope: str) -> list[dict]:
        """专用任务只选已声明的方法，保留沉睡和可用性检查，不继承发现结果。"""
        selection = _ToolSelection()
        selection.add(EntityRegistry.get_tool_schema_by_names(list(names)), scoped=True)
        return await selection.active(scope)

    # 反思/任务循环未指定 tool_tags 时的默认选择器（心跳任务常态工具面）
    REFLECT_DEFAULT_SELECTORS: tuple[str, ...] = ("heartbeat",)

    async def get_reflect_tool_schemas(
        self,
        adapter_key: str = "",
        scope: str = "",
        selectors: Optional[list[str]] = None,
    ) -> list[dict]:
        """反思循环（心跳任务/子代理/元决策）的精简工具目录。

        构成 = always 常态工具 + 频道工具（有 adapter 时）+ 选择器匹配
        （默认 heartbeat 标签；兼容 group 名与 mcp: 简写）+ 动态发现与已
        激活分组（自服务扩展）。刻意不含回复级的热召回与冻结结转——那是
        跨回复前缀缓存状态，反思 scope 一次性、无结转价值；精简目录显著
        降低高频内部调用的 schema 开销。显式 selectors 匹配的工具在本 scope
        直接唤醒，默认 heartbeat 不改变沉睡状态；更多分组由模型经
        list_entity_methods / activate_tool_group（均为 always 工具）按需
        唤醒，工具分组目录在 stable 提示中常驻可见。
        """
        from core.config import get_config_bool

        selection = _ToolSelection()
        selection.add_common()
        if adapter_key:
            selection.add(self.get_channel_tool_schemas(adapter_key), scoped=True)
            selection.add(EntityRegistry.get_tool_schema_by_tags([adapter_key]), scoped=True)

        effective = selectors if selectors else list(self.REFLECT_DEFAULT_SELECTORS)
        for selector in effective:
            sel = (selector or "").strip()
            if not sel:
                continue
            if sel.startswith("tool:"):
                selection.add(EntityRegistry.get_tool_schema_by_names([sel.removeprefix("tool:")]), scoped=True)
                continue
            # 标签和分组（含 mcp: 简写）沿用显式选择器的整组唤醒语义。
            selected = EntityRegistry.get_tool_schema_by_tags([sel])
            groups = [sel] if ":" in sel else [sel, f"mcp:{sel}"]
            for group in groups:
                selected.extend(EntityRegistry.get_tool_schemas_by_group(group))
            selection.add(selected, wake=bool(selectors))

        self._touch_scope(scope)
        self._add_dynamic(selection, scope)
        all_schemas = await selection.active(scope)
        deterministic = get_config_bool("tool_order_deterministic", True)
        all_schemas.sort(key=lambda s: self._tool_sort_key(
            s, selection.scoped, deterministic=deterministic, common=selection.common,
        ))

        tool_names = [s.get("function", {}).get("name", "") for s in all_schemas]
        log(f"反思工具集: {len(all_schemas)} 个 (selectors={effective}) [{', '.join(tool_names)}]", "DEBUG", tag="PFC")
        return all_schemas

    # 核心流程工具固定优先级（同桶内排序最前）
    _CORE_TOOL_PRIORITY: dict[str, int] = {
        "end_reply": 0, "send_message": 1,
    }

    def _tool_sort_key(
        self,
        schema: dict,
        scoped_names: Set[str] = frozenset(),
        *,
        deterministic: bool = True,
        common: Set[str] = frozenset(),
    ) -> tuple[int, int, str]:
        """确定性排序优先共享常驻工具，其次是选择器和召回，最后是作用域扩展。"""
        name = schema["function"]["name"]
        if not deterministic:
            if name in self._CORE_TOOL_PRIORITY:
                return (0, self._CORE_TOOL_PRIORITY[name], name)
            return (1 if self._tool_recall.get(name, 0) else 2, 0, name)
        rank = 0 if name in common else 2 if name in scoped_names else 1
        return (rank, self._CORE_TOOL_PRIORITY.get(name, 1), name)

    def _apply_append_only_freeze(
        self, schemas: list[dict], scoped_names: Set[str], *, frozen_names: list[str] | None = None,
        common: Set[str] = frozenset(),
    ) -> list[dict]:
        """保留仍可用的顺序。暂时缺席的名称移到末尾，恢复时不插入已见前缀。"""
        frozen = self._frozen_tool_names if frozen_names is None else frozen_names
        remaining = {s["function"]["name"]: s for s in schemas}
        ordered: list[dict] = []
        missing: list[str] = []
        for name in frozen:
            if (schema := remaining.pop(name, None)) is not None:
                ordered.append(schema)
            else:
                missing.append(name)
        if remaining or missing:
            ordered.extend(sorted(remaining.values(), key=lambda s: self._tool_sort_key(s, scoped_names, common=common)))
            frozen[:] = [s["function"]["name"] for s in ordered] + missing
        return ordered

    # ==================================================================
    # 监控
    # ==================================================================

    def get_tool_recall_sorted(self) -> list[tuple[str, int]]:
        """工具命中计数降序列表（状态快照用）。"""
        return sorted(self._tool_recall.items(), key=lambda x: x[1], reverse=True)

    @property
    def tag_activated_tools(self) -> set[str]:
        return self._tag_activated_tools

    @property
    def discovered_tools(self) -> set[str]:
        """供管理端汇总各会话及无会话调用发现的工具。"""
        return self._discovered_tools.union(*self._scope_discovered_tools.values())
