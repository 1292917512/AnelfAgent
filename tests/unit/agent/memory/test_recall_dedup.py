"""召回注入跨来源内容去重单元测试（memories 表 vs cognee 图谱重复注入）。"""

from __future__ import annotations

import pytest

from agent.memory.memory_retriever import MemoryRetriever
from agent.memory.memory_types import MemorySearchResult


def _result(rid: str, source: str, snippet: str, score: float = 0.9) -> MemorySearchResult:
    return MemorySearchResult(
        id=rid, snippet=snippet, score=score, source=source,
        memory_type="semantic" if source == "memory" else None,
    )


async def _format(results: list[MemorySearchResult]) -> list[dict]:
    # store/embedder 不参与无标签结果的格式化，传 None 即可
    return await MemoryRetriever(None, None).format_results(results)  # type: ignore[arg-type]


class TestCrossSourceDedup:
    async def test_same_content_deduped(self) -> None:
        """同一内容同时命中 memories 与 cognee：只保留分数最高的一份。"""
        content = "主人喜欢温和耐心的音色，参考腾讯云 p2100862322"
        results = [
            _result("mem:6626", "memory", content, 0.92),
            _result("cognee:abc", "cognee_graph", content, 0.85),
        ]
        msgs = await _format(results)
        assert len(msgs) == 1
        assert "记忆召回" in msgs[0]["content"]

    async def test_whitespace_difference_still_deduped(self) -> None:
        """空白差异（换行/空格）归一化后仍判重。"""
        results = [
            _result("mem:1", "memory", "云鬓花颜金步摇 芙蓉帐暖度春宵", 0.9),
            _result("cognee:x", "cognee_graph", "云鬓花颜金步摇\n芙蓉帐暖度春宵", 0.8),
        ]
        msgs = await _format(results)
        assert len(msgs) == 1
        assert msgs[0]["content"].count("云鬓花颜金步摇") == 1

    async def test_distinct_content_kept(self) -> None:
        """不同内容不去重。"""
        results = [
            _result("mem:1", "memory", "内容甲", 0.9),
            _result("cognee:x", "cognee_graph", "内容乙", 0.8),
        ]
        msgs = await _format(results)
        assert len(msgs) == 1
        assert "内容甲" in msgs[0]["content"] and "内容乙" in msgs[0]["content"]


def test_file_windows_require_equal_lines_and_equal_revision() -> None:
    from agent.memory.file_passages import compact_file_passages
    from agent.memory.memory_utils import FileSignature

    first = _result("a", "file", "海运报价\n四月到港")
    first.path = "uploads/docs/ports.md"
    first.start_line, first.end_line = 31, 32
    first.file_signature = FileSignature(1, 2, 3000, 40, 50)
    second = first.model_copy(update={
        "id": "b", "start_line": 32, "end_line": 33, "snippet": "四月到港\n五月提货", "snippet_span": (5, 7),
    })
    joined, = compact_file_passages([second, first])
    assert (joined.start_line, joined.end_line, joined.snippet) == (31, 33, "海运报价\n四月到港\n五月提货")
    assert joined.snippet_span == (10, 12)
    assert second.snippet == "四月到港\n五月提货"
    for change in ({"snippet": "延期到港\n五月提货"}, {"file_signature": FileSignature(1, 2, 3000, 40, 51)},
                   {"tags": ["topic:其他"]}, {"note_references": (1,)}, {"sensitivity": "private"}):
        other = second.model_copy(update=change)
        assert compact_file_passages([first, other]) == [first, other]
    exact = first.model_copy(update={"snippet": "甲" * 490 + "\n四月到港"})
    combined, = compact_file_passages([exact, second])
    assert len(combined.snippet) == 500
    long = first.model_copy(update={"snippet": "甲" + exact.snippet})
    head, tail = compact_file_passages([long, second])
    assert head == long and tail.snippet == "五月提货" and tail.start_line == tail.end_line == 33


class TestPinnedRecallSplit:
    async def test_mixed_order_and_slots_are_decided_after_verification(self, store) -> None:
        from agent.memory.memory_utils import FileSignature

        removed = _result("file:1", "file", "过时版本")
        removed.path = "uploads/docs/removed.md"
        removed.file_signature = FileSignature(1, 1, 1, 1, 1)
        pin = _result("mem:1", "memory", "规则")
        pin.provenance["pinned"] = True
        hits = [
            pin, removed, _result("file:2", "file", "文件甲"), _result("mem:2", "memory", "中间记忆"),
            _result("cg:2", "cognee_graph", "中间记忆"), _result("file:3", "file", "文件乙"),
            _result("mem:3", "memory", "名额外"),
        ]
        fixed, dynamic = await MemoryRetriever(store, None).format_results(hits, limit=3)
        assert "规则" in fixed["content"]
        content = dynamic["content"]
        assert "名额外" not in content and "过时版本" not in content
        assert content.count("中间记忆") == 1
        assert content.index("文件甲") < content.index("中间记忆") < content.index("文件乙")

    async def test_pinned_and_recall_are_separate_messages(self) -> None:
        """永久记忆与召回/检索必须分消息：合并成一条会让 recollection 的
        startswith 提升把每轮变化的召回内容带进 context 层，击穿缓存前缀。"""
        pinned = _result("mem:1", "memory", "主人教导：称呼铁律", 0.99)
        pinned.provenance = {"pinned": True}
        results = [
            pinned,
            _result("mem:2", "memory", "本轮相关记忆", 0.9),
            _result("file:1", "file", "便签检索结果", 0.8),
        ]
        msgs = await _format(results)
        assert len(msgs) == 2
        permanent, recall = msgs
        assert permanent["content"].startswith("[系统注入·永久记忆]")
        assert "记忆召回" not in permanent["content"]  # 永久块不混入召回内容
        assert "本轮相关记忆" not in permanent["content"]
        assert "记忆召回" in recall["content"]
        assert "知识检索" in recall["content"]

    async def test_pinned_only_single_message(self) -> None:
        pinned = _result("mem:1", "memory", "主人教导", 0.99)
        pinned.provenance = {"pinned": True}
        msgs = await _format([pinned])
        assert len(msgs) == 1
        assert msgs[0]["content"].startswith("[系统注入·永久记忆]")

    async def test_no_debug_noise_injected(self) -> None:
        """注入文本不含 score/来源数据集等调试噪音，保留归因与记录时间。"""
        results = [
            MemorySearchResult(
                id="mem:1", snippet="主人上周搬到了新家", score=0.9,
                source="memory", memory_type="episodic",
                tags=["user:qq:123", "topic:搬家", "type:event", "merged"],
                timestamp=1767225600.0,  # 2026-01-01
            ),
        ]
        msgs = await _format(results)
        content = msgs[0]["content"]
        assert "score=" not in content
        assert "type:event" not in content and "merged" not in content
        assert "搬家" in content  # topic: 标签去前缀保留
        assert "01-01" in content  # 记录时间

    async def test_private_memory_marked(self) -> None:
        """私密记忆注入时带「私事」标注。"""
        results = [
            MemorySearchResult(
                id="mem:2", snippet="小李最近在悄悄准备考试", score=0.9,
                source="memory", memory_type="episodic",
                tags=["topic:考试"], sensitivity="private",
            ),
        ]
        msgs = await _format(results)
        assert "私事" in msgs[0]["content"]


@pytest.mark.parametrize("difference", ["person", "channel", "scope", "date", "privacy", "suffix", "file"])
async def test_distinct_attribution_survives_fusion_render_and_ledger(store, difference: str) -> None:
    from agent.memory.cognee.config import CogneeConfig
    from agent.memory.cognee.fusion import reciprocal_rank_fusion
    from agent.memory.probe import DeepProbeHub
    from agent.memory.provenance import note_origin

    first = _result("mem:1", "memory", "相同前文" * 35 + "现在喜欢辣椒")
    first.tags = ["user:qq:1"]
    first.provenance = note_origin("user_qq:1")
    second = first.model_copy(deep=True, update={"id": "mem:2"})
    if difference == "person":
        second.tags = ["user:qq:2"]
    elif difference == "channel":
        second.tags = ["user:telegram:1"]
    elif difference == "scope":
        second.provenance = note_origin("group_qq:1")
    elif difference == "date":
        second.provenance["activity_date"] = "2026-01-01"
    elif difference == "privacy":
        second.sensitivity = "secret"
    elif difference == "suffix":
        second.snippet = "相同前文" * 35 + "现在不吃辣椒"
    else:
        second.source = "file"
        second.path, second.start_line, second.end_line = "notes/a.md", 1, 3
    fused = reciprocal_rank_fusion([first], [second], config=CogneeConfig(), limit=5)
    assert len(fused) == 2
    assert len(MemoryRetriever.merge_consensus([[first], [second]], limit=5)) == 2
    rendered = await _format([first, second])
    assert sum(m["content"].count("💡") for m in rendered) == 3  # 两条事实 + 图例
    hub = DeepProbeHub()
    state = hub.begin_reply("user_qq:viewer")
    hub.record(state.scope, results=[first])
    deltas = await hub._memory_deltas([second], store, "记忆")
    assert hub.unseen(state.scope, deltas) == deltas
