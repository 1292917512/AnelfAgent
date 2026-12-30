"""recall 工具增强单元测试：source 标志 / filter_tags 硬过滤 / 深浅召回 / merged 排除。

注意：FTS5 unicode61 将连续中文视为单 token，测试内容统一用空格分隔的
锚点关键词（如 "catnote ..."）保证 FTS 可命中。
"""

from __future__ import annotations

import asyncio
import json
from types import ModuleType

import pytest

from agent.memory.memory_store import MemoryStore
from agent.memory.memory_types import MemoryEntry, MemoryType


def _entry(content: str, tags: list[str], importance: float = 0.6) -> MemoryEntry:
    return MemoryEntry(
        memory_type=MemoryType.SEMANTIC, content=content,
        tags=tags, importance=importance,
    )


@pytest.fixture
def bound_store(store: MemoryStore):
    from agent.memory import tools as mem_tools

    mem_tools.memory_tools_port.set(mem_tools.MemoryToolDeps(store, None))
    yield mem_tools
    mem_tools.memory_tools_port.unbind()


class TestManualRecallBudget:
    async def test_slow_supplements_keep_verified_hit_and_cancel_siblings_on_user_stop(
        self, bound_store, store, monkeypatch,
    ):
        from agent.memory import manual_recall
        from core.tool_execution import invoke_with_budget

        mid = await store.add(_entry("anchor 明确的原文", ["topic:search"]))
        started = asyncio.Event()
        released = set()

        def slow(label):
            async def wait(*args, **kwargs):
                try:
                    started.set()
                    await asyncio.Event().wait()
                finally:
                    released.add(label)
            return wait

        monkeypatch.setattr(store, "search_forgotten", slow("archive"))
        monkeypatch.setattr(manual_recall, "resolve_note_links", slow("links"))
        result = json.loads(await invoke_with_budget(
            "recall", bound_store.recall, {"query": "anchor", "depth": "deep"}, is_async=True, timeout=1.5,
        ))
        assert released == {"archive", "links"}
        assert result["results"][0]["memory_id"] == mid
        assert result["retrieval"]["status"] == "partial" and result["retrieval"]["timed_out"]
        assert set(result["retrieval"]["limited_stages"]) == {"归档检索", "便签原文"}
        started.clear()
        released.clear()
        running = asyncio.create_task(bound_store.recall("anchor", depth="deep"))
        await asyncio.wait_for(started.wait(), 3)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        assert "archive" in released

    async def test_revision_failure_never_exposes_unverified_hit(self, bound_store, store, monkeypatch):
        from unittest.mock import AsyncMock

        await store.add(_entry("anchor 旧版本不应泄露", ["topic:search"]))
        monkeypatch.setattr(store, "active_revisions", AsyncMock(side_effect=TimeoutError("driver detail")))
        broken = json.loads(await bound_store.recall("anchor", depth="deep", filter_tags="topic:search"))
        assert broken["count"] == 0 and not broken["related"]
        assert "旧版本" not in str(broken) and "driver detail" not in str(broken)
        assert broken["retrieval"]["status"] == "partial"
        assert broken["retrieval"]["limited_stages"] == ["记忆修订复核"]
        assert "filter_hint" not in broken


class TestRecallSourceMarking:
    async def test_event_index_and_dedup_keep_each_occurrence(self, bound_store, store, monkeypatch):
        import hashlib
        from datetime import datetime
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from agent.memory import auto_capture
        from agent.memory.capture_state import CaptureItem
        from core.config import ConfigManager

        ConfigManager.set("memory_llm_dedup_enabled", False)
        text = "checked the recurring generator alarm"
        tags = "user:webui:7,type:event,topic:alarm"
        pipeline = auto_capture.AutoCapturePipeline(SimpleNamespace(memory_store=store, embedder=None), None)

        async def capture(day, content, sequence):
            quote = f"On {day}, {content}" if day else content
            row = {"role": "user", "id": sequence, "content": f"[uid:7] {quote}",
                   "ts_ns": int(datetime(2024, 3, 1, 12).timestamp()) * 10**9}
            item = CaptureItem(type="event", content=content, topic="alarm", date=day, source_index=0, quote=quote)
            return await pipeline._store_item("user:webui:7", [row], item,
                                              hashlib.sha256(str(sequence).encode()).hexdigest())

        unknown = json.loads(await bound_store.memorize(text, tags=tags))["id"]
        ids = {}
        for n in range(1, 10):
            day = f"2024-02-{n:02}"
            assert await capture(day, text, n) == 1
            page = json.loads(await bound_store.memory_index(activity_from=day))
            ids[day], = (row["id"] for row in page["memories"])
        assert len({unknown, *ids.values()}) == 10
        assert json.loads(await bound_store.memorize(text, tags=tags))["id"] == unknown
        for index, day in enumerate(("2024-02-01", "2024-02-09"), 20):
            assert await capture(day, text, index) == 0
            assert await store.has_capture_origin(hashlib.sha256(str(index).encode()).hexdigest())
        target = await store.get(ids["2024-02-01"])
        for action, day in (("skip", "2024-02-29"), ("update", "")):
            monkeypatch.setattr(auto_capture, "judge_write", AsyncMock(return_value={
                "action": action, "target_id": target.id, "expected_version": target.version, "content": "wrong date",
            }))
            assert await capture(day, f"{text} with extra detail {action}", 30 if day else 31) == 1
        assert (await store.get(target.id)).version == target.version
        assert "activity_date" not in (await store.get(unknown)).metadata
        page = json.loads(await bound_store.memory_index(activity_from="2024-02-01"))
        assert [row["id"] for row in page["memories"]] == [target.id]
        for index, day in enumerate(("2023-02-29", "2024-03-02"), 40):
            assert await capture(day, f"{text} {day}", index) == 1
            assert "activity_date" not in (await store.list_recent(limit=1))[0].metadata

    @pytest.mark.parametrize("action", ["skip", "update"])
    async def test_semantic_verdict_keeps_new_fact_when_target_changes(self, bound_store, store, monkeypatch, action):
        from unittest.mock import AsyncMock

        from agent.memory import dedup

        target_id = await store.add(_entry("target before judgment", ["type:fact"]))
        target = await store.get(target_id)
        writer = MemoryStore(store._db_path)

        async def decide(*args, **kwargs):
            fresh = await writer.get(target_id)
            fresh.content = "edited by another writer"
            assert await writer.update(fresh, expected_version=target.version)
            return {"action": action, "target_id": target_id, "expected_version": target.version,
                    "content": "outdated synthesis"}

        monkeypatch.setattr(dedup, "gather_dedup_candidates", AsyncMock(return_value=[target]))
        monkeypatch.setattr(dedup, "judge_write", decide)
        try:
            result = json.loads(await bound_store.memorize("independent new fact", tags="type:fact"))
            assert result["ok"] and result["verdict"] == "stored" and result["id"] != target_id
            assert (await store.get(result["id"])).content == "independent new fact"
            assert (await store.get(target_id)).content == "edited by another writer"
        finally:
            await writer.close()

    async def test_literal_duplicate_retains_scope_and_stricter_privacy_once(self, bound_store, store):
        from core.conversation_scope import bind_scope, reset_scope

        content = "privacyanchor shared fact"
        for scope, level in (("reflect:de8b4383", "normal"), ("reflect:da09792e", "secret"),
                             ("reflect:da09792e", "normal")):
            token = bind_scope(scope)
            try:
                result = json.loads(await bound_store.memorize(content, tags="type:fact", sensitivity=level))
            finally:
                reset_scope(token)
            if scope == "reflect:de8b4383":
                assert result["verdict"] == "stored" and result["ok"]
                mid = result["id"]
            else:
                assert result["verdict"] == "skipped_duplicate" and result["id"] == mid
        record = await store.get(mid)
        assert record.metadata["sensitivity"] == "secret" and record.version == 2
        assert [origin["scope"] for origin in record.metadata["origins"]] == ["reflect:de8b4383", "reflect:da09792e"]

    async def test_reflection_updates_hub_and_memory_without_losing_origin(self, bound_store, store) -> None:
        from core.conversation_scope import bind_scope, reset_scope

        ids = []
        scopes = ["user_webui:web_user", "reflect:de8b4383", "reflect:a1234567"]
        for index, scope in enumerate(scopes):
            token = bind_scope(scope)
            try:
                if index < 2:
                    result = json.loads(await bound_store.memorize(
                        f"hubanchor 标签索引 {index}", tags="type:permanent,main:hub", importance=1,
                    ))
                else:
                    result = json.loads(await bound_store.update_memory(ids[0], content="hubanchor 整理完成"))
            finally:
                reset_scope(token)
            assert result.get("ok"), result
            ids.append(result["id"])

        assert len(set(ids)) == 1
        entry = await store.get(ids[0])
        assert entry.content == "hubanchor 整理完成"
        assert entry.tags == ["type:permanent", "main:hub"]
        assert entry.importance == 1
        expected = [{"kind": "agent_note", "scope": scope} for scope in scopes]
        assert entry.metadata["origins"] == expected
        detail = json.loads(await bound_store.get_memory(ids[0]))
        assert detail["provenance"]["origins"] == expected
        recalled = json.loads(await bound_store.recall("hubanchor", min_score=0))
        item = next(r for r in recalled["results"] if r["id"] == f"mem:{ids[0]}")
        assert item["provenance"]["origins"] == expected

    @pytest.mark.parametrize("scope", ["_global", "reflect:de8b4383", "reflect:da09792e"])
    async def test_internal_note_creation_keeps_execution_scope(self, bound_store, store, scope) -> None:
        from core.config import ConfigManager
        from core.conversation_scope import bind_scope, reset_scope

        ConfigManager.set("memory_llm_dedup_enabled", False)
        token = bind_scope(scope)
        try:
            saved = json.loads(await bound_store.memorize("noteanchor 整理中发现的事实", tags="topic:整理"))
        finally:
            reset_scope(token)
        assert saved.get("ok"), saved
        entry = await store.get(saved["id"])
        assert entry.tags == ["topic:整理"]
        assert entry.metadata["origins"] == [{"kind": "agent_note", "scope": scope}]

    async def test_duplicate_preserves_only_selected_origin_without_reinforcement(self, store) -> None:
        from agent.memory.provenance import note_origin

        entries = [_entry("喜欢安静的房间", ["user:qq:1"]), _entry("喜欢在房间听音乐", ["user:qq:1"])]
        for entry in entries:
            entry.id = await store.add(entry)
        metadata = note_origin("user_qq:1")
        metadata.update({"activity_date": "2026-10-20", "sensitivity": "private"})
        target = entries[0]
        assert await store.retain_duplicate_origin(target.id, target.version, metadata)
        recorded = await store.get(target.id)
        assert recorded.version == target.version + 1
        assert not await store.retain_duplicate_origin(target.id, target.version, metadata)
        assert await store.retain_duplicate_origin(target.id, recorded.version, metadata)
        assert (await store.get(target.id)).version == recorded.version
        assert recorded.metadata["origins"] == metadata["origins"]
        assert "evidence" not in recorded.metadata
        assert "activity_date" not in recorded.metadata
        assert recorded.metadata["sensitivity"] == "private"
        assert (await store.get(entries[1].id)).metadata == {}

    async def test_tool_write_read_recall_and_archive_keep_origin(self, bound_store, store) -> None:
        from core.config import ConfigManager
        from core.conversation_scope import bind_scope, reset_scope

        ConfigManager.set("memory_llm_dedup_enabled", False)
        token = bind_scope("group_qq:source")
        try:
            saved = json.loads(await bound_store.memorize("originanchor 乙喜欢安静的房间", tags="user:telegram:2",
                                                         sensitivity="private", temporal_scope="state"))
        finally:
            reset_scope(token)
        assert saved["ok"]
        mid = saved["id"]
        detail = json.loads(await bound_store.get_memory(mid))
        origin = detail["provenance"]["origins"][0]
        assert origin == {"kind": "agent_note", "scope": "group_qq:source"}
        assert detail["tags"] == ["user:telegram:2"]
        recalled = json.loads(await bound_store.recall("originanchor", min_score=0))
        item = next(r for r in recalled["results"] if r["id"] == f"mem:{mid}")
        assert item["provenance"]["origins"] == [origin] and item["sensitivity"] == "private"
        await store.archive_memory(mid, reason="test")
        archived = json.loads(await bound_store.get_memory(mid))
        assert archived["provenance"]["origins"] == [origin]
        assert archived["sensitivity"] == "private" and archived["timestamp"] == detail["timestamp"]
        forgotten = json.loads(await bound_store.recall("originanchor", min_score=0))["forgotten"][0]
        assert forgotten["provenance"]["origins"] == [origin]
        assert forgotten["sensitivity"] == "private"

    async def test_same_content_for_different_people_is_not_write_duplicate(self, store) -> None:
        from agent.memory.dedup import gather_dedup_candidates

        first = _entry("sameperson 喜欢安静的房间", ["user:qq:1"])
        mid = await store.add(first)
        first = await store.get(mid)
        assert first is not None
        # 规则判重保持保守：不同人的同句文本不做零成本拦截
        assert await store.has_duplicate_content(first.content, tags=["user:qq:1"])
        assert not await store.has_duplicate_content(first.content, tags=["user:qq:2"])
        # 候选召回不做身份预过滤：跨群/跨人的候选交给判断段结合标签裁决
        candidates = await gather_dedup_candidates(store, None, first.content)
        assert any(c.id == mid for c in candidates)

    async def test_results_carry_source_and_time(self, bound_store, store: MemoryStore) -> None:
        mid = await store.add(_entry("catnote 主人喜欢猫", ["user:1", "topic:猫"]))
        result = json.loads(await bound_store.recall("catnote"))
        assert result["count"] >= 1
        item = result["results"][0]
        assert item["source"] == "memory"
        assert "time" in item  # memory 来源带写入日期
        assert (await store.get(mid)).access_count == 1

    async def test_feedback_failure_keeps_manual_result(self, bound_store, store: MemoryStore, monkeypatch) -> None:
        from unittest.mock import AsyncMock

        mid = await store.add(_entry("记下的航班安排", []))
        monkeypatch.setattr(store, "record_access", AsyncMock(side_effect=TimeoutError))
        result = json.loads(await bound_store.recall("航班安排"))
        assert result["results"][0]["memory_id"] == mid
        assert (await store.get(mid)).access_count == 0

    async def test_depth_field_echoed(self, bound_store, store: MemoryStore) -> None:
        await store.add(_entry("memoryanchor 记忆内容", ["topic:x"]))
        shallow = json.loads(await bound_store.recall("memoryanchor"))
        assert shallow["depth"] == "shallow"
        deep = json.loads(await bound_store.recall("memoryanchor", depth="deep"))
        assert deep["depth"] == "deep"


class TestFilterTags:
    async def test_tag_contract_round_trips_without_stringifying_bad_inputs(
        self, bound_store: ModuleType, store: MemoryStore,
    ) -> None:
        from core.entity import EntityRegistry
        from core.tool_schema import extract_tool_params

        name = "_memory_tag_contract"
        update = bound_store.update_memory
        mid = await store.add(_entry("taganchor", ["topic:one", "project:river"]))
        original = json.loads(await bound_store.get_memory(mid))
        assert EntityRegistry.register_tool(name=name, func=update, params=extract_tool_params(update))

        async def apply(tags: object, version: int) -> dict:
            args = {"memory_id": mid, "tags": tags, "expected_version": version}
            return json.loads(await EntityRegistry.execute_tool(name, json.dumps(args)))

        try:
            saved = await apply([*original["tags"], " topic：two ", "topic:two"], original["version"])
            assert saved["changed"] == ["tags"]
            assert saved["tags"] == ["topic:one", "project:river", "topic:two"]
            assert (await apply(["topic:stale"], original["version"]))["cause"] == "state"
            for empty in (None, [], [" "], "", "，"):
                assert (await apply(empty, saved["version"]))["ok"]
            for invalid in (True, 5, {"tag": "sensitive"}, ["topic:one", 3], [["sensitive"]]):
                error = await apply(invalid, saved["version"])
                assert error["code"] == "TOOL_ARGUMENTS_INVALID"
                assert "sensitive" not in error["error"]
            current = await store.get(mid)
            assert current and current.tags == saved["tags"] and current.version == saved["version"]
            assert (await apply("topic:one，project:river", saved["version"]))["tags"] == original["tags"]
            encoded = json.dumps(["topic:one,two", "project:river"])
            restored = await apply(encoded, 0)
            assert restored["tags"] == ["topic:one,two", "project:river"]
            for malformed in ('["topic:one",', '["private", 4]', '{"tag":"private"}'):
                rejected = await apply(malformed, 0)
                assert rejected["cause"] == "param" and "private" not in rejected["error"]
            current = await store.get(mid)
            assert current and current.version == restored["version"] and current.tags == restored["tags"]
        finally:
            EntityRegistry.unregister(name)

    async def test_tags_flow_from_write_to_policy_and_filters(self, bound_store: ModuleType) -> None:
        from agent.memory.recall_policy import recall_turn
        from core.conversation_scope import current_scope

        saved = json.loads(await bound_store.memorize("taganchor river", tags=["type:fact", "project:river"]))
        assert "project:river" in saved["tags"]
        async with recall_turn(current_scope()):
            policy = json.loads(await bound_store.set_recall_policy("tags", tags=saved["tags"]))
            assert policy["policy"]["tags"] == saved["tags"]
        result = json.loads(await bound_store.recall(
            "taganchor", tags=saved["tags"], filter_tags=["project:river"],
            filter_any=["type:fact", "type:event"], filter_not=["state:old"],
        ))
        assert [row["memory_id"] for row in result["results"]] == [saved["id"]]
        filtered = json.loads(await bound_store.recall("taganchor", filter_tags=json.dumps(saved["tags"])))
        assert [row["memory_id"] for row in filtered["results"]] == [saved["id"]]

    async def test_label_lookup_failure_does_not_remove_explicit_filter(
        self, bound_store, store: MemoryStore, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from unittest.mock import AsyncMock

        await store.add(_entry("anchor 发布", ["project:jade"]))
        await store.add(_entry("anchor 测试", ["project:other"]))
        monkeypatch.setattr(store, "extract_query_mentions", AsyncMock(side_effect=OSError("unavailable")))
        result = json.loads(await bound_store.recall("anchor", filter_tags="project:jade"))
        assert [row["content"] for row in result["results"]] == ["anchor 发布"]
        assert result["retrieval"]["limited_stages"] == ["提及识别"]

    async def test_boolean_hierarchy_filters_and_verifiable_result_contract(self, bound_store, store):
        mid = await store.add(_entry("taganchor " + "事实" * 200, ["project:alpha/backend", "role:owner"]))
        await store.add(_entry("taganchor 旧事实", ["project:alpha/backend", "role:owner", "state:old"]))
        result = json.loads(await bound_store.recall("taganchor", filter_tags="project:alpha/*",
            filter_any="role:owner,role:reviewer", filter_not="state:old"))
        assert result["count"] == 1
        item = result["results"][0]
        assert item["memory_id"] == mid and item["truncated"]
        assert item["evidence_kind"] == "memory"
        assert result["retrieval"]["native"] == "complete"
        assert "retrieval_hint" in result

    @pytest.mark.parametrize("arguments", [{"depth": "unknown"}, {"limit": 0}, {"min_score": 2}])
    async def test_invalid_query_options_are_explicit_errors(self, bound_store, arguments):
        result = json.loads(await bound_store.recall("query", **arguments))
        assert "error" in result and "results" not in result

    async def test_hard_filter_excludes_mismatched(self, bound_store, store: MemoryStore, monkeypatch) -> None:
        from unittest.mock import AsyncMock

        forgotten = AsyncMock(return_value=[])
        monkeypatch.setattr(store, "search_forgotten", forgotten)
        await store.add(_entry("catnote 猫的记忆", ["user:1", "topic:猫"]))
        await store.add(_entry("catnote 另一条猫记忆", ["user:2", "topic:猫"]))
        result = json.loads(await bound_store.recall("catnote", filter_tags="user:1"))
        contents = [r["content"] for r in result["results"]]
        assert any("猫的记忆" in c for c in contents)
        assert not any("另一条" in c for c in contents)
        empty = json.loads(await bound_store.recall("catnote", filter_any="catnote", depth="deep"))
        assert empty["results"] == empty["related"] == []
        assert "filter_any" in empty["filter_hint"]
        assert "filter_hint" not in result
        forgotten.assert_not_awaited()

    async def test_soft_tags_do_not_filter(self, bound_store, store: MemoryStore) -> None:
        await store.add(_entry("catnote 猫的记忆甲", ["user:1", "topic:猫"]))
        await store.add(_entry("catnote 猫的记忆乙", ["user:2", "topic:猫"]))
        result = json.loads(await bound_store.recall("catnote", tags="user:1", limit=10))
        # tags 仅加权不过滤：两条都应在结果中
        assert result["count"] == 2


class TestMergedExclusion:
    async def test_zero_importance_excluded_from_fts(self, store: MemoryStore) -> None:
        await store.add(_entry("uniqueanchor 有效记忆", ["topic:a"]))
        await store.add(_entry("uniqueanchor 已合并记忆", ["topic:b"], importance=0.0))
        results = await store.search_fts("uniqueanchor")
        contents = [e.content for e, _ in results]
        assert any("有效记忆" in c for c in contents)
        assert not any("已合并" in c for c in contents)

    async def test_zero_importance_excluded_from_tag_search(self, store: MemoryStore) -> None:
        await store.add(_entry("有效", ["topic:c"]))
        await store.add(_entry("已合并", ["topic:c"], importance=0.0))
        results = await store.search_by_tags(["topic:c"])
        assert [e.content for e in results] == ["有效"]


class TestForgottenFallback:
    async def test_archived_surfaces_when_main_empty(self, bound_store, store: MemoryStore) -> None:
        mid = await store.add(_entry("goneanchor 消失的记忆", ["topic:gone"]))
        assert await store.archive_memory(mid)

        result = json.loads(await bound_store.recall("goneanchor"))
        assert result["count"] == 0
        assert len(result["forgotten"]) == 1
        item = result["forgotten"][0]
        assert item["kind"] == "archived"
        assert item["id"] == mid
        assert item["restorable"] is True
        assert "消失的记忆" in item["content"]
        assert "forgotten_hint" in result

    async def test_weak_archived_hidden_when_main_has_results(
        self, bound_store, store: MemoryStore,
    ) -> None:
        await store.add(_entry("sharedanchor 活跃的记忆", ["topic:a"]))
        archived_id = await store.add(_entry("sharedanchor 归档的记忆", ["topic:b"]))
        assert await store.archive_memory(archived_id)

        result = json.loads(await bound_store.recall("sharedanchor"))
        assert result["count"] >= 1
        # 主检索有结果时，关键词弱命中（0.35 < 0.5）的归档记忆不浮现
        assert "forgotten" not in result

    async def test_restore_memory_tool(self, bound_store, store: MemoryStore) -> None:
        mid = await store.add(_entry("backanchor 恢复的记忆", ["topic:back"]))
        assert await store.archive_memory(mid)

        result = json.loads(await bound_store.restore_memory(mid))
        assert result["ok"] is True
        restored = await store.get(mid)
        assert restored is not None
        assert restored.content.startswith("backanchor")
        # 恢复后重新参与常规召回
        recalled = json.loads(await bound_store.recall("backanchor"))
        assert recalled["count"] >= 1
        assert "forgotten" not in recalled

    async def test_restore_missing_returns_not_found(self, bound_store) -> None:
        result = json.loads(await bound_store.restore_memory(999999))
        assert result["cause"] == "not_found"
        assert result["retryable"] is False

    async def test_zero_importance_excluded_from_hybrid(self, store: MemoryStore) -> None:
        await store.add(_entry("hybridanchor 混合检索有效", ["topic:d"]))
        await store.add(_entry("hybridanchor 混合检索合并", ["topic:d"], importance=0.0))
        results = await store.search_hybrid("hybridanchor", query_tags=["topic:d"])
        contents = [e.content for e, _ in results]
        assert any("有效" in c for c in contents)
        assert not any("合并" in c for c in contents)


class TestDeepAssociations:
    @pytest.mark.parametrize("retire", ["source", "link"])
    async def test_recheck_after_link_read(self, bound_store, store, monkeypatch, retire):
        linked = await store.add(_entry("已过期的会议地址", []))
        entry = _entry("meetinganchor 会议信息", [])
        entry.metadata["linked_to"] = [linked]
        source = await store.add(entry)
        original = store.get
        reads = []

        async def retire_after_read(mid, **kwargs):
            snapshot = await original(mid, **kwargs)
            reads.append(mid)
            if mid == linked:
                assert await store.delete(source if retire == "source" else linked)
            return snapshot

        monkeypatch.setattr(store, "get", retire_after_read)
        result = json.loads(await bound_store.recall("meetinganchor", limit=1))
        assert reads == [linked] and not result["related"]
        assert "已过期" not in str(result)
        assert [hit["memory_id"] for hit in result["results"]] == ([] if retire == "source" else [source])

    async def test_two_hop_association_chain(self, bound_store, store: MemoryStore) -> None:
        """A -(topic:x)-> B -(topic:y)-> C：深度召回应沿标签关联想出 C。

        标签智能（共现/图谱邻居）扩展种子后，C 可能在一跳即被共现种子命中
        （不带 hop=2 标记）——新契约只断言 C 出现在关联结果中，不断言跳数归属。
        """
        await store.add(_entry("startanchor 起点记忆", ["user:1", "topic:x"]))
        await store.add(_entry("一跳关联", ["topic:x", "topic:y"]))
        await store.add(_entry("二跳关联", ["topic:y"]))

        result = json.loads(await bound_store.recall("startanchor", depth="deep"))
        related = result["related"]
        assert any("二跳关联" in r["content"] for r in related)

    async def test_shallow_association_expands_via_tag_intel(self, bound_store, store: MemoryStore) -> None:
        """浅召回经标签共现扩展种子：topic:y 与 topic:x 共现 → 只带 y 的记忆可被联想。"""
        await store.add(_entry("startanchor 起点记忆", ["user:1", "topic:x"]))
        await store.add(_entry("一跳关联", ["topic:x", "topic:y"]))
        await store.add(_entry("共现关联", ["topic:y"]))

        result = json.loads(await bound_store.recall("startanchor"))
        contents = [r["content"] for r in result["related"]]
        assert any("一跳关联" in c for c in contents)
        assert any("共现关联" in c for c in contents)
