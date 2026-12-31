"""技能自学习系统（agent.skills）单元测试。"""

from __future__ import annotations

import asyncio
import json
import re
import time
import zlib
from types import SimpleNamespace

import pytest

from agent.skills.curator import SkillCurator
from agent.skills.skill_index import SkillIndex
from agent.skills.skill_matcher import SkillMatcher
from agent.skills.skill_store import (
    Skill,
    SkillState,
    SkillStore,
    parse_skill_md,
    render_skill_md,
)


@pytest.fixture
def store(tmp_path) -> SkillStore:
    return SkillStore(str(tmp_path / "skills"))


@pytest.fixture(autouse=True)
def _isolate_vector_db(tmp_path, monkeypatch) -> None:
    """隔离技能向量库：默认路径指向临时文件，不读写真实 data 目录。"""
    from core.path import ConfigPaths
    monkeypatch.setattr(
        ConfigPaths, "SQLITE_DB", str(tmp_path / "data" / "agent.sqlite3"),
    )


async def test_required_skill_gates_registry_until_actual_full_delivery(store):
    from functools import partial

    from agent.skills.execution import check_required_skills, skill_execution, skill_result
    from core.entity import EntityRegistry
    from core.tool_preconditions import tool_precondition_port

    body = "先检查素材与目标，再执行发布。"
    store.create("publishing", "发布流程", body)
    store.set_required_tools("publishing", ["test_publish"])
    calls = []

    async def publish() -> str:
        calls.append(True)
        return "ok"

    def deliver(text: str = body, *, truncated: bool = False) -> None:
        payload = json.dumps({"name": "publishing", "content": text})
        result = skill_result(payload, "publishing", text)
        result.acknowledge(payload[:10] if truncated else payload)

    EntityRegistry.register_tool(name="test_publish", func=publish, group="tests")
    previous = tool_precondition_port.get() if tool_precondition_port.bound else None
    tool_precondition_port.set(partial(check_required_skills, store))
    try:
        with skill_execution():
            assert json.loads(await EntityRegistry.execute_tool("test_publish"))["outcome"] == "not_started"
            deliver(truncated=True)
            assert json.loads(await EntityRegistry.execute_tool("test_publish"))["required_skills"] == ["publishing"]
            assert calls == []
            deliver()
            assert await EntityRegistry.execute_tool("test_publish") == "ok"
            with skill_execution():
                assert "error" in json.loads(await EntityRegistry.execute_tool("test_publish"))
            assert await EntityRegistry.execute_tool("test_publish") == "ok"
            store.patch("publishing", content="新流程需要重新阅读")
            assert "error" in json.loads(await EntityRegistry.execute_tool("test_publish"))
        with skill_execution():
            assert check_required_skills(store, "test_publish") is not None
        assert len(calls) == 2
    finally:
        EntityRegistry.unregister("test_publish")
        if previous is None:
            tool_precondition_port.unbind()
        else:
            tool_precondition_port.set(previous)


async def test_required_skill_tag_delivery_and_corrupt_body(store, monkeypatch):
    from agent.skills.execution import check_required_skills, observe_messages, skill_execution
    from agent.skills.tag_context import SkillTagContext

    store.create("publishing", "发布流程", "完整的发布前检查")
    store.set_required_tools("publishing", ["test_publish"])
    with skill_execution():
        messages = await SkillTagContext(store).build("[skill:publishing]", [], scope="reflect:test")
        observe_messages([{**messages[0], "content": messages[0]["content"][:3]}])
        assert check_required_skills(store, "test_publish") is not None
        observe_messages(messages)
        assert check_required_skills(store, "test_publish") is None
    # 关联属于本地账本，外部技能内容不能自行声明工具约束。
    assert "required_tools" not in render_skill_md(store.get("publishing"))
    path = store.skills_dir / "publishing" / "SKILL.md"
    path.write_text("---\nname: [invalid\n---\n", encoding="utf-8")
    assert check_required_skills(store, "test_publish") is not None
    assert SkillStore(str(store.skills_dir)).required_skills("test_publish") == ["publishing"]
    path.unlink()
    assert check_required_skills(store, "test_publish") is not None


class FakeEmbedder:
    """确定性词袋嵌入：英文词 → crc32 维度计数，共享词越多余弦越高。"""

    def __init__(self, dims: int = 64, model: str = "fake-emb-v1") -> None:
        self.dims = dims
        self.client_name = model
        self.call_count = 0  # 嵌入调用计数（验证零重嵌恢复）

    @property
    def available(self) -> bool:
        return True

    async def embed_query(self, text: str) -> list[float]:
        self.call_count += 1
        vec = [0.0] * self.dims
        for tok in re.findall(r"[a-z0-9]+", text.lower()):
            vec[zlib.crc32(tok.encode()) % self.dims] += 1.0
        return vec

    async def embed_text(self, texts: list[str]) -> list[list[float]]:
        self.call_count += len(texts)
        return [await self.embed_query(t) for t in texts]


class TestSkillMdFormat:
    def test_roundtrip(self) -> None:
        """定义序列化只含内容性字段；账本经 store 落盘往返。"""
        skill = Skill(
            name="web-research",
            description="网络调研流程",
            trigger_patterns=["调研", "查资料"],
            content="# 步骤\n1. 搜索\n2. 总结",
            use_count=3,
            patch_count=1,
        )
        text = render_skill_md(skill)
        meta, body = parse_skill_md(text)
        assert meta["name"] == "web-research"
        assert meta["description"] == "网络调研流程"
        assert meta["trigger_patterns"] == ["调研", "查资料"]
        # 账本字段不进 SKILL.md（纯定义文件，社区格式兼容）
        assert "use_count" not in meta and "state" not in meta
        assert "步骤" in body

    def test_parse_without_frontmatter(self) -> None:
        meta, body = parse_skill_md("# 纯正文")
        assert meta == {} and body == "# 纯正文"

    def test_legacy_frontmatter_migrates(self, store: SkillStore) -> None:
        """旧格式 SKILL.md（账本混写在 frontmatter）首次加载即迁移拆分。"""
        legacy = (
            "---\n"
            "name: legacy-skill\n"
            "description: 旧版技能\n"
            "use_count: 5\n"
            "state: active\n"
            "last_activity_at: 1784300000.0\n"
            "---\n\n旧正文\n"
        )
        target = store.skills_dir / "legacy-skill"
        target.mkdir(parents=True, exist_ok=True)
        (target / "SKILL.md").write_text(legacy, encoding="utf-8")

        skill = store.get("legacy-skill")
        assert skill is not None
        assert skill.use_count == 5 and skill.match_count == 0
        assert skill.rationale == "" and skill.merged_into == ""
        assert skill.last_activity_at == 1784300000.0
        assert skill.content == "旧正文"
        # 拆分落盘：账本进 .meta.json，SKILL.md 重写为纯定义
        meta_file = target / ".meta.json"
        assert meta_file.is_file()
        ledger = json.loads(meta_file.read_text(encoding="utf-8"))
        assert ledger["use_count"] == 5 and ledger["last_activity_at"] == 1784300000.0
        fm, _ = parse_skill_md((target / "SKILL.md").read_text(encoding="utf-8"))
        assert "use_count" not in fm and "state" not in fm
        assert fm["name"] == "legacy-skill"

    def test_imported_skill_defaults_stable(self, store: SkillStore) -> None:
        """无账本的导入技能（社区格式）：活动时钟取文件 mtime，多次加载结果稳定。"""
        target = store.skills_dir / "community-skill"
        target.mkdir(parents=True, exist_ok=True)
        (target / "SKILL.md").write_text(
            "---\nname: community-skill\ndescription: 社区技能\n---\n\n正文\n",
            encoding="utf-8",
        )
        first = store.get("community-skill")
        assert first is not None and first.state == SkillState.ACTIVE
        assert first.last_activity_at == first.created_at
        time.sleep(0.01)
        second = store.get("community-skill")
        assert second is not None
        # mtime 兜底 + 首次加载已落账本：闲置计时不因重复解析被重置
        assert second.created_at == first.created_at
        assert second.last_activity_at == first.last_activity_at

    def test_parse_error_registered_and_cleared(self, store: SkillStore) -> None:
        """严格解析失败 → 登记为健康事实（抛给 AI 决策）；修复后自动清除。"""
        dirty = (
            "---\n"
            "name: broken-skill\n"
            "merged_into:\n"
            "- some-list-value\n"
            "---\n\n正文\n"
        )
        target = store.skills_dir / "broken-skill"
        target.mkdir(parents=True, exist_ok=True)
        (target / "SKILL.md").write_text(dirty, encoding="utf-8")

        assert store.get("broken-skill") is None  # 严格解析：不兜底
        errors = store.parse_errors
        assert "broken-skill" in errors
        assert "merged_into" in errors["broken-skill"] or "ValidationError" in errors["broken-skill"]

        # 修复通道：create 同名重建覆盖脏文件（严格模式下 get 为 None 走新建）
        store.create("broken-skill", "修复后的描述", "修复后的内容")
        assert store.parse_errors == {}
        skill = store.get("broken-skill")
        assert skill is not None and skill.description == "修复后的描述"

    def test_parse_error_cleared_on_delete(self, store: SkillStore) -> None:
        target = store.skills_dir / "broken-skill"
        target.mkdir(parents=True, exist_ok=True)
        (target / "SKILL.md").write_text("---\nmerged_into:\n- x\n---\n\nc\n", encoding="utf-8")
        assert store.get("broken-skill") is None
        assert "broken-skill" in store.parse_errors
        store.delete("broken-skill")
        assert store.parse_errors == {}

    def test_snapshot_includes_parse_errors(self, store: SkillStore) -> None:
        """健康快照透传解析失败事实（评审上下文与库健康工具共用）。"""
        target = store.skills_dir / "broken-skill"
        target.mkdir(parents=True, exist_ok=True)
        (target / "SKILL.md").write_text("---\nmerged_into:\n- x\n---\n\nc\n", encoding="utf-8")
        assert store.get("broken-skill") is None
        snapshot = SkillIndex(store).snapshot()
        assert "broken-skill" in snapshot["parse_errors"]


class TestSkillStore:
    def test_create_and_get(self, store: SkillStore) -> None:
        store.create("web-research", "调研", "# 内容", ["调研"])
        skill = store.get("web-research")
        assert skill is not None
        assert skill.description == "调研"
        assert skill.trigger_patterns == ["调研"]
        assert skill.state == SkillState.ACTIVE

    def test_create_existing_patches(self, store: SkillStore) -> None:
        store.create("s1", "v1", "内容1")
        store.create("s1", "v2", "内容2", ["新词"])
        skill = store.get("s1")
        assert skill.content == "内容2"
        assert skill.patch_count == 1
        assert "新词" in skill.trigger_patterns

    def test_patch(self, store: SkillStore) -> None:
        store.create("s1", "desc", "旧内容")
        patched = store.patch("s1", content="新内容", add_trigger_patterns=["a", "b"])
        assert patched.content == "新内容"
        assert patched.trigger_patterns == ["a", "b"]
        assert patched.patch_count == 1
        assert store.patch("nonexistent") is None

    def test_list_excludes_archived(self, store: SkillStore) -> None:
        store.create("s1", "d", "c")
        store.create("s2", "d", "c")
        store.set_state("s2", SkillState.ARCHIVED)
        names = [s.name for s in store.list_skills()]
        assert names == ["s1"]
        names_all = [s.name for s in store.list_skills(include_archived=True)]
        assert set(names_all) == {"s1", "s2"}

    def test_record_use(self, store: SkillStore) -> None:
        store.create("s1", "d", "c")
        store.record_use("s1")
        assert store.get("s1").use_count == 1

    def test_record_use_refreshes_activity(self, store: SkillStore) -> None:
        """读全文即消费：use_count +1 且刷新活动时间（重力计时以真实使用为准）。"""
        store.create("s1", "d", "c")
        before = store.get("s1").last_activity_at
        time.sleep(0.01)
        store.record_use("s1")
        skill = store.get("s1")
        assert skill.use_count == 1
        assert skill.last_activity_at > before

    def test_record_match_no_touch(self, store: SkillStore) -> None:
        """检索注入只计匹配：不刷 use_count、不刷活动时间（被匹配≠被消费）。"""
        store.create("s1", "d", "c")
        before = store.get("s1").last_activity_at
        time.sleep(0.01)
        store.record_match("s1")
        skill = store.get("s1")
        assert skill.match_count == 1 and skill.use_count == 0
        assert skill.last_match_at > 0.0
        assert skill.last_activity_at == before

    def test_merge_archives_sources(self, store: SkillStore) -> None:
        store.create("a", "desc a", "内容 a", ["qa"])
        store.create("b", "desc b", "内容 b", ["qb"])
        merged = store.merge(["a"], "b", content="合并后内容", add_trigger_patterns=["qa"])
        assert merged is not None and merged.content == "合并后内容"
        assert "qa" in merged.trigger_patterns
        assert "合并自: a" in merged.rationale
        src = store.get("a")
        assert src.state == SkillState.ARCHIVED and src.merged_into == "b"
        assert [s.name for s in store.list_skills()] == ["b"]

    def test_merge_target_missing(self, store: SkillStore) -> None:
        store.create("a", "d", "c")
        assert store.merge(["a"], "ghost", content="x") is None

    def test_rationale_roundtrip(self, store: SkillStore) -> None:
        store.create("s1", "d", "c", rationale="与 X 差异：覆盖容器路径变体")
        assert store.get("s1").rationale == "与 X 差异：覆盖容器路径变体"

    def test_delete(self, store: SkillStore) -> None:
        store.create("s1", "d", "c")
        assert store.delete("s1")
        assert store.get("s1") is None
        assert not store.delete("s1")

    def test_name_normalization(self, store: SkillStore) -> None:
        store.create("Web Research 调研!", "d", "c")
        assert store.get("web-research") is not None

    def test_pinned(self, store: SkillStore) -> None:
        store.create("s1", "d", "c")
        store.set_pinned("s1", True)
        assert store.get("s1").pinned is True

    def test_restore(self, store: SkillStore) -> None:
        """恢复：归档/闲置 → ACTIVE 且刷新活动时钟（否则重力立即打回）。"""
        store.create("s1", "d", "c")
        store.set_state("s1", SkillState.ARCHIVED)
        stale_activity = time.time() - 200 * 86400
        archived = store.get("s1")
        assert archived is not None
        archived.last_activity_at = stale_activity
        store.save(archived)
        version_before = store.version

        restored = store.restore("s1")
        assert restored is not None and restored.state == SkillState.ACTIVE
        assert restored.last_activity_at > stale_activity  # 活动时钟已刷新
        assert store.version > version_before  # 可匹配集变化，内容版本递增

        # stale 同样可恢复；不存在返回 None
        store.set_state("s1", SkillState.STALE)
        assert store.restore("s1").state == SkillState.ACTIVE
        assert store.restore("ghost") is None


class TestLedgerSeparation:
    """账本分离：计数更新只改 .meta.json，定义文件与内容版本字节稳定。"""

    def test_counters_leave_definition_untouched(self, store: SkillStore) -> None:
        store.create("s1", "d", "c")
        definition = (store.skills_dir / "s1" / "SKILL.md").read_text(encoding="utf-8")
        version = store.version

        store.record_use("s1")
        store.record_match("s1")
        store.set_pinned("s1", True)

        assert (store.skills_dir / "s1" / "SKILL.md").read_text(encoding="utf-8") == definition
        assert store.version == version  # 计数不进内容版本（缓存不失效）
        ledger = json.loads((store.skills_dir / "s1" / ".meta.json").read_text(encoding="utf-8"))
        assert ledger["use_count"] == 1 and ledger["match_count"] == 1
        assert ledger["pinned"] is True

    def test_state_change_bumps_version(self, store: SkillStore) -> None:
        store.create("s1", "d", "c")
        definition = (store.skills_dir / "s1" / "SKILL.md").read_text(encoding="utf-8")
        version = store.version
        store.set_state("s1", SkillState.ARCHIVED)
        assert store.version > version  # 可匹配集变化 → 缓存失效
        assert (store.skills_dir / "s1" / "SKILL.md").read_text(encoding="utf-8") == definition
        assert store.get("s1").state == SkillState.ARCHIVED

    def test_definition_save_bumps_version(self, store: SkillStore) -> None:
        store.create("s1", "d", "c")
        version = store.version
        store.patch("s1", content="新内容")
        assert store.version > version
        assert "新内容" in (store.skills_dir / "s1" / "SKILL.md").read_text(encoding="utf-8")


class TestSkillCatalog:
    """技能目录：stable 工具块的全量在役清单（append-only + 预算降级）。"""

    def test_lists_active_in_creation_order(self, store: SkillStore) -> None:
        from agent.skills.catalog import catalog_section

        store.create("first", "第一个技能", "c")
        time.sleep(0.01)
        store.create("second", "第二个技能", "c")
        store.create("archived-one", "已归档", "c")
        store.set_state("archived-one", SkillState.ARCHIVED)

        text = catalog_section(store)
        assert "[技能库目录]" in text
        assert text.index("- first:") < text.index("- second:")
        assert "archived-one" not in text  # 归档技能不进目录

    def test_idle_state_keeps_catalog_bytes_but_archive_updates_visibility(self, store: SkillStore) -> None:
        """可用状态迁移不破前缀，归档和恢复仍如实更新可见性。"""
        from types import SimpleNamespace

        from agent.context.assembly import ContextAssembly
        from agent.skills.catalog import catalog_section

        store.create("active-one", "在役技能", "c")
        store.create("stale-one", "闲置技能", "c")
        assembly = ContextAssembly(SimpleNamespace(), SimpleNamespace(tools_version=0, activation_version=0), skill_store=store)
        prompt = assembly.build_tools_block()
        fingerprint = assembly.stable_fingerprint()
        before = catalog_section(store)
        store.set_state("stale-one", SkillState.STALE)

        text = catalog_section(store)
        assert text == before
        assert assembly.build_tools_block() == prompt
        assert assembly.stable_fingerprint() == fingerprint
        assert store.get("stale-one").state is SkillState.STALE
        assert "- stale-one: 闲置技能" in text
        assert "- active-one: 在役技能" in text
        store.set_state("stale-one", SkillState.ACTIVE)
        assert catalog_section(store) == before
        store.set_state("stale-one", SkillState.ARCHIVED)
        assert "- stale-one:" not in catalog_section(store)
        assert assembly.stable_fingerprint() != fingerprint
        store.restore("stale-one")
        assert catalog_section(store) == before
        assert assembly.stable_fingerprint() == fingerprint
        store.patch("stale-one", description="修订后的准确描述")
        assert "- stale-one: 修订后的准确描述" in catalog_section(store)
        assert assembly.stable_fingerprint() != fingerprint

    def test_append_only_bytes_stable(self, store: SkillStore) -> None:
        """新技能只在尾部追加；计数类更新不改变目录字节。"""
        from agent.skills.catalog import catalog_section

        store.create("a-skill", "描述", "c")
        store.set_state("a-skill", SkillState.STALE)
        before = catalog_section(store)
        time.sleep(0.01)
        store.create("b-skill", "描述", "c")
        after = catalog_section(store)
        assert after.startswith(before)  # 既有行（含闲置行）不动，新行尾部追加
        store.record_match("a-skill")
        store.record_use("b-skill")
        assert catalog_section(store) == after  # 计数不进目录

    def test_budget_degrades_to_names_with_omission(self, store: SkillStore, monkeypatch) -> None:
        from agent.skills import catalog as catalog_mod

        monkeypatch.setattr(catalog_mod, "_catalog_enabled", lambda: True)
        for i in range(6):
            store.create(f"skill-{i}", f"技能 {i} 的较长描述内容", "c")
        assert "的较长描述" in catalog_mod.catalog_section(store)
        monkeypatch.setattr(
            "core.config.get_config_int",
            lambda key, default=0: 30 if key == "skills_catalog_max_chars" else default,
        )
        text = catalog_mod.catalog_section(store)
        assert "未列出" in text  # 超预算显式省略标记
        assert "的较长描述" not in text  # 描述被降级（截断/仅名称）

    def test_disabled_returns_empty(self, store: SkillStore, monkeypatch) -> None:
        from agent.skills import catalog as catalog_mod

        store.create("s1", "d", "c")
        monkeypatch.setattr(catalog_mod, "_catalog_enabled", lambda: False)
        assert catalog_mod.catalog_section(store) == ""

    def test_factor_tracks_version(self, store: SkillStore) -> None:
        from agent.skills.catalog import catalog_factor

        store.create("s1", "d", "c")
        before = catalog_factor(store)
        store.record_use("s1")
        assert catalog_factor(store) == before  # 计数不触发 stable 重建
        store.create("s2", "d", "c")
        assert catalog_factor(store) != before


class TestSkillMatcher:
    async def test_expired_shared_deadline_keeps_keyword_matches_without_waiting(self, store, monkeypatch):
        from unittest.mock import AsyncMock

        store.create("code-review", "代码审查", "步骤", ["审查"])
        matcher = SkillMatcher(store)
        embed = AsyncMock(side_effect=AssertionError("预算耗尽后不发起新网络请求"))
        monkeypatch.setattr(matcher.index, "text_vector", embed)
        vector = asyncio.get_running_loop().create_future()
        matched = await matcher.match(["审查", "代码检查"], query_vec_task=vector,
                                      deadline=asyncio.get_running_loop().time())
        assert [skill.name for skill, _ in matched] == ["code-review"]
        assert not vector.done()
        vector.cancel()
        embed.assert_not_awaited()

    @pytest.mark.parametrize("cancelled", [False, True])
    async def test_shared_vector_failure_keeps_keywords(self, store, monkeypatch, cancelled):
        from unittest.mock import AsyncMock

        store.create("code-review", "代码审查", "步骤", ["审查"])
        matcher = SkillMatcher(store)
        embed = AsyncMock()
        monkeypatch.setattr(matcher.index, "text_vector", embed)
        vector = asyncio.get_running_loop().create_future()
        if cancelled:
            vector.cancel()
        else:
            vector.set_exception(RuntimeError("embedding unavailable"))
        matched = await matcher.match(["审查"], query_vec_task=vector)
        assert [skill.name for skill, _ in matched] == ["code-review"]
        embed.assert_not_awaited()

    async def test_match_cancellation_preserves_shared_vector(self, store):
        store.create("code-review", "代码审查", "步骤", ["审查"])
        matcher = SkillMatcher(store)
        vector = asyncio.get_running_loop().create_future()
        task = asyncio.create_task(matcher.match(["审查"], query_vec_task=vector))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not vector.cancelled()
        vector.set_result(None)

    async def test_match_uses_definitions_after_vector_wait(self, store, monkeypatch):
        from unittest.mock import AsyncMock

        store.create("code-review", "代码审查", "旧步骤", ["审查"])
        matcher = SkillMatcher(store)

        async def embed(_query):
            store.delete("code-review")
            store.create("new-review", "新的审查", "新步骤", ["审查"])
            return None

        monkeypatch.setattr(matcher.index, "text_vector", AsyncMock(side_effect=embed))
        matched = await matcher.match(["审查"])
        assert [skill.name for skill, _ in matched] == ["new-review"]

    async def test_cold_match_does_not_embed_skill_catalog(self, store, monkeypatch):
        from unittest.mock import Mock

        monkeypatch.setattr("agent.skills.skill_index._EMBEDDING_CACHE_MAX", 8)
        for index in range(20):
            store.create(f"skill-{index}", "code review", "步骤", ["review"])
        embedder = FakeEmbedder()
        matcher = SkillMatcher(store, embedder)
        wake = Mock()
        monkeypatch.setattr("agent.memory.embedding.wake_embedding_worker", wake)

        assert await matcher.match(["code review"])
        assert embedder.call_count == 1
        wake.assert_called_once()
        curator = SkillCurator(store, matcher.index)
        assert await curator.backfill_vectors(embedder, 8) == 8
        assert await curator.backfill_vectors(embedder, 32) == 12
        assert await curator.backfill_vectors(embedder, 32) == 0
        before = embedder.call_count
        assert await matcher.match(["code review"])
        assert embedder.call_count == before + 1
        assert wake.call_count == 1

    async def test_query_lanes_overlap_and_do_not_retry_shared_failure(self, store, monkeypatch):
        import asyncio
        from unittest.mock import AsyncMock

        store.create("code-review", "代码审查", "步骤", ["审查"])
        matcher = SkillMatcher(store)
        started, release = set(), asyncio.Event()
        ready = asyncio.Event()
        vector = asyncio.get_running_loop().create_future()
        vector.set_result(None)

        async def embed(query):
            started.add(query)
            if len(started) == 2:
                ready.set()
            await release.wait()
            return None

        embed_mock = AsyncMock(side_effect=embed)
        monkeypatch.setattr(matcher.index, "text_vector", embed_mock)
        task = asyncio.create_task(matcher.match(["审查", "计划甲", "计划乙"], query_vec_task=vector))
        try:
            await asyncio.wait_for(ready.wait(), 2)
            assert started == {"计划甲", "计划乙"}
            release.set()
            matched = await task
            assert matched[0][0].name == "code-review"
            assert embed_mock.await_count == 2
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_keyword_match(self, store: SkillStore) -> None:
        store.create("web-research", "网络调研", "内容", ["调研", "搜索"])
        store.create("code-review", "代码审查", "内容", ["审查", "review"])
        matcher = SkillMatcher(store)
        matched = await matcher.match(["帮我调研一下这个话题"])
        assert matched and matched[0][0].name == "web-research"

    async def test_no_match(self, store: SkillStore) -> None:
        store.create("web-research", "网络调研", "内容", ["调研"])
        matcher = SkillMatcher(store)
        matched = await matcher.match(["完全无关的内容 xyz"])
        assert matched == []

    async def test_archived_matched_with_penalty(self, store: SkillStore) -> None:
        """归档旁路：归档技能仍参与匹配（方法保留召回价值），得分按系数降权。"""
        store.create("active-one", "d", "c", ["调研"])
        store.create("archived-one", "d", "c", ["调研"])
        store.set_state("archived-one", SkillState.ARCHIVED)
        matcher = SkillMatcher(store)
        matched = await matcher.match(["调研"])
        by_name = {s.name: score for s, score in matched}
        assert "archived-one" in by_name and "active-one" in by_name
        # 同原始分（同触发词命中），归档命中 = 在役 × 0.8 惩罚系数
        assert by_name["archived-one"] == pytest.approx(by_name["active-one"] * 0.8)

    async def test_archived_excluded_when_disabled(self, store: SkillStore, monkeypatch) -> None:
        """skills_match_include_archived=False 时归档技能退出匹配面。"""
        from core import config as config_mod

        store.create("s1", "d", "c", ["调研"])
        store.set_state("s1", SkillState.ARCHIVED)
        monkeypatch.setattr(
            config_mod, "get_config_bool",
            lambda key, default=False: False if key == "skills_match_include_archived" else default,
        )
        matcher = SkillMatcher(store)
        assert await matcher.match(["调研"]) == []

    async def test_name_token_keyword_match(self, store: SkillStore) -> None:
        """名称 token 关键词路：无 trigger_patterns 的技能也能被名称分词命中。"""
        store.create("comfyui-portrait-flow", "人像出图流程", "内容")
        matcher = SkillMatcher(store)
        # 双 token 命中（2/3 × 0.4 ≈ 0.27 ≥ 阈值）→ 匹配
        matched = await matcher.match(["用 comfyui 跑一下 portrait 流程"])
        assert matched and matched[0][0].name == "comfyui-portrait-flow"

    async def test_single_name_token_below_threshold(self, store: SkillStore) -> None:
        """单 token 命中（1/3 × 0.4 ≈ 0.13 < 阈值）不单独触发注入——防泛词泛化。"""
        store.create("comfyui-portrait-flow", "人像出图流程", "内容")
        matcher = SkillMatcher(store)
        assert await matcher.match(["随口提到 comfyui 而已"]) == []

    async def test_multi_query_lanes_max_merge(self, store: SkillStore) -> None:
        """多查询车道：仅第二条车道命中的技能按最高分合并入选。"""
        store.create("web-research", "网络调研", "内容", ["调研"])
        store.create("code-review", "代码审查", "内容", ["审查"])
        matcher = SkillMatcher(store)
        assert await matcher.match(["完全无关的内容"]) == []
        matched = await matcher.match(["完全无关的内容", "帮我审查一下这个改动"])
        assert [s.name for s, _ in matched] == ["code-review"]

    async def test_top_k(self, store: SkillStore) -> None:
        for i in range(5):
            store.create(f"s{i}", "d", "c", ["调研"])
        matcher = SkillMatcher(store)
        matched = await matcher.match(["调研"], top_k=2)
        assert len(matched) == 2

    async def test_redundant_fold_and_merge_signal(self, store: SkillStore) -> None:
        """近重复折叠：同簇技能只注入得分更高者，折叠记入合并信号。"""
        store.create("qq-media-fallback-a", "qq media download fallback",
                     "内容", ["qq media"])
        store.create("qq-media-fallback-b", "qq media download fallback",
                     "内容", ["qq media"])
        matcher = SkillMatcher(store, FakeEmbedder())
        await matcher.index.warm()
        matched = await matcher.match(["qq media download fallback"], top_k=3)
        assert len(matched) == 1
        signals = matcher.index.snapshot()["merge_signals"]
        assert signals and signals[0]["count"] == 1

    async def test_distinct_skills_not_folded(self, store: SkillStore) -> None:
        """不同域技能不折叠：各占各的坑位。"""
        store.create("qq-media-fallback", "qq media download fallback",
                     "内容", ["qq media"])
        store.create("cooking-recipe", "cooking recipe pasta dinner",
                     "内容", ["cooking"])
        matcher = SkillMatcher(store, FakeEmbedder())
        matched = await matcher.match(["qq media and cooking recipe"], top_k=3)
        assert len(matched) == 2


class TestSkillCurator:
    def test_active_to_stale(self, store: SkillStore) -> None:
        skill = store.create("s1", "d", "c")
        # 模拟 40 天未活动
        skill.last_activity_at = time.time() - 40 * 86400
        store.save(skill)
        curator = SkillCurator(store)
        report = curator.apply_automatic_transitions()
        assert report["staled"] == ["s1"]
        assert store.get("s1").state == SkillState.STALE

    def test_stale_to_archived(self, store: SkillStore) -> None:
        skill = store.create("s1", "d", "c")
        skill.state = SkillState.STALE
        skill.last_activity_at = time.time() - 100 * 86400
        store.save(skill)
        curator = SkillCurator(store)
        report = curator.apply_automatic_transitions()
        assert report["archived"] == ["s1"]
        assert store.get("s1").state == SkillState.ARCHIVED

    def test_pinned_exempt(self, store: SkillStore) -> None:
        skill = store.create("s1", "d", "c")
        skill.pinned = True
        skill.last_activity_at = time.time() - 200 * 86400
        store.save(skill)
        curator = SkillCurator(store)
        report = curator.apply_automatic_transitions()
        assert report["staled"] == [] and report["archived"] == []
        assert report["skipped_pinned"] == 1

    def test_recent_untouched(self, store: SkillStore) -> None:
        store.create("s1", "d", "c")
        curator = SkillCurator(store)
        report = curator.apply_automatic_transitions()
        assert report["staled"] == [] and report["archived"] == []

    def test_probation_zero_engagement_staled(self, store: SkillStore) -> None:
        """试用期快筛：零参与（无使用无匹配）的新技能直接降级。"""
        skill = store.create("s1", "d", "c")
        skill.created_at = time.time() - 20 * 86400
        store.save(skill)
        curator = SkillCurator(store)
        report = curator.apply_automatic_transitions()
        assert report["staled"] == ["s1"]

    def test_probation_matched_not_staled(self, store: SkillStore) -> None:
        """被检索到的试用期技能不降级：match 也是参与的证据。"""
        skill = store.create("s1", "d", "c")
        skill.created_at = time.time() - 20 * 86400
        store.save(skill)
        store.record_match("s1")
        curator = SkillCurator(store)
        report = curator.apply_automatic_transitions()
        assert report["staled"] == []

    def test_stale_soft_keep_on_match(self, store: SkillStore) -> None:
        """stale 软保留：仍被检索注入的技能不归档（有召回价值）。"""
        skill = store.create("s1", "d", "c")
        skill.state = SkillState.STALE
        skill.last_activity_at = time.time() - 100 * 86400
        store.save(skill)
        store.record_match("s1")  # 最近仍被匹配
        curator = SkillCurator(store)
        report = curator.apply_automatic_transitions()
        assert report["archived"] == []
        assert store.get("s1").state == SkillState.STALE

    async def test_build_agenda_clusters(self, store: SkillStore) -> None:
        """议程生成：相似聚类进合并候选，元数据事实完整呈现。"""
        store.create("qq-media-fallback-a", "qq media download fallback", "c", ["qq media"])
        store.create("qq-media-fallback-b", "qq media download fallback", "c", ["qq media"])
        store.create("cooking-recipe", "cooking recipe pasta dinner", "c", ["cooking"])
        index = SkillIndex(store, FakeEmbedder())
        await index.warm()  # 议程聚类只读缓存：先按生产流预热
        curator = SkillCurator(store, index)
        agenda = await curator.build_agenda()
        names = {c["name"] for cluster in agenda["merge_candidates"] for c in cluster}
        assert names == {"qq-media-fallback-a", "qq-media-fallback-b"}
        assert agenda["counts"]["active"] == 3


class TestSkillIndexFacts:
    async def test_write_advisory_similar(self, store: SkillStore) -> None:
        """写入诊断：与现有技能语义相近 → 相近事实（呈现给 AI，不是拒绝）。"""
        store.create("qq-media-fallback", "qq media download fallback flow",
                     "c", ["qq media"])
        index = SkillIndex(store, FakeEmbedder())
        facts = await index.write_advisory(
            name="qq-media-recovery", description="qq media download fallback flow",
            content="x", trigger_patterns=["qq media"],
        )
        similar = facts.get("similar_skills")
        assert similar and similar[0]["name"] == "qq-media-fallback"
        assert similar[0]["similarity"] >= 0.83

    async def test_write_advisory_distinct_no_facts(self, store: SkillStore) -> None:
        """不同域拟议写入无显著事实：快路径直通（空 facts）。"""
        store.create("qq-media-fallback", "qq media download fallback", "c")
        index = SkillIndex(store, FakeEmbedder())
        facts = await index.write_advisory(
            name="cooking-recipe", description="cooking recipe pasta dinner",
            content="x", trigger_patterns=["pasta"],
        )
        assert facts == {}

    async def test_write_advisory_no_substantive_change(self, store: SkillStore) -> None:
        """更新诊断：新旧正文几乎一致 → 无实质变化事实（防空转重写）。"""
        body = "步骤一 " * 60
        store.create("s1", "d", body)
        index = SkillIndex(store)
        facts = await index.write_advisory(
            name="s1", content=body + " ", updating=True,
        )
        assert "no_substantive_change" in facts

    async def test_write_advisory_trigger_collision(self, store: SkillStore) -> None:
        """触发词碰撞：泛词已被多个技能持有时呈现碰撞事实。"""
        for i in range(3):
            store.create(f"s{i}", "d", "c", [f"独有词{i}", "泛词"])
        index = SkillIndex(store)
        facts = await index.write_advisory(
            name="s3", description="d", content="c", trigger_patterns=["泛词"],
        )
        collisions = facts.get("trigger_collisions")
        assert collisions and collisions[0]["pattern"] == "泛词"
        assert len(collisions[0]["also_in"]) == 3

    def test_snapshot_metadata_facts(self, store: SkillStore) -> None:
        """库快照：计数/零参与/碰撞等元数据事实（无向量依赖）。"""
        old = store.create("old-zero", "d", "c")
        old.created_at = time.time() - 20 * 86400
        store.save(old)
        for i in range(3):
            store.create(f"s{i}", "d", "c", ["泛词"])
        snapshot = SkillIndex(store).snapshot()
        assert snapshot["counts"]["active"] == 4
        assert "old-zero" in snapshot["zero_engagement"]
        assert "泛词" in snapshot["trigger_collisions"]

    async def test_clusters_deterministic(self, store: SkillStore) -> None:
        store.create("a-one", "alpha beta gamma topic", "c")
        store.create("a-two", "alpha beta gamma topic", "c")
        store.create("b-one", "delta epsilon zeta topic", "c")
        index = SkillIndex(store, FakeEmbedder())
        await index.warm()  # 聚类只读缓存：先按生产流预热
        clusters = await index.clusters(threshold=0.8)
        flat = [{s.name for s in cluster} for cluster in clusters]
        assert {"a-one", "a-two"} in flat
        assert all("b-one" not in group for group in flat)
        # 聚类缓存：库与向量未变时直接复用（同对象语义等价）
        assert await index.clusters(threshold=0.8) == clusters
        # 库变更后缓存失效：新技能进入聚类范围
        store.create("a-three", "alpha beta gamma topic", "c")
        await index.warm()
        regrouped = await index.clusters(threshold=0.8)
        assert {"a-one", "a-two", "a-three"} in [{s.name for s in c} for c in regrouped]

    async def test_ensure_vectors_budget(self, store: SkillStore) -> None:
        """预算化补算：超出 budget 的技能本轮拿不到向量（防冷启动串行风暴）。"""
        for i in range(5):
            store.create(f"s{i}", f"skill number {i}", "c")
        index = SkillIndex(store, FakeEmbedder())
        skills = store.list_skills()
        vectors = await index.ensure_vectors(skills, budget=2)
        computed = [name for name, v in vectors.items() if v is not None]
        assert len(computed) == 2
        # 再次调用：已缓存的直接命中，剩余预算继续补算
        vectors2 = await index.ensure_vectors(skills, budget=2)
        assert sum(1 for v in vectors2.values() if v is not None) == 4

    async def test_warm_batch(self, store: SkillStore) -> None:
        """批量预热：一次 embed_text 填一批向量，幂等（全热后返回 0）。"""
        for i in range(3):
            store.create(f"s{i}", f"skill number {i}", "c")
        embedder = FakeEmbedder()
        index = SkillIndex(store, embedder)
        warmed = await index.warm(limit=4)
        assert warmed == 3
        assert await index.warm(limit=4) == 0
        assert index.cached_vector(store.get("s0")) is not None

    async def test_model_switch_full_rebuild(self, store: SkillStore) -> None:
        """模型手动切换：清空全部向量 → 标记重建 → rebuild_all 一次性全量重建。"""
        store.create("s1", "alpha beta topic", "c")
        store.create("s2", "delta epsilon topic", "c")
        embedder = FakeEmbedder(model="fake-emb-v1")
        index = SkillIndex(store, embedder)
        await index.warm()
        assert index.embedding_stats()["embedded"] == 2
        assert not index.rebuild_pending

        # 人为切换模型：检测即全清，无新旧并存过渡态
        index._embedder = FakeEmbedder(model="fake-emb-v2")
        await index.warm()  # warm 入口检测切换
        assert index.rebuild_pending
        assert index.embedding_stats()["embedded"] == 0
        assert index.embedding_stats()["model"] == "fake-emb-v2"
        assert index.embedding_stats()["rebuilding"] is True

        # rebuild_all 一次性全量重建（不分拍渐进）
        rebuilt = await index.rebuild_all()
        assert rebuilt == 2
        stats = index.embedding_stats()
        assert stats["embedded"] == 2 and stats["cache_keys"] == 2
        assert not index.rebuild_pending and not stats["rebuilding"]

    async def test_model_switch_rebuild_retry_on_failure(self, store: SkillStore) -> None:
        """重建失败时保持 pending（心跳重试），不静默丢状态。"""
        store.create("s1", "alpha beta topic", "c")
        index = SkillIndex(store, FakeEmbedder(model="fake-emb-v1"))
        await index.warm()

        class DeadEmbedder(FakeEmbedder):
            @property
            def available(self) -> bool:
                return False

        index._embedder = DeadEmbedder(model="fake-emb-dead")
        index._refresh_model()
        assert index.rebuild_pending
        rebuilt = await index.rebuild_all()
        assert rebuilt == 0 and index.rebuild_pending  # 端点不可用，待重试

    async def test_rebuild_when_already_embedded_no_false_alarm(self, store: SkillStore) -> None:
        """全部已嵌入时触发重建：正常完成，不误报"端点不可用"、不残留 pending。

        回归：total=0 曾被一律误判为端点故障——全嵌入状态下的重建会
        循环刷警告且 pending 永远清不掉。
        """
        store.create("s1", "alpha beta topic", "c")
        index = SkillIndex(store, FakeEmbedder())
        await index.warm()
        assert index.embedding_stats()["embedded"] == 1

        rebuilt = await index.rebuild_all()
        assert rebuilt == 0  # 无新嵌入（早已全部就绪）
        assert not index.rebuild_pending
        state = index.build_state()
        assert state["rebuilding"] is False
        assert state["last_rebuild"] is not None  # 完成记录正常更新

    async def test_prune_stale_vectors(self, store: SkillStore) -> None:
        """死键清理：删除后旧向量键在显式 prune 时清掉；内容变更在 embed_now 后清掉。"""
        store.create("s1", "alpha beta topic", "c")
        store.create("s2", "delta epsilon topic", "c")
        index = SkillIndex(store, FakeEmbedder())
        await index.warm()
        keys_before = len(index._vec_cache)
        store.delete("s2")
        index.prune_stale_vectors()
        assert len(index._vec_cache) == keys_before - 1
        stats = index.embedding_stats()
        assert stats["embedded"] == 1 and stats["total"] == 1

    async def test_embed_now_after_update(self, store: SkillStore) -> None:
        """CRUD 即时同步：更新表征后 embed_now 重嵌新文本，is_embedded 即时为真。"""
        store.create("s1", "alpha beta topic", "c")
        index = SkillIndex(store, FakeEmbedder())
        assert not index.is_embedded(store.get("s1"))
        assert await index.embed_now("s1")
        assert index.is_embedded(store.get("s1"))
        store.patch("s1", description="completely different gamma domain")
        assert not index.is_embedded(store.get("s1"))  # 新文本未嵌入
        assert await index.embed_now("s1")
        assert index.is_embedded(store.get("s1"))


class TestSkillVectorPersistence:
    """向量持久化：重启零重嵌恢复（商业级核心验收）。"""

    @pytest.fixture
    def db_path(self, tmp_path) -> str:
        return str(tmp_path / "skill_vectors.sqlite3")

    @pytest.mark.parametrize("path", ["single", "batch"])
    @pytest.mark.parametrize("change", ["rewrite", "delete", "model"])
    async def test_late_vector_never_overwrites_current_definition(
        self, store, db_path, monkeypatch, path, change,
    ):
        import sqlite3
        from unittest.mock import AsyncMock

        skill = store.create("s1", "old definition", "c")
        embedder = FakeEmbedder()
        index = SkillIndex(store, embedder, db_path=db_path)
        ready, release = asyncio.Event(), asyncio.Event()

        async def pending(_value):
            ready.set()
            await release.wait()
            return [1.0, 0.0] if path == "single" else [[1.0, 0.0]]

        method = "embed_query" if path == "single" else "embed_text"
        monkeypatch.setattr(embedder, method, AsyncMock(side_effect=pending))
        task = asyncio.create_task(index.skill_vector(skill) if path == "single" else index.warm())
        try:
            await asyncio.wait_for(ready.wait(), 2)
            if change == "rewrite":
                store.patch("s1", description="new definition")
                current = store.get("s1")
                index._cache_vector(index._vector_key(current), [0.0, 1.0])
                index._persist_skill_vector(current, [0.0, 1.0])
            elif change == "delete":
                store.delete("s1")
            else:
                embedder.client_name = "new-model"
            release.set()
            assert await task == (None if path == "single" else 0)
            with sqlite3.connect(db_path) as conn:
                rows = conn.execute("SELECT text_hash, vector FROM skill_vectors").fetchall()
            if change == "rewrite":
                from agent.memory.memory_utils import hash_text, unpack_embedding

                assert len(rows) == 1
                assert rows[0][0] == hash_text(index._embedding_text(store.get("s1")))
                assert unpack_embedding(rows[0][1]) == [0.0, 1.0]
            else:
                assert rows == []
                assert index.cached_vector(skill) is None
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_advisory_draft_cannot_replace_persisted_definition(self, store, db_path):
        skill = store.create("s1", "alpha beta topic", "original content")
        index = SkillIndex(store, FakeEmbedder(), db_path=db_path)
        await index.warm()
        await index.write_advisory(
            name="s1", description="different delta topic", content="new content", updating=True,
        )
        restarted = SkillIndex(store, FakeEmbedder(), db_path=db_path)
        assert restarted.is_embedded(skill)
        assert not restarted.rebuild_pending

    async def test_batch_length_mismatch_keeps_all_pending(self, store, db_path, monkeypatch):
        from unittest.mock import AsyncMock

        store.create("s1", "alpha topic", "c")
        store.create("s2", "beta topic", "c")
        embedder = FakeEmbedder()
        monkeypatch.setattr(embedder, "embed_text", AsyncMock(return_value=[[1.0]]))
        index = SkillIndex(store, embedder, db_path=db_path)
        assert await index.warm() == 0
        assert index.embedding_stats()["embedded"] == 0

    async def test_restart_zero_reembed(self, store: SkillStore, db_path: str) -> None:
        """嵌入 → 关闭 → 新实例（模拟重启）→ 向量从 SQLite 恢复，零嵌入调用。"""
        store.create("s1", "alpha beta topic", "c")
        store.create("s2", "delta epsilon topic", "c")
        first = SkillIndex(store, FakeEmbedder(), db_path=db_path)
        await first.warm()
        assert first.embedding_stats()["embedded"] == 2
        calls_after_first = first._embedder.call_count
        assert calls_after_first > 0  # 首次确实嵌入了

        # 模拟重启：全新实例 + 全新 embedder（计数归零）
        second_embedder = FakeEmbedder()
        second = SkillIndex(store, second_embedder, db_path=db_path)
        stats = second.embedding_stats()
        assert stats["embedded"] == 2
        assert second_embedder.call_count == 0  # 零嵌入调用恢复
        assert stats["rebuilding"] is False

    async def test_restart_after_model_switch_rebuilds(self, store: SkillStore, db_path: str) -> None:
        """切换模型后重启：旧模型向量作废清除，标记全量重建。"""
        store.create("s1", "alpha beta topic", "c")
        first = SkillIndex(store, FakeEmbedder(model="fake-emb-v1"), db_path=db_path)
        await first.warm()

        second = SkillIndex(store, FakeEmbedder(model="fake-emb-v2"), db_path=db_path)
        stats = second.embedding_stats()
        assert stats["embedded"] == 0
        assert second.rebuild_pending
        # 重建后恢复
        rebuilt = await second.rebuild_all()
        assert rebuilt == 1
        assert second.embedding_stats()["embedded"] == 1

    async def test_content_change_reembeds(self, store: SkillStore, db_path: str) -> None:
        """内容变更 → 重启时该行失效清除并重嵌（text_hash 失配）。"""
        store.create("s1", "alpha beta topic", "c")
        first = SkillIndex(store, FakeEmbedder(), db_path=db_path)
        await first.warm()
        store.patch("s1", description="completely different omega domain")

        second_embedder = FakeEmbedder()
        second = SkillIndex(store, second_embedder, db_path=db_path)
        assert second.embedding_stats()["embedded"] == 0
        assert second.rebuild_pending  # 失效行已清，待重建
        await second.rebuild_all()
        assert second.embedding_stats()["embedded"] == 1

    async def test_delete_syncs_db(self, store: SkillStore, db_path: str) -> None:
        """删除技能 → prune 同步删除持久化行，重启后不复活。"""
        store.create("s1", "alpha beta topic", "c")
        store.create("s2", "delta epsilon topic", "c")
        first = SkillIndex(store, FakeEmbedder(), db_path=db_path)
        await first.warm()
        store.delete("s2")
        first.prune_stale_vectors()

        second = SkillIndex(store, FakeEmbedder(), db_path=db_path)
        stats = second.embedding_stats()
        assert stats["embedded"] == 1 and stats["total"] == 1
        assert stats["rebuilding"] is False

    async def test_single_embed_persisted(self, store: SkillStore, db_path: str) -> None:
        """单技能 embed_now 同样持久化（行内按钮操作重启后不失效）。"""
        store.create("s1", "alpha beta topic", "c")
        first = SkillIndex(store, FakeEmbedder(), db_path=db_path)
        await first.embed_now("s1")

        second = SkillIndex(store, FakeEmbedder(), db_path=db_path)
        assert second.is_embedded(store.get("s1"))
        assert second._embedder.call_count == 0

    async def test_observer_index_never_touches_db(self, store: SkillStore, db_path: str) -> None:
        """无 embedder 的旁观者索引（Web 健康报告临时实例）绝不触碰持久层。

        回归：此前 library_health 的临时索引以空模型名校验 DB，
        把真模型存的向量全部误判失效删除——每次 Web 刷新清空全库。
        """
        store.create("s1", "alpha beta topic", "c")
        owner = SkillIndex(store, FakeEmbedder(), db_path=db_path)
        await owner.embed_now("s1")

        # 旁观者索引：Web library_health 同款构造（无 embedder）
        observer = SkillIndex(store, db_path=db_path)
        observer.snapshot()           # library_health 的调用路径
        observer.build_state()
        observer.prune_stale_vectors()
        assert observer.is_embedded(store.get("s1")) is False  # 旁观者本就无语义能力

        # 真索引重启恢复：向量必须还在
        second = SkillIndex(store, FakeEmbedder(), db_path=db_path)
        assert second.is_embedded(store.get("s1"))
        assert second._embedder.call_count == 0

    async def test_unready_client_never_invalidates_db(self, store: SkillStore, db_path: str) -> None:
        """客户端未就绪（client_name 空串）时不做任何失效判定。

        回归：启动/热重载窗口期 client_name 为 ""，加载校验会把
        真模型存的向量全部误判失效——"不知道"不等于"无模型"。
        """
        store.create("s1", "alpha beta topic", "c")
        owner = SkillIndex(store, FakeEmbedder(model="real-model"), db_path=db_path)
        await owner.embed_now("s1")

        # 模拟重启早期：embedding 客户端尚未注册（client_name 为空）
        unready = FakeEmbedder(model="")
        idx = SkillIndex(store, unready, db_path=db_path)
        stats = idx.embedding_stats()  # 触发加载尝试
        assert stats["embedded"] == 0  # 未加载（延迟到客户端就绪）
        assert not idx.rebuild_pending  # 不做失效判定

        # 客户端就绪后：正常恢复，DB 未受损
        ready = SkillIndex(store, FakeEmbedder(model="real-model"), db_path=db_path)
        assert ready.is_embedded(store.get("s1"))
        assert ready._embedder.call_count == 0


class TestSkillTools:
    @pytest.fixture(autouse=True)
    def _unbind_skill_port(self):
        yield
        from agent.skills import tools as skill_tools
        skill_tools.skill_tools_port.unbind()

    async def _patch_tools(self, store: SkillStore, monkeypatch) -> None:
        from agent.skills import tools as skill_tools
        skill_tools.skill_tools_port.set(
            skill_tools.SkillToolDeps(store, SkillMatcher(store, FakeEmbedder()))
        )

    async def test_create_and_list(self, store: SkillStore, monkeypatch) -> None:
        await self._patch_tools(store, monkeypatch)
        from agent.skills import tools as skill_tools

        result = json.loads(await skill_tools.create_skill(
            name="t1", description="测试", content="内容", trigger_patterns="测试,示例",
        ))
        assert result["ok"]

        listed = json.loads(skill_tools.list_skills())
        assert listed["count"] == 1
        assert listed["skills"][0]["name"] == "t1"
        store.set_state("t1", SkillState.STALE)
        assert json.loads(skill_tools.list_skills())["skills"][0]["state"] == "stale"

        detail = json.loads(skill_tools.get_skill("t1"))
        assert detail["content"] == "内容"

        updated = json.loads(await skill_tools.update_skill("t1", content="完全不同的新内容"))
        assert updated["patch_count"] == 1

        searched = json.loads(await skill_tools.search_skills("测试"))
        assert len(searched["local"]) >= 1

    async def test_get_skill_counts_consumption(self, store: SkillStore, monkeypatch) -> None:
        """get_skill 读全文即消费：计数并刷新活动时间（重力计时依据）。"""
        await self._patch_tools(store, monkeypatch)
        from agent.skills import tools as skill_tools

        store.create("s1", "d", "c")
        before = store.get("s1").last_activity_at
        time.sleep(0.01)
        result = json.loads(skill_tools.get_skill("s1"))
        assert result["ok"] and result["use_count"] == 1
        assert store.get("s1").last_activity_at > before

    async def test_review_checks_local_skills_without_consumption_and_commits_once(self, store: SkillStore, monkeypatch) -> None:
        from agent.skills import tools
        from agent.skills.review_evidence import reviewing

        await self._patch_tools(store, monkeypatch)
        before = store.create("example", "说明", "现有流程").last_activity_at
        with reviewing([]):
            check = json.loads(await asyncio.to_thread(tools.get_skill, "example"))
            assert check["content"] == "现有流程" and check["use_count"] == 0
            assert store.get("example").last_activity_at == before
            assert "error" in json.loads(await tools.search_skills("test", scope="all"))
            pending = json.loads(await tools.update_skill("example", content="现有流程"))
            assert pending["written"] is False and pending["facts"]["no_substantive_change"] == 1.0
            assert store.get("example").patch_count == 0
            assert "error" in json.loads(await tools.update_skill("unknown", content="内容", decision="核对"))
            saved = json.loads(await tools.update_skill("example", content="修订正文", decision="补充验证"))
            assert saved["written"] and store.get("example").patch_count == 1
            assert "error" in json.loads(await tools.create_skill("again", "说明", "内容", decision="重复写入"))
            assert "error" in json.loads(tools.merge_skills("again", "example", "重复写入"))
            assert not store.get("again") and store.get("example").content == "修订正文"
        assert json.loads(tools.get_skill("example"))["use_count"] == 1
        assert json.loads(await tools.update_skill("example", description="新说明"))["written"]
        assert json.loads(await tools.update_skill("example", content="修订正文", add_trigger_patterns="新触发词"))["written"]
        assert not json.loads(await tools.update_skill("example", add_trigger_patterns="新触发词"))["written"]
        assert json.loads(await tools.create_skill("again", "说明", "内容", decision="新任务"))["written"]

    @pytest.mark.parametrize("updating", [False, True])
    async def test_length_advice_saves_once_without_confirmation(self, store: SkillStore, monkeypatch, updating: bool) -> None:
        from agent.skills import tools as skill_tools
        from core.config import ConfigManager

        await self._patch_tools(store, monkeypatch)
        ConfigManager.set("skills_body_advise_chars", 40)
        if updating:
            store.create("t1", "旧流程", "已经失效的步骤")
        content = "完整流程中的必要细节和验证步骤。" * 10
        result = json.loads(await skill_tools.update_skill("t1", content=content) if updating else
                            await skill_tools.create_skill("t1", "新的完整流程", content))
        assert result["ok"] and "status" not in result
        assert result["advisory"] == {"body_over_advice": {"chars": len(content), "advice": 40}}
        saved = store.get("t1")
        assert saved.content == content and saved.patch_count == int(updating)
        assert SkillStore(str(store.skills_dir)).get("t1").content == content

    async def test_decision_protocol_create(self, store: SkillStore, monkeypatch) -> None:
        """决策协议：相近拟议创建首次返回诊断（不写入），带 decision 回执后写入。"""
        await self._patch_tools(store, monkeypatch)
        from agent.skills import tools as skill_tools

        store.create("qq-media-fallback", "qq media download fallback flow",
                     "内容", ["qq media"])
        first = json.loads(await skill_tools.create_skill(
            name="qq-media-recovery", description="qq media download fallback flow",
            content="新内容", trigger_patterns="qq media",
        ))
        assert first["status"] == "needs_decision"
        assert first["written"] is False
        assert first["facts"]["similar_skills"][0]["name"] == "qq-media-fallback"
        assert {o["action"] for o in first["options"]} == {"merge", "confirm", "abort"}
        assert store.get("qq-media-recovery") is None  # 未写入

        second = json.loads(await skill_tools.create_skill(
            name="qq-media-recovery", description="qq media download fallback flow",
            content="新内容", trigger_patterns="qq media",
            decision="覆盖容器路径变体，与现有技能差异明确",
        ))
        assert second["ok"]
        skill = store.get("qq-media-recovery")
        assert skill is not None
        assert "容器路径变体" in skill.rationale

    async def test_decision_protocol_update_noop(self, store: SkillStore, monkeypatch) -> None:
        """决策协议：无实质变化的更新先返回诊断，带理由确认后写入。"""
        await self._patch_tools(store, monkeypatch)
        from agent.skills import tools as skill_tools

        body = "步骤一 " * 600
        store.create("t1", "d", body)
        first = json.loads(await skill_tools.update_skill("t1", content=body + " "))
        assert first["status"] == "needs_decision"
        assert "no_substantive_change" in first["facts"]
        assert "body_over_advice" in first["facts"]
        assert first["written"] is False and store.get("t1").patch_count == 0
        assert "创建或更新" in next(o["how"] for o in first["options"] if o["action"] == "confirm")

        second = json.loads(await skill_tools.update_skill(
            "t1", content=body + " ", decision="补充收尾步骤",
        ))
        assert second["ok"]
        assert store.get("t1").patch_count == 1
        assert store.get("t1").rationale == "补充收尾步骤"

    async def test_merge_skills_tool(self, store: SkillStore, monkeypatch) -> None:
        await self._patch_tools(store, monkeypatch)
        from agent.skills import tools as skill_tools

        store.create("src-a", "d", "内容 a")
        store.create("target-b", "d", "内容 b")
        result = json.loads(skill_tools.merge_skills(
            sources="src-a", target="target-b", content="合并后内容",
        ))
        assert result["ok"] and result["archived_sources"] == ["src-a"]
        assert store.get("target-b").content == "合并后内容"
        assert store.get("src-a").state == SkillState.ARCHIVED

    async def test_restore_skill_tool(self, store: SkillStore, monkeypatch) -> None:
        """restore_skill：归档技能恢复为可用；已在役幂等；不存在报 NOT_FOUND。"""
        await self._patch_tools(store, monkeypatch)
        from agent.skills import tools as skill_tools

        store.create("s1", "d", "c")
        store.set_state("s1", SkillState.ARCHIVED)
        result = json.loads(skill_tools.restore_skill("s1"))
        assert result["ok"] and result["previous_state"] == "archived"
        assert store.get("s1").state == SkillState.ACTIVE

        again = json.loads(skill_tools.restore_skill("s1"))
        assert again["ok"] and "已是可用状态" in again["message"]

        missing = json.loads(skill_tools.restore_skill("ghost"))
        assert missing["cause"] == "not_found"

    async def test_library_health_tool(self, store: SkillStore, monkeypatch) -> None:
        await self._patch_tools(store, monkeypatch)
        from agent.skills import tools as skill_tools

        store.create("qq-media-fallback-a", "qq media download fallback", "c")
        store.create("qq-media-fallback-b", "qq media download fallback", "c")
        payload = json.loads(await skill_tools.skill_library_health())
        assert payload["counts"]["active"] == 2
        assert any({"qq-media-fallback-a", "qq-media-fallback-b"} ==
                   {m["name"] for m in cluster}
                   for cluster in payload.get("similar_clusters", []))


class TestSkillWebSerialization:
    """Web 服务层序列化（向量状态随 CRUD 同步可见）。"""

    def test_summary_embedded_field(self, tmp_path) -> None:
        """列表/详情带 embedded 字段；无索引时降级为 None。"""
        from services.skill import SkillService, _skill_summary

        svc = SkillService(str(tmp_path / "skills"))
        svc.create_skill("s1", "d", "c", ["t"])
        item = [s for s in svc.list_skills() if s["name"] == "s1"][0]
        assert item["embedded"] is None  # 无 runtime → 索引不可用 → 降级
        assert "match_count" in item and "rationale" in item

        # 有索引时按缓存命中返回布尔
        store = SkillStore(str(tmp_path / "skills"))
        skill = store.get("s1")
        index = SkillIndex(store, FakeEmbedder())
        assert _skill_summary(skill, index)["embedded"] is False
        # 嵌入后为真
        import asyncio
        asyncio.run(index.embed_now("s1"))
        assert _skill_summary(store.get("s1"), index)["embedded"] is True

    def test_health_embedding_stats(self, tmp_path) -> None:
        """健康报告带向量覆盖统计（embedded/total/cache_keys/model）。"""
        from services.skill import SkillService

        svc = SkillService(str(tmp_path / "skills"))
        svc.create_skill("s1", "d", "c")
        health = svc.library_health()
        assert "embedding" in health
        assert set(health["embedding"]) == {"embedded", "total", "cache_keys", "model", "rebuilding"}
        assert health["embedding"]["total"] == 1


class TestSkillReviewerContract:
    """SkillReviewer 与 LLM 钩子面（agent/hooks_llm）的契约。

    评审已迁移：不再自订阅 EVENT_AFTER_REPLY，而是经钩子面注册
    ``skill_review`` 钩子（event=after_reply, context=transcript），
    继承本轮快照，在评审内按需查阅完整证据。
    """

    @pytest.fixture(autouse=True)
    def _clean_hook_registry(self):
        from agent.hooks_llm import HookRegistry
        HookRegistry.clear()
        yield
        HookRegistry.clear()

    @pytest.mark.parametrize("mode", ["none", "lean"])
    async def test_review_without_transcript_does_not_claim_conversation_evidence(self, store: SkillStore, mode: str) -> None:
        from unittest.mock import AsyncMock

        from agent.hooks_llm import HookContext, HookContextMode
        from agent.skills.background_review import SkillReviewer

        mind = SimpleNamespace(reflect=AsyncMock(return_value="库事实已核验"))
        reviewer = SkillReviewer(mind, store)
        ctx = HookContext(name="skill_review", event="after_reply", scope="user_qq:1",
                          context_mode=HookContextMode(mode), payload={"execution_summary": "private conversation",
                                                                     "tool_order": ["private_tool"]},
                          messages=[{"role": "system", "content": "fixed instructions"}] if mode == "lean" else [])
        await reviewer._run(ctx)
        sent = mind.reflect.await_args.args[0]
        assert "未继承原对话" in sent[-1]["content"]
        assert "private conversation" not in str(sent)
        assert mind.reflect.await_args.kwargs["preferred_tool_order"] == ()
        assert "以上是本轮对话的完整" not in str(sent)

    async def test_registers_hook_and_reflects_with_transcript(self, store: SkillStore, monkeypatch) -> None:
        from unittest.mock import AsyncMock

        from agent.hooks_llm import HookContext, HookContextMode, HookRegistry
        from agent.skills.background_review import _HOOK_NAME, SkillReviewer
        from core.config import ConfigManager

        ConfigManager.set("skills_body_advise_chars", 3500)

        mind = SimpleNamespace(reflect=AsyncMock(return_value="沉淀了一个技能"))
        reviewer = SkillReviewer(mind, store)
        reviewer.start()
        try:
            spec = HookRegistry.get(_HOOK_NAME)
            assert spec is not None
            assert spec.event == "after_reply"
            assert spec.context is HookContextMode.TRANSCRIPT
            assert spec.tool_tags == ("skills",)
            assert spec.max_iterations == 5
            # 冷却限制同一会话的触发频率，不截断单次执行。
            assert spec.cooldown_seconds > 0

            ctx = HookContext(
                name=spec.name, event="after_reply", scope="user_q:1",
                max_iterations=4,
                payload={"error": False, "execution_summary": "[已执行操作摘要]\n  #1 recall(q=x) → ok"},
                messages=[
                    {"role": "system", "content": "人设"},
                    {"role": "user", "content": "[uid:1] 帮我查 recall 用法"},
                    {"role": "assistant", "content": "", "tool_calls": []},
                    {"role": "tool", "tool_call_id": "c1", "content": "recall(q=x) → ok"},
                ],
            )
            out = await spec.handler(ctx)
            mind.reflect.assert_awaited_once()
            base_messages = mind.reflect.await_args.args[0]
            # transcript 快照在前、评审指令以 user 角色追加在尾部
            assert base_messages[0]["content"] == "人设"
            assert base_messages[-1]["role"] == "user"
            assert "技能评审员" in base_messages[-1]["content"]
            assert base_messages[:-1] == ctx.messages
            assert "建议 3500 字" in base_messages[-1]["content"]
            assert "模型调用预算 4" in base_messages[-1]["content"]
            assert "needs_decision 表示尚未写入" in base_messages[-1]["content"]
            assert mind.reflect.await_args.kwargs["max_iterations"] == 4
            assert mind.reflect.await_args.kwargs["options"] == {"reasoning_effort": "low"}
            assert out == "沉淀了一个技能"
        finally:
            reviewer.stop()
            assert HookRegistry.get(_HOOK_NAME) is None

    async def test_review_matches_real_candidates_and_keeps_model_configuration(self, store: SkillStore) -> None:
        from unittest.mock import AsyncMock, Mock, patch

        from agent.hooks_llm import HookContext
        from agent.judgment.gate import WorkDecision
        from agent.skills.background_review import SkillReviewer
        from core.config import ConfigManager

        store.create("data-merge", "合并数据表", "按列名合并", ["合并数据表"])
        store.create("hot-skill", "高频无关技能", "步骤", ["无关话题"])
        store.record_use("hot-skill")
        mind = SimpleNamespace(reflect=AsyncMock(return_value=""))
        index = SkillIndex(store)
        index.snapshot = Mock(side_effect=AssertionError("对话评审不应读取全库健康快照"))
        reviewer = SkillReviewer(mind, store, index=index)
        ctx = HookContext(name="skill_review", event="after_reply", scope="local", model="review-model",
                          payload={"execution_summary": "完成检验"},
                          messages=[{"role": "user", "content": "合并数据表"}, {"role": "assistant", "content": "已核对"}])
        with patch("agent.skills.background_review.assess_optional_work", return_value=WorkDecision(True, "test")) as gate:
            for value in ("medium", ""):
                ConfigManager.set("skills_review_reasoning_effort", value)
                await reviewer._run(ctx)
                request = mind.reflect.await_args
                prompt = request.args[0][-1]["content"]
                assert "data-merge" in prompt and "hot-skill" not in prompt
                options = {"_model_id": ctx.model, **({"reasoning_effort": value} if value else {})}
                assert request.kwargs["options"] == options
                assert "library_health" not in gate.await_args.args[2]
        index.snapshot.assert_not_called()

    async def test_long_review_keeps_decisive_evidence_and_expires_on_exit(self, store: SkillStore) -> None:
        from contextvars import copy_context

        from agent.hooks_llm import HookContext
        from agent.skills.background_review import SkillReviewer
        from agent.skills.review_evidence import prepare_review
        from agent.skills.tools import read_review_evidence
        from core.activity import activity_owner

        stable = {"role": "system", "content": "只记已核实的操作", "_layer": "stable"}
        messages = [
            stable, {"role": "user", "content": "校对文档"},
            {"role": "assistant", "tool_calls": [{"id": "x", "function": {"name": "route"}}],
             "_source": {"origin": "tool_dispatch", "resolved": {
                 "x": {"name": "check", "arguments": '{"password":"secret-value"}'},
             }}},
            {"role": "tool", "tool_call_id": "x", "content": '{"error":"格式错误"}'},
            {"role": "user", "content": "更正，必须保留缩进", "_source": {"origin": "steer"}},
            {"role": "assistant", "tool_calls": [{"id": "x", "function": {"name": "verify"}}]},
            {"role": "tool", "tool_call_id": "x", "content": [
                {"type": "text", "text": "核验" + "文" * 18000 + "完成"},
                {"type": "image_url", "image_url": {"url": "private-media"}},
            ]},
            {"role": "assistant", "tool_calls": [{"id": "y", "function": {"name": "sensitive"}}]},
            {"role": "tool", "tool_call_id": "y", "_sensitive_result": True, "content": "private-result"},
        ]
        assert prepare_review(messages, 0)[0] is messages
        short = [{**stable, "content": "规则" * 10000}, *messages[1:4]]
        assert prepare_review(short, 16000)[0] is short
        inherited = []

        async def reflect(sent, **kwargs):
            assert sent[0] is stable and len(sent) == 3
            assert "read_review_evidence" in kwargs["snapshot_tools"] and "read_review_evidence" in sent[-1]["content"]
            body = sent[1]["content"]
            assert len(body) < 16000
            assert body.index("check [error]") < body.index("必须保留缩进") < body.index("verify [ok]")
            assert "完成" in body and "格式错误" in body
            assert not any(raw in body for raw in ("secret-value", "private-media", "private-result"))
            assert "secret-value" not in read_review_evidence(2) and "private-result" not in read_review_evidence(5)
            first = json.loads(await asyncio.to_thread(read_review_evidence, 4))
            assert first["next_offset"] == 6000 and first["content"].startswith("核验")
            last = json.loads(read_review_evidence(4, 18000))
            assert last["next_offset"] is None and last["content"].endswith("完成")
            assert "error" in json.loads(read_review_evidence(0))
            assert "error" in json.loads(read_review_evidence(4, 99999))
            with activity_owner(kind="task", label="其他任务"):
                assert "error" in json.loads(read_review_evidence(4))
            inherited.append(copy_context())
            raise asyncio.CancelledError

        reviewer = SkillReviewer(SimpleNamespace(reflect=reflect), store)
        ctx = HookContext(name="skill_review", event="after_reply", scope="local", payload={},
                          messages=messages, tool_tags=("skills",))
        with activity_owner(kind="hook", label="技能评审"), pytest.raises(asyncio.CancelledError):
            await reviewer._run(ctx)
        assert "error" in json.loads(inherited[0].run(read_review_evidence, 4))
        assert "error" in json.loads(read_review_evidence(4))

    async def test_when_gate_requires_transcript_messages(self, store: SkillStore, monkeypatch) -> None:
        from agent.hooks_llm import HookRegistry
        from agent.skills.background_review import _HOOK_NAME, SkillReviewer

        mind = SimpleNamespace()
        reviewer = SkillReviewer(mind, store)
        reviewer.start()
        try:
            spec = HookRegistry.get(_HOOK_NAME)
            assert spec is not None and spec.when is not None
            # error / 无快照 / 快照过薄 → 门控不触发
            assert spec.when({"error": True, "messages": [{"role": "user", "content": "x"}] * 3}) is False
            assert spec.when({"error": False, "messages": []}) is False
            assert spec.when({"error": False, "messages": [{"role": "user", "content": "x"}]}) is False
            assert spec.when({"error": False, "messages": [
                {"role": "user", "content": "a"}, {"role": "assistant", "content": "b"},
            ]}) is False
            payload = {"messages": [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}]}
            assert not spec.when({**payload, "executed_tools": [{"name": "send_message", "success": True}] * 5})
            assert spec.when({**payload, "executed_tools": [{"name": "read_file", "success": True}] * 3})
            assert not spec.when({**payload, "executed_tools": [{"name": "read_file", "success": False}]})
            assert not spec.when({**payload, "executed_tools": [{"name": "get_skill", "success": True}]})
            assert not spec.when({**payload, "reason": "interrupted",
                                  "executed_tools": [{"name": "read_file", "success": True}] * 3})
            monkeypatch.setattr("agent.skills.background_review.get_config_int", lambda *args: 0)
            assert spec.when(payload)
        finally:
            reviewer.stop()

    def test_review_counts_feedback_batches_and_resets_only_after_a_write(self) -> None:
        from agent.skills.review_signals import has_review_material

        def op(batch, name="convert", success=True, **kwargs):
            return dict(batch=batch, name=name, success=success, **kwargs)

        assert not has_review_material([op(1)] * 8, 3)
        assert not has_review_material([op(1, success=False), op(1), op(2, success=None, status="unknown")], 3)
        recovered = [op(1, success=False), op(2)]
        assert has_review_material(recovered, 3)
        assert has_review_material([*recovered, op(3, "create_skill", written=False)], 3)
        assert has_review_material([*recovered, op(3, "update_skill", False)], 3)
        saved = [*recovered, op(3, "merge_skills")]
        assert not has_review_material(saved, 3)
        assert not has_review_material([*saved, op(3)], 1)
        assert not has_review_material([*recovered, op(3), op(3, "merge_skills")], 1)
        assert has_review_material([*saved, op(4), op(5), op(6)], 3)

    def test_support_tools_are_recognized_by_registration_not_name(self, monkeypatch) -> None:
        from agent.skills.review_signals import has_review_material
        from core.entity import EntityRegistry

        groups = ["memory", "notes", "graph", "skills", "output", "planning", "thinking", "extension"]
        tools = {f"tool{i}": SimpleNamespace(group=group, meta={}) for i, group in enumerate(groups)}
        monkeypatch.setattr(EntityRegistry, "get", tools.get)
        ops = [dict(name=name, batch=i, success=True) for i, name in enumerate(tools)]
        assert not has_review_material(ops, 2)
        assert has_review_material(ops, 1)
