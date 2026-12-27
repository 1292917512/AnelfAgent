"""上下文快照 section 变更对比与缓存观测区块单元测试。"""

from __future__ import annotations

import json

import pytest

from agent.context.cache_stats import CacheUsageTracker
from agent.context.snapshot import ContextSnapshot
from agent.llm.types import UsageInfo


@pytest.fixture
def snapshot(tmp_path, monkeypatch: pytest.MonkeyPatch) -> ContextSnapshot:
    """独立快照实例（持久化指向临时目录，避免污染仓库 logs/）。"""
    monkeypatch.setattr("agent.context.snapshot._SNAPSHOT_DIR", str(tmp_path))
    return ContextSnapshot()


def _messages(recall_content: str = "召回A") -> list[dict]:
    return [
        {"role": "system", "content": "人设", "_layer": "stable"},
        {"role": "system", "content": "摘要", "_layer": "summary"},
        {"role": "user", "content": "你好", "_layer": "conversation"},
        {"role": "system", "content": recall_content, "_layer": "memory"},
    ]


@pytest.mark.parametrize("tokenizer", [False, True])
async def test_tool_costs_reuse_only_current_registered_definitions(monkeypatch, tokenizer: bool) -> None:
    from collections import OrderedDict
    from copy import deepcopy
    from types import SimpleNamespace

    from agent.context import compressor
    from core.entity import EntityRegistry
    from core.tool_schema import ToolSchemaCache

    cls = compressor.ContextCompressor
    enc = SimpleNamespace(encode_ordinary=list) if tokenizer else None
    monkeypatch.setattr(compressor, "_get_tiktoken_encoding", lambda: enc)
    monkeypatch.setattr(cls, "_token_est_cache", OrderedDict())
    monkeypatch.setattr(cls, "_tool_costs", ToolSchemaCache())
    name = "snapshot_schema_cost"
    assert EntityRegistry.register_tool(name, lambda: "", description="first")
    try:
        tool, = await EntityRegistry.get_active_tool_schema_by_names([name])
        tools = [tool, tool, tool, tool]
        expected = cls.tool_token_costs(deepcopy(tools))
        assert not cls._tool_costs._entries
        assert cls.tool_token_costs(tools) == expected
        assert cls.tool_token_costs(tools) == expected
        assert list(cls._tool_costs._entries) == [id(tool)]
        external = deepcopy(tool)
        assert cls.tool_token_costs([external]) == expected[:1]
        external["function"]["description"] = "longer description" * 20
        assert cls.estimate_tool_tokens([external]) > expected[0]
        assert list(cls._tool_costs._entries) == [id(tool)]
        EntityRegistry.unregister(name)
        assert EntityRegistry.register_tool(name, lambda: "", description="updated" * 20)
        updated, = await EntityRegistry.get_active_tool_schema_by_names([name])
        assert cls.estimate_tool_tokens([updated]) > expected[0]
        assert list(cls._tool_costs._entries) == [id(updated)]
    finally:
        EntityRegistry.unregister(name)


class TestSectionDiff:
    async def test_order_and_layer_removal_are_visible_even_if_remaining_layers_match(
        self, snapshot: ContextSnapshot,
    ) -> None:
        from agent.context.compressor import ContextCompressor

        first, _, second, memory = _messages()
        last = {**second, "content": "later"}
        snapshot.set_continuous(True)
        await snapshot.try_capture([first, second, memory, last], [], "fake")
        await snapshot.try_capture([first, second, last, memory], [], "fake")
        data = snapshot.get()
        assert data and all(not section["changed"] for section in data["sections"])
        assert data["prefix_break"]["index"] == 1
        assert data["prefix_break"]["before_tokens"] == ContextCompressor.estimate_tokens([first, second])
        await snapshot.try_capture([first, second, last], [], "fake")
        data = snapshot.get()
        assert data and data["prefix_break"]["layer"] == "memory"
        assert data["prefix_break"]["before_tokens"] == data["message_tokens"]
        summaries = {item["call_id"]: item for item in snapshot.list_snapshots()}
        assert summaries[data["call_id"]]["prefix_stable"] is False

    async def test_message_fields_change_section_digest_but_internal_tags_do_not(
        self, snapshot: ContextSnapshot,
    ) -> None:
        msg = {"role": "assistant", "content": "", "tool_calls": [{"id": "a", "function": {
            "name": "lookup", "arguments": "{}",
        }}]}
        snapshot.set_continuous(True)
        await snapshot.try_capture([msg], [], "fake")
        await snapshot.try_capture([{**msg, "_source": "diagnostics", "_sensitive_result": True}], [], "fake")
        assert snapshot.get()["sections"][0]["changed"] is False
        msg["tool_calls"][0]["function"]["arguments"] = '{"n":1}'
        await snapshot.try_capture([msg], [], "fake")
        assert snapshot.get()["sections"][0]["changed"] is True
        await snapshot.try_capture([{**msg, "reasoning_content": "hidden-sentinel"}], [], "fake")
        data = snapshot.get()
        assert data and data["sections"][0]["changed"] is True
        assert data["prefix_break"]["before_tokens"] == 0
        assert "hidden-sentinel" not in json.dumps(data)

    async def test_request_estimate_separates_message_and_tool_tokens(
        self, snapshot: ContextSnapshot,
    ) -> None:
        messages = _messages()
        tools = [{
            "type": "function",
            "function": {"name": "recall", "parameters": {"type": "object"}},
        }]
        await snapshot.arm()
        await snapshot.try_capture(messages, tools, "fake")

        data = snapshot.get()
        assert data is not None
        section_tokens = sum(section["estimated_tokens"] for section in data["sections"])
        assert data["message_tokens"] == section_tokens
        assert data["tool_schema_tokens"] > 0
        assert data["estimated_tokens"] == data["message_tokens"] + data["tool_schema_tokens"]
        assert "_message_token_counts" not in json.dumps(data)
        assert sum(item["tokens"] for item in data["tool_costs"]) == data["tool_schema_tokens"]
        assert data["tool_token_delta"] is None
        await snapshot.arm()
        await snapshot.try_capture(messages, [*tools, {"function": {"name": "read_file"}}], "fake")
        second = snapshot.get()
        assert second is not None
        assert [item["name"] for item in second["tool_costs"] if item["added"]] == ["read_file"]
        assert second["tool_token_delta"] == second["tool_schema_tokens"] - data["tool_schema_tokens"]

    async def test_sensitive_results_are_hidden_without_changing_cache_measurements(
        self, snapshot: ContextSnapshot, tmp_path,
    ) -> None:
        messages = [
            {"role": "assistant", "tool_calls": [{"id": "temporary", "function": {
                "name": "absent_tool", "arguments": "{}",
            }}]},
            {"role": "tool", "tool_call_id": "temporary", "content": '{"notes":"temporary-secret-a"}',
             "_sensitive_result": True},
        ]
        await snapshot.arm()
        assert await snapshot.try_capture(messages, [], "fake")
        data = snapshot.get()
        assert data is not None
        section = next(item for item in data["sections"] if item["layer"] == "tool_chain")
        assert section["messages"][-1]["chars"] == len(messages[-1]["content"])
        assert "temporary-secret-a" not in json.dumps(data)
        assert "_sensitive_result" not in json.dumps(data)
        assert "temporary-secret-a" in messages[-1]["content"]
        for path in tmp_path.glob("snapshot_*.json"):
            assert "temporary-secret-a" not in path.read_text(encoding="utf-8")
        messages[-1]["content"] = '{"notes":"temporary-secret-b"}'
        await snapshot.arm()
        await snapshot.try_capture(messages, [], "fake")
        updated = snapshot.get()
        assert updated is not None
        assert next(item for item in updated["sections"] if item["layer"] == "tool_chain")["changed"] is True

        messages.append({
            "role": "user", "_layer": "tool_chain", "_sensitive_result": True,
            "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,temporary-image"}}],
        })
        await snapshot.arm()
        assert await snapshot.try_capture(messages, [], "fake")
        assert "temporary-image" not in json.dumps(snapshot.get())
        assert "temporary-image" in str(messages[-1])
        for path in tmp_path.glob("snapshot_*.json"):
            assert "temporary-image" not in path.read_text(encoding="utf-8")

    async def test_first_capture_no_baseline(self, snapshot: ContextSnapshot) -> None:
        """首次快照无基线：changed 为 None。"""
        await snapshot.arm()
        assert await snapshot.try_capture(_messages(), [], "fake")
        data = snapshot.get()
        assert data is not None
        for section in data["sections"]:
            assert section["changed"] is None
            assert section["hash"]

    async def test_second_capture_marks_changes(self, snapshot: ContextSnapshot) -> None:
        """第二次快照：仅内容变化的 section 标记 changed=True，其余 False。"""
        await snapshot.arm()
        await snapshot.try_capture(_messages(), [], "fake")
        await snapshot.arm()
        await snapshot.try_capture(_messages(recall_content="召回B"), [], "fake")

        data = snapshot.get()
        assert data is not None
        by_layer = {s["layer"]: s for s in data["sections"]}
        assert by_layer["stable"]["changed"] is False
        assert by_layer["summary"]["changed"] is False
        assert by_layer["conversation"]["changed"] is False
        assert by_layer["memory"]["changed"] is True

    async def test_new_layer_labels(self, snapshot: ContextSnapshot) -> None:
        """新增 layer（summary/profile/provider）有中文标签且按固定顺序排列。"""
        msgs = [
            {"role": "system", "content": "人设", "_layer": "stable"},
            {"role": "system", "content": "摘要", "_layer": "summary"},
            {"role": "user", "content": "你好", "_layer": "conversation"},
            {"role": "system", "content": "画像", "_layer": "profile"},
            {"role": "system", "content": "召回", "_layer": "memory"},
        ]
        await snapshot.arm()
        await snapshot.try_capture(msgs, [], "fake")
        data = snapshot.get()
        assert data is not None
        layers = [s["layer"] for s in data["sections"]]
        assert layers == ["stable", "summary", "conversation", "profile", "memory"]
        by_layer = {s["layer"]: s for s in data["sections"]}
        assert "摘要" in by_layer["summary"]["label"]
        assert "画像" in by_layer["profile"]["label"]


class TestCacheBlock:
    async def test_cache_block_present(
        self, snapshot: ContextSnapshot, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """捕获时只有聚合参考，不将其他调用的用量当成本次响应。"""
        tracker = CacheUsageTracker()
        tracker.record(UsageInfo(
            prompt_tokens=1000, completion_tokens=50, total_tokens=1050,
            cache_read_input_tokens=800,
        ))
        # _build_cache_block 内部延迟 import cache_usage_tracker 单例，替换之
        import agent.context.cache_stats as cache_mod
        monkeypatch.setattr(cache_mod, "cache_usage_tracker", tracker)

        await snapshot.arm()
        await snapshot.try_capture(_messages(), [], "fake")
        # 第二次快照（内容不变）→ 全部 section 未变更 → 前缀估算覆盖全部
        await snapshot.arm()
        await snapshot.try_capture(_messages(), [], "fake")

        data = snapshot.get()
        assert data is not None
        cache = data["cache"]
        assert cache["call"] is None
        assert cache["status"] == "pending"
        assert "last_call" not in cache
        assert cache["recent"]["sample_count"] == 1
        # 全部 section 未变更：可复用前缀 = 全部 section tokens 之和
        total = sum(s["estimated_tokens"] for s in data["sections"])
        assert cache["estimated_cacheable_prefix_tokens"] == total

    async def test_prefix_estimation_stops_at_change(
        self, snapshot: ContextSnapshot, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """消息级断链：conversation 第 3 条被原地改写，前缀计入其前 2 条。"""
        import agent.context.cache_stats as cache_mod
        monkeypatch.setattr(cache_mod, "cache_usage_tracker", CacheUsageTracker())

        await snapshot.arm()
        await snapshot.try_capture(_messages(), [], "fake")

        changed = _messages()
        changed[2] = {"role": "user", "content": "新消息", "_layer": "conversation"}
        await snapshot.arm()
        await snapshot.try_capture(changed, [], "fake")

        data = snapshot.get()
        assert data is not None
        by_layer = {s["layer"]: s for s in data["sections"]}
        expected = (
            by_layer["stable"]["estimated_tokens"]
            + by_layer["summary"]["estimated_tokens"]
        )
        assert data["cache"]["estimated_cacheable_prefix_tokens"] == expected
        # 断链点落在 conversation 层首条（该层唯一消息被原地改写）
        assert data["prefix_break"]["layer"] == "conversation"
        assert data["prefix_break"]["index"] == 0

    async def test_append_keeps_stable_prefix(
        self, snapshot: ContextSnapshot, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """追加式增长（工具链/会话常态）：既有消息全稳定，仅新增计入重写区。"""
        import agent.context.cache_stats as cache_mod
        monkeypatch.setattr(cache_mod, "cache_usage_tracker", CacheUsageTracker())

        msgs = [
            {"role": "system", "content": "人设", "_layer": "stable"},
            {"role": "assistant", "content": "调用A", "tool_calls": [{"id": "c1", "function": {"name": "recall"}}], "_layer": "tool_chain"},
            {"role": "tool", "content": "结果A", "tool_call_id": "c1", "_layer": "tool_chain"},
        ]
        await snapshot.arm()
        await snapshot.try_capture(msgs, [], "fake")

        grown = msgs + [
            {"role": "assistant", "content": "调用B", "tool_calls": [{"id": "c2", "function": {"name": "recall"}}], "_layer": "tool_chain"},
            {"role": "tool", "content": "结果B", "tool_call_id": "c2", "_layer": "tool_chain"},
        ]
        await snapshot.arm()
        await snapshot.try_capture(grown, [], "fake")

        data = snapshot.get()
        assert data is not None
        by_layer = {s["layer"]: s for s in data["sections"]}
        # 工具链：前 2 条已缓存、新增 2 条
        assert by_layer["tool_chain"]["stable_count"] == 2
        assert by_layer["tool_chain"]["new_count"] == 2
        # 断链点在工具链第 2 条；此前 stable 层全部可命中
        assert data["prefix_break"]["layer"] == "tool_chain"
        assert data["prefix_break"]["index"] == 2
        assert data["prefix_break"]["before_tokens"] >= by_layer["stable"]["estimated_tokens"]

    async def test_shrunk_chain_breaks_at_layer_tail(
        self, snapshot: ContextSnapshot, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """链收缩（压缩删除尾部）：stable==count 但整层变化，断链点不得穿过。"""
        import agent.context.cache_stats as cache_mod
        monkeypatch.setattr(cache_mod, "cache_usage_tracker", CacheUsageTracker())

        msgs = [
            {"role": "system", "content": "人设", "_layer": "stable"},
            {"role": "assistant", "content": "调用A", "tool_calls": [{"id": "c1", "function": {"name": "recall"}}], "_layer": "tool_chain"},
            {"role": "tool", "content": "结果A", "tool_call_id": "c1", "_layer": "tool_chain"},
            {"role": "tool", "content": "结果B", "tool_call_id": "c2", "_layer": "tool_chain"},
        ]
        await snapshot.arm()
        await snapshot.try_capture(msgs, [], "fake")

        shrunk = msgs[:3]  # 压缩删除最后一条
        await snapshot.arm()
        await snapshot.try_capture(shrunk, [], "fake")

        data = snapshot.get()
        assert data is not None
        by_layer = {s["layer"]: s for s in data["sections"]}
        chain = by_layer["tool_chain"]
        # 既有 2 条全匹配（stable==count），但整层 hash 变化（尾部被删）
        assert chain["stable_count"] == 2
        assert chain["changed"] is True
        # 断链点不得穿过收缩层：停在工具层层末
        assert data["prefix_break"]["layer"] == "tool_chain"
        assert data["prefix_break"]["index"] == 2
        # 前缀估算只计到收缩层为止（不把不存在的下游当命中）
        assert data["cache"]["estimated_cacheable_prefix_tokens"] == (
            by_layer["stable"]["estimated_tokens"] + chain["estimated_tokens"]
        )

    async def test_new_layer_breaks_at_its_head(
        self, snapshot: ContextSnapshot, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """新层首现：断链点在该层第 0 条，而非整份快照"无基线"。"""
        import agent.context.cache_stats as cache_mod
        monkeypatch.setattr(cache_mod, "cache_usage_tracker", CacheUsageTracker())

        base = [
            {"role": "system", "content": "人设", "_layer": "stable"},
            {"role": "user", "content": "你好", "_layer": "conversation"},
        ]
        await snapshot.arm()
        await snapshot.try_capture(base, [], "fake")

        # memory 层首现（召回首次产生）
        grown = base + [{"role": "system", "content": "召回", "_layer": "memory"}]
        await snapshot.arm()
        await snapshot.try_capture(grown, [], "fake")

        data = snapshot.get()
        assert data is not None
        assert data["prefix_break"]["layer"] == "memory"
        assert data["prefix_break"]["index"] == 0
        by_layer = {s["layer"]: s for s in data["sections"]}
        assert data["prefix_break"]["before_tokens"] >= (
            by_layer["stable"]["estimated_tokens"] + by_layer["conversation"]["estimated_tokens"]
        )


class TestContinuousCapture:
    def test_list_records_reads_bounded_tail(self, snapshot: ContextSnapshot, tmp_path) -> None:
        records_path = tmp_path / "records.jsonl"
        records_path.write_text(
            "".join(json.dumps({"index": index}) + "\n" for index in range(600)),
            encoding="utf-8",
        )
        records = snapshot.list_records(3)
        assert [record["index"] for record in records] == [597, 598, 599]

    async def test_out_of_order_responses_keep_exact_call_attribution(self, snapshot, monkeypatch):
        monkeypatch.setattr("agent.context.snapshot.time.time", lambda: 1000.0)
        snapshot.set_continuous(True)
        first = await snapshot.try_capture(_messages(), [], "requested", kind="reply", scope="a")
        second = await snapshot.try_capture(_messages(), [], "other", kind="reflect", scope="b")
        assert first and second and first.filename != second.filename
        assert all(row["cache_hit_rate"] is None for row in snapshot.list_snapshots())
        await snapshot.complete(second, model="other", usage=UsageInfo(prompt_tokens=100, cache_read_input_tokens=10))
        await snapshot.complete(first, model="fallback", usage=UsageInfo(prompt_tokens=20, cache_read_input_tokens=80, prompt_includes_cache=False))
        await snapshot.complete(first, model="wrong", usage=UsageInfo(prompt_tokens=999))
        assert snapshot.get()["call_id"] == second.snapshot["call_id"]
        assert snapshot.get()["model"] == "other"
        rows = {row["scope"]: row for row in snapshot.list_snapshots()}
        assert rows["a"]["cache_hit_rate"] == 0.8
        assert rows["a"]["model"] == "fallback"
        assert rows["b"]["cache_hit_rate"] == 0.1
        saved = snapshot.load_snapshot(first.filename)
        assert saved["cache"]["call"]["total_input_tokens"] == 100
        assert saved["cache"]["call"]["call_id"] == saved["call_id"]
        assert len(snapshot.list_records()) == 2
        assert snapshot.list_records()[-1]["cache"] == saved["cache"]

    @pytest.mark.parametrize("status,usage", [
        ("completed", None), ("failed", None), ("cancelled", None),
        ("completed", UsageInfo(prompt_tokens=100, cache_observable=False)),
    ])
    async def test_unknown_usage_never_displays_zero(self, snapshot, status, usage):
        await snapshot.arm()
        capture = await snapshot.try_capture(_messages(), [], "m")
        await snapshot.complete(capture, model="m", usage=usage, status=status)
        row = snapshot.list_snapshots()[0]
        assert row["cache_status"] == status
        assert row["cache_hit_rate"] is None
        assert row["cache_read_input_tokens"] is None

    @pytest.mark.parametrize("clear_all", [False, True])
    async def test_deleted_capture_not_resurrected(self, snapshot, clear_all):
        snapshot.set_continuous(True)
        capture = await snapshot.try_capture(_messages(), [], "m")
        assert capture
        if clear_all:
            assert snapshot.clear_all_snapshots() == 1
        else:
            assert snapshot.delete_snapshot(capture.filename)
        await snapshot.complete(capture, model="m", usage=UsageInfo(prompt_tokens=10))
        assert snapshot.list_snapshots() == []
        assert snapshot.list_records() == []

    async def test_legacy_usage_is_not_attributed(self, snapshot, tmp_path):
        (tmp_path / "snapshot_old.json").write_text(json.dumps({
            "model": "a", "cache": {"last_call_any": {"model": "b", "cache_hit_rate": 0.9}},
        }), encoding="utf-8")
        row = snapshot.list_snapshots()[0]
        assert row["cache_status"] == "unlinked"
        assert row["cache_hit_rate"] is None

    async def test_continuous_captures_every_call(self, snapshot: ContextSnapshot) -> None:
        """连续模式：无需布防，每次调用都捕获且不解除。"""
        snapshot.set_continuous(True)
        try:
            assert not snapshot.armed
            assert await snapshot.try_capture(_messages(), [], "fake")
            assert await snapshot.try_capture(_messages("召回B"), [], "fake")
            data = snapshot.get()
            assert data is not None
            # 第二次捕获有 diff 基线
            by_layer = {s["layer"]: s for s in data["sections"]}
            assert by_layer["memory"]["changed"] is True
            assert by_layer["stable"]["changed"] is False
        finally:
            snapshot.set_continuous(False)

    async def test_continuous_appends_records(self, snapshot: ContextSnapshot) -> None:
        """连续模式追加紧凑记录到 records.jsonl（外部调试数据流）。"""
        snapshot.set_continuous(True)
        try:
            first = await snapshot.try_capture(_messages(), [], "fake")
            second = await snapshot.try_capture(_messages(), [], "fake")
            assert snapshot.list_records() == []
            await snapshot.complete(first, model="fake")
            await snapshot.complete(second, model="fake")
            records = snapshot.list_records()
            assert len(records) == 2
            rec = records[-1]
            assert rec["model"] == "fake"
            assert rec["file"].startswith("snapshot_")
            assert rec["sections"][0]["layer"] == "stable"
            assert "cache" in rec
            # 记录不含消息正文（紧凑）
            assert "content" not in json.dumps(rec["sections"])
        finally:
            snapshot.set_continuous(False)

    async def test_disabled_zero_capture(self, snapshot: ContextSnapshot) -> None:
        """未布防且未开连续：不捕获（零开销路径）。"""
        assert not await snapshot.try_capture(_messages(), [], "fake")
        assert snapshot.get() is None


class TestPrefixStableCaliber:
    """prefix_stable 判定口径：每轮必变层（tool_chain/provider/exec_context）
    的变更不计入前缀稳定性（否则时间类注入会被误报为前缀断裂）。"""

    def _write_snapshot(self, tmp_path, sections: list) -> None:
        (tmp_path / "snapshot_20260909_000000.json").write_text(
            json.dumps({
                "captured_at": 1.0, "model": "m", "kind": "reply",
                "sections": sections, "cache": {},
            }, ensure_ascii=False),
            encoding="utf-8",
        )

    def test_provider_change_not_counted(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(
            "agent.context.snapshot._SNAPSHOT_DIR", str(tmp_path),
        )
        self._write_snapshot(tmp_path, [
            {"layer": "stable", "changed": False},
            {"layer": "conversation", "changed": False},
            {"layer": "provider", "changed": True},
            {"layer": "tool_chain", "changed": True},
            {"layer": "exec_context", "changed": True},
        ])
        items = ContextSnapshot.list_snapshots()
        assert items[0]["prefix_stable"] is True

    def test_memory_layer_change_marks_drift(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(
            "agent.context.snapshot._SNAPSHOT_DIR", str(tmp_path),
        )
        self._write_snapshot(tmp_path, [
            {"layer": "stable", "changed": False},
            {"layer": "memory", "changed": True},
            {"layer": "provider", "changed": True},
        ])
        items = ContextSnapshot.list_snapshots()
        assert items[0]["prefix_stable"] is False


class TestFamilyIsolation:
    """变更对比基线按 (scope, kind) 前缀族分键。

    回归自 2026-09-16 观测事故：reply 与 reflect（精简 stable、不同 tools
    数组）交替捕获时，全局单份基线把族间差异误标为层漂移——历史列表每行
    都显示"stable 已变更、断裂点在第 0 条"，被误读为最高层前缀天天断裂。
    """

    async def test_cross_kind_no_false_drift(self, snapshot: ContextSnapshot) -> None:
        """reply 与 reflect（stable 内容不同）交替：各自族内内容未变，
        不得把族间差异标为 changed。"""
        reply_msgs = _messages()
        reflect_msgs = [
            {"role": "system", "content": "任务精简人设", "_layer": "stable"},
            {"role": "user", "content": "任务指令", "_layer": "conversation"},
        ]
        await snapshot.arm()
        await snapshot.try_capture(reply_msgs, [], "fake", kind="reply", scope="group_qq:1")
        await snapshot.arm()
        await snapshot.try_capture(reflect_msgs, [], "fake", kind="reflect", scope="reflect:abc")
        await snapshot.arm()
        await snapshot.try_capture(reply_msgs, [], "fake", kind="reply", scope="group_qq:1")

        data = snapshot.get()
        assert data is not None
        by_layer = {s["layer"]: s for s in data["sections"]}
        # 第三次捕获与第一次同为 reply 族且逐字节未变：不得误报漂移
        assert by_layer["stable"]["changed"] is False
        assert by_layer["summary"]["changed"] is False
        assert by_layer["conversation"]["changed"] is False
        assert data["prefix_break"] is None or data["prefix_break"]["layer"] is None

    async def test_cross_scope_no_false_drift(self, snapshot: ContextSnapshot) -> None:
        """同 kind 不同会话（scope）交替：conversation 层的会话差异不算漂移，
        各自族内的 stable 共享层未变不得误报。"""
        msgs_a = _messages()
        msgs_b = [
            {"role": "system", "content": "人设", "_layer": "stable"},
            {"role": "system", "content": "摘要", "_layer": "summary"},
            {"role": "user", "content": "另一个会话", "_layer": "conversation"},
        ]
        await snapshot.arm()
        await snapshot.try_capture(msgs_a, [], "fake", kind="reply", scope="group_qq:1")
        await snapshot.arm()
        await snapshot.try_capture(msgs_b, [], "fake", kind="reply", scope="user_qq:2")
        await snapshot.arm()
        await snapshot.try_capture(msgs_a, [], "fake", kind="reply", scope="group_qq:1")

        data = snapshot.get()
        assert data is not None
        by_layer = {s["layer"]: s for s in data["sections"]}
        assert by_layer["stable"]["changed"] is False
        assert by_layer["conversation"]["changed"] is False

    async def test_real_drift_still_detected_within_family(
            self, snapshot: ContextSnapshot) -> None:
        """族内真实漂移仍被检测：同族 stable 内容变化必须标 changed。"""
        await snapshot.arm()
        await snapshot.try_capture(_messages(), [], "fake", kind="reply", scope="group_qq:1")
        drifted = [
            {"role": "system", "content": "人设被改写", "_layer": "stable"},
            {"role": "system", "content": "摘要", "_layer": "summary"},
            {"role": "user", "content": "你好", "_layer": "conversation"},
        ]
        await snapshot.arm()
        await snapshot.try_capture(drifted, [], "fake", kind="reply", scope="group_qq:1")

        data = snapshot.get()
        assert data is not None
        by_layer = {s["layer"]: s for s in data["sections"]}
        assert by_layer["stable"]["changed"] is True

    async def test_record_carries_scope(self, snapshot: ContextSnapshot) -> None:
        """连续捕获的紧凑记录携带 scope（前缀族取证用）。"""
        snapshot.set_continuous(True)
        capture = await snapshot.try_capture(_messages(), [], "fake", kind="reply", scope="group_qq:1")
        await snapshot.complete(capture, model="fake")
        records = ContextSnapshot.list_records(10)
        assert records and records[-1].get("scope") == "group_qq:1"

    async def test_baseline_families_bounded(self, snapshot: ContextSnapshot) -> None:
        """基线族数量有界：一次性 reflect scope 不无界累积。"""
        from agent.context import snapshot as mod
        for i in range(mod._MAX_DIFF_FAMILIES + 8):
            await snapshot.arm()
            await snapshot.try_capture(
                _messages(), [], "fake", kind="reflect", scope=f"reflect:{i}")
        assert len(snapshot._baselines) == mod._MAX_DIFF_FAMILIES
        assert ("reflect:0", "reflect") not in snapshot._baselines
