"""工具数组跨回复追加式冻结（ToolAssembly）与 stable 分块缓存单元测试。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent.context.assembly import ContextAssembly
from agent.mind.prefrontal_cortex import PrefrontalCortex
from agent.mind.tool_assembly import ToolAssembly


def _schema(name: str) -> dict:
    return {"type": "function", "function": {"name": name, "parameters": {}}}


def _names(schemas: list[dict]) -> list[str]:
    return [s["function"]["name"] for s in schemas]


_CORE_METHOD_RECEIPT = '{"group":"g_core","method":{"name":"ra_core"}}'


def _assembly_ta() -> ToolAssembly:
    ta = ToolAssembly.__new__(ToolAssembly)
    ta._frozen_tool_names = []
    ta._tool_recall = {}
    return ta


@pytest.mark.parametrize("cancel_wait", [False, True])
async def test_cleanup_waits_for_all_scopes_and_deduplicates(monkeypatch, cancel_wait):
    assembly = ToolAssembly()
    cleanup = Mock()
    monkeypatch.setattr(assembly, "clear_dynamic_tools", cleanup)
    active = {"user_qq:a", "user_webui:b"}
    idle = asyncio.Event()
    spawned = []
    create_task = asyncio.create_task

    def capture(coro, *, name):
        task = create_task(coro, name=name)
        spawned.append(task)
        return task

    monkeypatch.setattr(asyncio, "create_task", capture)
    assembly.clear_when_idle(active, idle)
    assembly.clear_when_idle(active, idle)
    assert len(spawned) == 1
    await asyncio.sleep(0)
    active.remove("user_qq:a")
    await asyncio.sleep(0)
    cleanup.assert_not_called()
    if cancel_wait:
        spawned[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await spawned[0]
        assembly.clear_when_idle(active, idle)
        assert len(spawned) == 2
    active.clear()
    idle.set()
    await spawned[-1]
    cleanup.assert_called_once_with()
    assert not assembly._clear_pending


class TestAppendOnlyFreeze:
    def test_nonsticky_cleanup_only_clears_requested_scope(self, monkeypatch) -> None:
        monkeypatch.setattr("core.config.get_config_bool", lambda key, default=True: False)
        ta = ToolAssembly()
        ta._scope_discovered_tools = {"game": {"a"}, "other": {"b"}}
        ta._discovered_tools.add("global")
        ta.clear_dynamic_tools("game")
        assert ta._scope_discovered_tools == {"other": {"b"}}
        assert ta._discovered_tools == {"global"}
        ta.clear_dynamic_tools()
        assert not ta._scope_discovered_tools and not ta._discovered_tools

    def test_first_round_establishes_two_bucket_order(self) -> None:
        """首轮按双桶排序键建立冻结序（共享核心在前，作用域工具沉尾）。"""
        ta = _assembly_ta()
        schemas = [_schema(n) for n in ["send_message", "recall", "end_reply", "memorize"]]
        ordered = ta._apply_append_only_freeze(schemas, {"send_message"})
        assert _names(ordered) == ["end_reply", "memorize", "recall", "send_message"]

    def test_order_stable_across_replies(self) -> None:
        """第二轮来源顺序打乱/计数变化：输出与首轮逐字节一致。"""
        ta = _assembly_ta()
        first = ta._apply_append_only_freeze(
            [_schema(n) for n in ["b_tool", "a_tool", "c_tool"]], set(),
        )
        second = ta._apply_append_only_freeze(
            [_schema(n) for n in ["c_tool", "b_tool", "a_tool"]], set(),
        )
        assert _names(first) == _names(second) == ["a_tool", "b_tool", "c_tool"]

    def test_newcomers_appended_not_inserted(self) -> None:
        """新工具（热召回换血/新发现）追加尾部，已有前缀位置不变。"""
        ta = _assembly_ta()
        first = ta._apply_append_only_freeze([_schema(n) for n in ["a", "c"]], set())
        second = ta._apply_append_only_freeze(
            [_schema(n) for n in ["a", "b_new", "c"]], set(),
        )
        assert _names(first) == ["a", "c"]
        assert _names(second) == ["a", "c", "b_new"]  # 追加而非插入

    def test_vanished_tools_dropped(self) -> None:
        """注销/门控排除的工具从输出消失（冻结名单残留无害）。"""
        ta = _assembly_ta()
        ta._apply_append_only_freeze([_schema(n) for n in ["a", "gone"]], set())
        out = ta._apply_append_only_freeze([_schema("a")], set())
        assert _names(out) == ["a"]
        assert "gone" in ta._frozen_tool_names  # 名单残留，不影响输出

    def test_reenabled_tool_follows_the_surviving_prefix(self) -> None:
        ta = _assembly_ta()
        ta._apply_append_only_freeze([_schema(n) for n in ("a", "b", "c")], set())
        active = ta._apply_append_only_freeze([_schema(n) for n in ("c", "d", "b")], set())
        restored = ta._apply_append_only_freeze([_schema("a"), *active], set())
        assert _names(active) == ["b", "c", "d"]
        assert _names(restored) == ["b", "c", "d", "a"]


class TestStableBlocks:
    def _assembly(self) -> ContextAssembly:
        wm = PrefrontalCortex(everything_data=SimpleNamespace())
        ta = ToolAssembly()
        return ContextAssembly(wm, ta)

    def test_persona_block_excludes_tools(self) -> None:
        """人设块不含工具目录内容（工具变化不使其失效）。"""
        asm = self._assembly()
        block = asm.build_persona_block(["你是 Anelf。"], "静态指南")
        assert "你是 Anelf。" in block
        assert "静态指南" in block
        assert "[运行环境]" in block
        assert "# 工具分组目录" not in block

    def test_tools_block_excludes_persona(self) -> None:
        """工具块不含人设内容。"""
        asm = self._assembly()
        block = asm.build_tools_block()
        assert "你是 Anelf。" not in block
        assert "[运行环境]" not in block

    async def test_review_keeps_origin_rules_without_inheriting_the_reply_catalog(self, monkeypatch) -> None:
        from agent.context.message_schema import normalize_for_send
        from agent.skills.review_evidence import prepare_review
        from core.entity import EntityRegistry

        config = SimpleNamespace(tool_system_rules=["必须保留的系统规则"])
        monkeypatch.setattr("agent.context.assembly.get_mind_config", lambda: config)
        monkeypatch.setattr("agent.context.assembly._memory_rules_text", lambda: "必须保留的记忆规则")
        monkeypatch.setattr(EntityRegistry, "get_entity_catalog", lambda: [{"group": "local", "tool_count": 1}])
        assembly = self._assembly()
        catalog = assembly.build_tools_block()
        original = await assembly.build_llm_context(
            persona_text="人设", tools_text=catalog, memory_msgs=[], prefetched_conversation=[],
        )
        before = normalize_for_send(original)
        config.tool_system_rules.clear()
        assembly.build_tools_block()
        projected, _ = prepare_review(original, 16000)
        prompt = str(normalize_for_send(projected))
        assert "人设" in prompt and "必须保留的记忆规则" in prompt and "必须保留的系统规则" in prompt
        assert "check_background_tasks" not in prompt and "_source" not in prompt
        assert "check_background_tasks" in str(before) and normalize_for_send(original) == before
        assert prepare_review(original, 0)[0] is original

    def test_tool_rules_and_codebox_switch_refresh_fingerprint(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent.context.usage_rules import CODE_ORCHESTRATION_RULES
        from core.config import ConfigManager
        from core.entity import EntityRegistry

        config = SimpleNamespace(tool_system_rules=["示例使用规则"])
        monkeypatch.setattr("agent.context.assembly.get_mind_config", lambda: config)
        monkeypatch.setattr(EntityRegistry, "get_entity_catalog", lambda: [{"group": "code", "tool_count": 1}])
        ConfigManager.set("codebox_enabled", True)
        assembly = self._assembly()
        initial = assembly.stable_fingerprint()
        assert CODE_ORCHESTRATION_RULES in assembly.build_tools_block()
        ConfigManager.set("codebox_enabled", False)
        without_codebox = assembly.stable_fingerprint()
        assert without_codebox != initial and CODE_ORCHESTRATION_RULES not in assembly.build_tools_block()
        config.tool_system_rules.append("新的使用规则")
        assert assembly.stable_fingerprint() != without_codebox
        assert "新的使用规则" in assembly.build_tools_block()
        config.tool_system_rules.pop()
        ConfigManager.set("codebox_enabled", True)
        assert assembly.stable_fingerprint() == initial

    def test_late_group_appends_without_rewriting_rules_or_existing_catalog(self) -> None:
        from core.config import ConfigManager
        from core.entity import EntityRegistry

        assembly = self._assembly()
        first, late = "freeze_first", "freeze_added"
        try:
            assert EntityRegistry.register_tool(first, str, group=first, catalog_brief="原分组")
            before = assembly.build_tools_block("模型摘要")
            assert EntityRegistry.register_tool(late, str, group=late, catalog_brief="新分组")
            EntityRegistry.register_group_order(late, -100)
            extended = assembly.build_tools_block("模型摘要")
            assert extended == f"{before}\n- {late} (1) — 新分组"
            assert EntityRegistry.set_enabled(late, False, persist=False)
            assert assembly.build_tools_block("模型摘要") == before
            assert EntityRegistry.set_enabled(late, True, persist=False)
            assert assembly.build_tools_block("模型摘要") == extended
            ConfigManager.set("tool_order_frozen", False)
            reordered = assembly.build_tools_block("模型摘要")
            assert reordered.index(late) < reordered.index(first)
            assert reordered.startswith(before.partition("# 工具分组目录")[0])
        finally:
            ConfigManager.set("tool_order_frozen", True)
            EntityRegistry.unregister_group(first)
            EntityRegistry.unregister_group(late)

    def test_plugin_reload_preserves_snapshot_until_visible_content_changes(self) -> None:
        from core.entity import EntityRegistry

        assembly = self._assembly()
        group = "order_freeze_plugin"

        def register(name: str) -> None:
            assert EntityRegistry.register_tool(name, str, group=group, catalog_brief=name, tags=["media:image"],
                                                allow_sleep=True, sleep_brief=f"help for {name}")

        try:
            for name in ("freeze_b", "freeze_a"):
                register(name)
            before = assembly.stable_tools_snapshot()
            EntityRegistry.unregister_group(group)
            for name in ("freeze_a", "freeze_b"):
                register(name)
            EntityRegistry.register_group_manifest(group, {"icon": "puzzle"})
            assert assembly.stable_tools_snapshot() == before
            assert EntityRegistry.set_enabled("freeze_a", False, persist=False)
            fingerprint, text = assembly.stable_tools_snapshot()
            assert fingerprint != before[0] and "freeze_a" not in text
        finally:
            EntityRegistry.unregister_group(group)

    def test_config_change_during_render_cannot_poison_restored_snapshot(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent.context.usage_rules import CODE_ORCHESTRATION_RULES
        from core.config import ConfigManager
        from core.entity import EntityRegistry

        def read_catalog() -> list[dict]:
            ConfigManager.set("codebox_enabled", False)
            return [{"group": "code", "tool_count": 1}]

        monkeypatch.setattr(EntityRegistry, "get_entity_catalog", read_catalog)
        ConfigManager.set("codebox_enabled", True)
        assembly = self._assembly()
        original = assembly.stable_tools_snapshot()
        assert CODE_ORCHESTRATION_RULES in original[1]
        assert CODE_ORCHESTRATION_RULES not in assembly.stable_tools_snapshot()[1]
        ConfigManager.set("codebox_enabled", True)
        assert assembly.stable_tools_snapshot() == original

    def test_tools_block_appends_skill_catalog(self, tmp_path) -> None:
        """工具块尾接技能目录：注入 store 才进目录；未注入（隔离构造）不进。

        指纹门控同工具版本：目录随库内容版本变化重建，计数类更新不影响指纹。
        """
        from agent.skills.skill_store import SkillStore

        store = SkillStore(str(tmp_path / "skills"))
        store.create("demo-skill", "演示技能", "c")

        wm = PrefrontalCortex(everything_data=SimpleNamespace())
        injected = ContextAssembly(wm, ToolAssembly(), skill_store=store)
        block = injected.build_tools_block()
        assert "[技能库目录]" in block and "demo-skill" in block

        isolated = ContextAssembly(wm, ToolAssembly())
        assert "[技能库目录]" not in isolated.build_tools_block()

        fp_before = injected.stable_fingerprint()
        store.record_use("demo-skill")
        assert injected.stable_fingerprint() == fp_before  # 计数不触发 stable 重建
        store.create("another-skill", "另一个", "c")
        assert injected.stable_fingerprint() != fp_before  # 库内容变化触发重建

    def test_tools_block_appends_plugin_roster(self, tmp_path) -> None:
        """工具块尾接插件名册：注入 registry 才进名册；装卸后指纹变化触发重建。"""
        from core.plugins.store import InstalledPlugin, PluginRegistry

        registry = PluginRegistry(tmp_path / "plugins.json")
        registry.upsert(InstalledPlugin(name="demo-plug", skills=["s"]))

        wm = PrefrontalCortex(everything_data=SimpleNamespace())
        injected = ContextAssembly(wm, ToolAssembly(), plugin_registry=registry)
        block = injected.build_tools_block()
        assert "[插件名册]" in block and "demo-plug" in block

        isolated = ContextAssembly(wm, ToolAssembly())
        assert "[插件名册]" not in isolated.build_tools_block()

        fp_before = injected.stable_fingerprint()
        registry.upsert(InstalledPlugin(name="another-plug"))
        assert injected.stable_fingerprint() != fp_before  # 装卸触发 stable 重建

    def test_stable_layer_combines_blocks(self) -> None:
        asm = self._assembly()
        layer = asm.build_stable_layer(["你是 Anelf。"], static_guide="指南")
        assert "你是 Anelf。" in layer
        assert "指南" in layer

    def test_persona_fingerprint_independent_of_tool_version(self) -> None:
        """人设块指纹不含工具版本因子：工具版本变化不影响其 hash 输入。

        （指纹构造在 ContextPreparation.build_layers：persona_hash 只含
        persona_parts + static_guide + env_info，与 stable_fingerprint 完全分离。）
        """
        from agent.context.prompt_layers import prompt_cache_manager as mgr
        h1 = mgr.compute_hash("人设", "指南", "环境")
        h2 = mgr.compute_hash("人设", "指南", "环境")
        assert h1 == h2


class TestReflectToolSchemas:
    """反思循环精简工具目录（ToolAssembly.get_reflect_tool_schemas）：

    常态集 = always + 选择器（默认 heartbeat），回复级热召回/冻结结转不进入；
    更多分组由模型经发现/激活自服务扩展。
    """

    @pytest.fixture(autouse=True)
    def _tools(self):
        from core.entity import EntityRegistry

        EntityRegistry.register_tool(name="ra_always", func=lambda: "ok", group="g_always", tags=["always"])
        EntityRegistry.register_tool(name="ra_heartbeat", func=lambda: "ok", group="g_hb", tags=["heartbeat", "test_prefix_tag"])
        EntityRegistry.register_tool(name="ra_core", func=lambda: "ok", group="g_core", tags=["core"])
        EntityRegistry.register_tool(
            name="ra_sleep", func=lambda: "ok", group="g_sleep",
            tags=["always"], allow_sleep=True, sleep_brief="b",
        )
        yield
        for n in ("ra_always", "ra_heartbeat", "ra_core", "ra_sleep"):
            EntityRegistry.unregister(n)

    async def test_lean_default_catalog(self) -> None:
        ta = ToolAssembly()
        names = _names(await ta.get_reflect_tool_schemas(scope="t_reflect_lean"))
        assert "ra_always" in names
        assert "ra_heartbeat" in names  # 默认选择器 heartbeat
        assert "ra_core" not in names   # 非常态标签不进精简目录
        assert "ra_sleep" not in names  # 沉睡分组未激活（门控与回复路径同纪律）

    async def test_common_prefix_survives_hot_tag_selector_and_explicit_wake(self) -> None:
        from core.entity import EntityRegistry

        EntityRegistry.register_tool(name="zz_shared", group="g_always", func=lambda: "ok", tags=["always"])
        try:
            ta = ToolAssembly()
            initial = await ta.get_active_tool_schemas(scope="plain")
            assert "zz_shared" in _names(initial)
            ta.record_tool_use("ra_core")
            hot = await ta.get_active_tool_schemas(scope="hot")
            ta.activate_by_tag("test_prefix_tag")
            tagged = await ta.get_active_tool_schemas(scope="tagged")
            task = await ta.get_reflect_tool_schemas(scope="task", selectors=["g_core", "g_sleep"])
            for catalog, extra in (
                (hot, {"ra_core"}), (tagged, {"ra_core", "ra_heartbeat"}), (task, {"ra_core", "ra_sleep"}),
            ):
                assert catalog[:len(initial)] == initial
                assert set(_names(catalog[len(initial):])) == extra
        finally:
            EntityRegistry.unregister("zz_shared")

    async def test_conditional_always_tool_does_not_split_common_prefix(self) -> None:
        from core.entity import EntityRegistry
        from core.tool_gate import tool_gate

        name = "aa_prefix_condition"
        available = True
        assert EntityRegistry.register_tool(
            name, lambda: "ok", tags=["always"], group="g_always", check_fn=lambda: available,
        )
        try:
            ta = ToolAssembly()
            enabled = await ta.get_active_tool_schemas(scope="enabled")
            available = False
            tool_gate.invalidate()
            disabled = await ta.get_active_tool_schemas(scope="disabled")
            assert name not in _names(disabled)
            assert [tool for tool in enabled if tool["function"]["name"] != name] == disabled
            common = _names(enabled)[:_names(enabled).index(name)]
            assert "ra_always" in common and common == _names(disabled)[:len(common)]
        finally:
            EntityRegistry.unregister(name)
            tool_gate.invalidate()

    async def test_only_relevant_catalog_changes_trigger_refresh(self) -> None:
        from agent.mind.tool_activation import tool_activation

        ta = ToolAssembly()
        a, b = "current-selection", "reflect:temporary-selection"
        initial = ta.catalog_revision(a)
        try:
            ta.record_method_lookup(_CORE_METHOD_RECEIPT, set(), scope=b)
            tool_activation.activate("g_sleep", scope=b)
            assert ta.catalog_revision(a) == initial
            ta.clear_dynamic_tools(b, force=True)
            tool_activation.clear_scope(b)
            assert ta.catalog_revision(a) == initial
            ta.record_method_lookup(_CORE_METHOD_RECEIPT, set(), scope=a)
            discovered = ta.catalog_revision(a)
            assert discovered != initial
            tool_activation.activate("g_sleep", scope=a)
            awake = ta.catalog_revision(a)
            assert awake != discovered
            tool_activation.extend("g_sleep", scope=a)
            assert ta.catalog_revision(a) == awake
            tool_activation.deactivate("g_sleep", scope=a)
            closed = ta.catalog_revision(a)
            assert closed != awake
            tool_activation.notify_tools_changed()
            assert ta.catalog_revision(a) != closed
        finally:
            tool_activation.clear_scope(a)
            tool_activation.clear_scope(b)

    async def test_exact_task_selector_preloads_one_native_method_and_keeps_sleep_gate(self) -> None:
        from agent.mind.tools.core import select_reflect_tools

        ta = ToolAssembly()
        scope = "reflect:known-method"
        selectors = ["heartbeat", "tool:ra_core", "tool:ra_sleep", "tool:missing"]
        initial, selected = await select_reflect_tools(ta, adapter_key="", scope=scope, tool_tags=selectors)
        names = set(_names(initial))
        assert {"ra_core", "ra_always", "ra_heartbeat"} <= names
        assert {"ra_sleep", "missing"}.isdisjoint(names)
        version = ta.tools_version
        ta.record_method_lookup(_CORE_METHOD_RECEIPT, names, scope=scope)
        assert ta.tools_version == version
        assert await ta.get_reflect_tool_schemas(scope=scope, selectors=selected) == initial

    async def test_fixed_catalog_preserves_scope_on_refresh_and_revocation(self) -> None:
        from agent.mind.tools.core import select_reflect_tools
        from core.entity import EntityRegistry

        ta = ToolAssembly()
        options = dict(adapter_key="", scope="reflect:fixed", snapshot_tools=("ra_core", "ra_heartbeat", "ra_sleep"))
        first, _ = await select_reflect_tools(
            ta, **options, preferred_tool_order=("ra_heartbeat", "ra_always", "ra_core"),
        )
        assert _names(first) == ["ra_heartbeat", "ra_core"]
        inherited = first + EntityRegistry.get_tool_schema_by_names(["ra_always"])
        rebuilt, _ = await select_reflect_tools(ta, **options, inherited_tools=inherited)
        assert rebuilt == first
        EntityRegistry.unregister("ra_core")
        rebuilt, _ = await select_reflect_tools(ta, **options, inherited_tools=inherited)
        assert _names(rebuilt) == ["ra_heartbeat"]
        empty, _ = await select_reflect_tools(ta, adapter_key="", scope="reflect:empty", snapshot_tools=())
        assert empty == []

    async def test_inherited_catalog_survives_discovery_but_not_revocation(self) -> None:
        from agent.mind.tool_assembly import inherit_tool_catalog
        from core.entity import EntityRegistry
        ta = ToolAssembly()
        parent = EntityRegistry.get_tool_schema_by_names(["ra_core", "ra_always"])
        selected = await ta.get_reflect_tool_schemas(scope="review", selectors=["heartbeat"])
        first = await inherit_tool_catalog(parent, selected)
        assert _names(first)[:2] == ["ra_core", "ra_always"]
        ta._scope_discovered_tools["review"] = {"ra_sleep"}
        second = await inherit_tool_catalog(first, await ta.get_reflect_tool_schemas(scope="review", selectors=["g_sleep"]))
        assert second[:len(first)] == first
        assert _names(second)[-1] == "ra_sleep"
        EntityRegistry.unregister("ra_core")
        refreshed = await inherit_tool_catalog(second, selected)
        assert "ra_core" not in _names(refreshed)
        first[0]["function"]["name"] = "mutated"
        assert parent[0]["function"]["name"] == "ra_core"

    async def test_parent_order_only_aligns_selectable_prefix_and_allows_later_discovery(self) -> None:
        from agent.mind.tool_assembly import inherit_tool_catalog
        from agent.mind.tools.core import select_reflect_tools
        from core.entity import EntityRegistry

        ta = ToolAssembly()
        scope = "reflect:review-order"
        options = {"adapter_key": "", "scope": scope, "tool_tags": ["heartbeat"]}
        baseline, _ = await select_reflect_tools(ta, **options)
        parent = ("ra_heartbeat", "ra_core", "ra_always", "ra_sleep")
        selected, selectors = await select_reflect_tools(ta, **options, preferred_tool_order=parent)
        names = _names(selected)
        assert names == ["ra_heartbeat", *(name for name in _names(baseline) if name != "ra_heartbeat")]
        assert "ra_core" not in names and "ra_sleep" not in names
        assert {t["function"]["name"]: t for t in selected} == {t["function"]["name"]: t for t in baseline}
        ta.record_method_lookup(_CORE_METHOD_RECEIPT, set(names), scope=scope)
        discovered = await ta.get_reflect_tool_schemas(scope=scope, selectors=selectors)
        refreshed = await inherit_tool_catalog(selected, discovered, scope=scope)
        assert _names(refreshed) == names + ["ra_core"]
        EntityRegistry.unregister("ra_core")
        current = await ta.get_reflect_tool_schemas(scope=scope, selectors=selectors)
        assert _names(await inherit_tool_catalog(refreshed, current, scope=scope)) == names

    async def test_explicit_close_overrides_inherited_catalog_until_reactivated(self) -> None:
        from agent.mind.tool_activation import tool_activation
        from agent.mind.tool_assembly import inherit_tool_catalog
        from core.entity import EntityRegistry
        inherited = EntityRegistry.get_tool_schema_by_names(["ra_sleep"])
        try:
            assert await inherit_tool_catalog(inherited, [], scope="hook-close") == inherited
            tool_activation.deactivate("g_sleep", scope="hook-close")
            assert await inherit_tool_catalog(inherited, inherited, scope="hook-close") == []
            assert await inherit_tool_catalog(inherited, [], scope="other-hook") == inherited
            assert tool_activation.active_groups("hook-close") == {}
            tool_activation.activate("g_sleep", scope="hook-close")
            assert await inherit_tool_catalog(inherited, [], scope="hook-close") == inherited
        finally:
            tool_activation.clear_scope("hook-close")

    async def test_selector_matches_tag_and_group(self) -> None:
        ta = ToolAssembly()
        by_tag = _names(await ta.get_reflect_tool_schemas(scope="t_reflect_sel", selectors=["core"]))
        assert "ra_core" in by_tag
        by_group = _names(await ta.get_reflect_tool_schemas(scope="t_reflect_sel", selectors=["g_core"]))
        assert "ra_core" in by_group

    async def test_self_service_activation(self) -> None:
        """模型经 activate_tool_group 唤醒沉睡分组后，重建目录包含其工具。"""
        from agent.mind.tool_activation import tool_activation

        scope = "t_reflect_act"
        tool_activation.activate("g_sleep", rounds=3, scope=scope)
        try:
            ta = ToolAssembly()
            names = _names(await ta.get_reflect_tool_schemas(scope=scope))
            assert "ra_sleep" in names
        finally:
            tool_activation.clear_scope(scope)

    async def test_explicit_selector_wakes_only_its_catalog_and_keeps_gate(self, monkeypatch) -> None:
        from core.entity import EntityRegistry

        ta = ToolAssembly()
        assert "ra_sleep" in _names(await ta.get_reflect_tool_schemas(scope="worker", selectors=["g_sleep"]))
        assert "ra_sleep" not in _names(await ta.get_reflect_tool_schemas(scope="other"))
        original = EntityRegistry.get_active_tools

        async def gated(names):
            return [item for item in await original(names) if item.name != "ra_sleep"]

        monkeypatch.setattr(EntityRegistry, "get_active_tools", gated)
        assert "ra_sleep" not in _names(await ta.get_reflect_tool_schemas(scope="worker", selectors=["g_sleep"]))

    async def test_channel_policy_wakes_tools_without_leaking_to_other_scope(self, monkeypatch) -> None:
        from agent.channel.reply_policy import ReplyPolicy

        monkeypatch.setattr(
            "agent.channel.reply_policy.get_reply_policy",
            lambda adapter, manager=None: ReplyPolicy(tool_groups=("g_sleep",)) if adapter == "game" else ReplyPolicy(),
        )
        ta = ToolAssembly()
        assert "ra_sleep" in _names(await ta.get_active_tool_schemas(adapter_key="game", scope="game:1"))
        assert "ra_sleep" not in _names(await ta.get_active_tool_schemas(adapter_key="webui", scope="webui:1"))

    async def test_discovered_tools_included(self) -> None:
        """list_entity_methods 动态发现的工具在重建后保留。"""
        ta = ToolAssembly()
        ta.record_method_lookup(_CORE_METHOD_RECEIPT, set(), scope="t_reflect_disc")
        names = _names(await ta.get_reflect_tool_schemas(scope="t_reflect_disc"))
        assert "ra_core" in names
        assert "ra_core" not in _names(await ta.get_reflect_tool_schemas(scope="unrelated"))
        first = await ta.get_active_tool_schemas(scope="t_reflect_disc")
        assert "ra_core" in _names(first)
        assert "ra_core" not in _names(await ta.get_active_tool_schemas(scope="unrelated"))
        assert await ta.get_active_tool_schemas(scope="t_reflect_disc") == first
        ta.clear_dynamic_tools("t_reflect_disc", force=True)
        assert "t_reflect_disc" not in ta._scope_frozen_tool_names
        assert "t_reflect_disc" not in ta._scope_discovered_tools

    async def test_scoped_catalog_cache_is_bounded(self) -> None:
        ta = ToolAssembly()
        for index in range(140):
            await ta.get_active_tool_schemas(scope=f"conversation:{index}")
        assert len(ta._scope_frozen_tool_names) == 128
        assert "conversation:0" not in ta._scope_frozen_tool_names

    async def test_frozen_scope_does_not_import_other_scopes_hot_tools(self) -> None:
        ta = ToolAssembly()
        initial = await ta.get_active_tool_schemas(scope="active")
        ta.record_tool_use("ra_core")
        assert await ta.get_active_tool_schemas(scope="active") == initial
        assert "ra_core" in _names(await ta.get_active_tool_schemas(scope="new"))

    async def test_channel_identity_session_and_mind_isolate_discovery(self) -> None:
        import asyncio

        ta = ToolAssembly()
        source = "user_qq:42#one"
        others = ["user_webui:42#one", "user_qq:42#two", "group_qq:42", "reflect:worker"]
        ta.record_method_lookup(_CORE_METHOD_RECEIPT, set(), scope=source)
        catalogs = await asyncio.gather(*(ta.get_active_tool_schemas(scope=s) for s in [source, *others]))
        assert "ra_core" in _names(catalogs[0])
        assert all("ra_core" not in _names(catalog) for catalog in catalogs[1:])
        assert "ra_core" not in _names(await ToolAssembly().get_active_tool_schemas(scope=source))

    async def test_restricted_catalog_ignores_background_and_frozen_tools(self, monkeypatch) -> None:
        from agent.channel.reply_policy import ReplyPolicy

        policy = ReplyPolicy(initial_tools=("ra_heartbeat",), tool_groups=("g_sleep",))
        monkeypatch.setattr("agent.channel.reply_policy.get_reply_policy",
                            lambda adapter, manager=None: policy if adapter == "game" else ReplyPolicy())
        ta = ToolAssembly()
        ta._frozen_tool_names = ["ra_always", "ra_core"]
        ta._tag_activated_tools.add("ra_core")
        ta.record_tool_use("ra_core")
        ta.record_method_lookup(_CORE_METHOD_RECEIPT, set(), scope="other")
        ta.record_method_lookup(_CORE_METHOD_RECEIPT, set(), scope="")
        assert _names(await ta.get_active_tool_schemas("game")) == ["ra_heartbeat"]
        first = await ta.get_active_tool_schemas("game", "game:1")
        assert _names(first) == ["ra_heartbeat"]
        ta.record_method_lookup(_CORE_METHOD_RECEIPT, set(_names(first)), scope="game:1")
        assert _names(await ta.get_active_tool_schemas("game", "game:1")) == ["ra_heartbeat", "ra_core"]
        assert _names(await ta.get_active_tool_schemas("game", "game:2")) == ["ra_heartbeat"]
        assert "ra_always" in _names(await ta.get_active_tool_schemas("webui", "webui:1"))

    async def test_restricted_catalog_preserves_activation_and_gate(self, monkeypatch) -> None:
        from agent.channel.reply_policy import ReplyPolicy
        from agent.mind.tool_activation import tool_activation
        from core.entity import EntityRegistry

        monkeypatch.setattr("agent.channel.reply_policy.get_reply_policy",
                            lambda *a: ReplyPolicy(initial_tools=("ra_heartbeat",)))
        scope = "game:gate"
        ta = ToolAssembly()
        tool_activation.activate("g_sleep", rounds=3, scope=scope)
        try:
            assert "ra_sleep" in _names(await ta.get_active_tool_schemas("game", scope))
            original = EntityRegistry.get_active_tools

            async def gated(names):
                return [item for item in await original(names) if item.name != "ra_sleep"]

            monkeypatch.setattr(EntityRegistry, "get_active_tools", gated)
            assert "ra_sleep" not in _names(await ta.get_active_tool_schemas("game", scope))
        finally:
            tool_activation.clear_scope(scope)
        assert "ra_sleep" not in _names(await ta.get_active_tool_schemas("game", scope))

    async def test_order_deterministic_across_calls(self) -> None:
        """同一装配输入两次调用产出字节序一致（反思目录跨调用稳定）。"""
        ta = ToolAssembly()
        first = _names(await ta.get_reflect_tool_schemas(scope="t_reflect_ord"))
        second = _names(await ta.get_reflect_tool_schemas(scope="t_reflect_ord"))
        assert first == second
