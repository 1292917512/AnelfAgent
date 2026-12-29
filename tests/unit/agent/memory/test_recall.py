"""记忆召回单元测试：多窗口召回增强 + tiktoken 精确切块。"""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
import tiktoken

from agent.llm.config import LLMClientConfig
from agent.llm.media_client import MediaClient
from agent.llm.model_api import ModelAPI
from agent.memory import memory_sync
from agent.memory.memory_retriever import MemoryRetriever
from agent.memory.memory_sync import chunk_markdown
from agent.memory.memory_types import MemorySearchResult, MemoryType
from agent.memory.recall_search import rerank_candidates

# ==================================================================
# 多窗口召回增强（memory_retriever）
# ==================================================================

def test_query_budget_preserves_latest_request_instead_of_old_long_message() -> None:
    latest = "现在只查小李最新的项目地址，不是小王的旧地址"
    query = MemoryRetriever._extract_query([
        {"role": "user", "content": "旧项目资料" * 300},
        {"role": "assistant", "content": "下面是旧项目介绍" * 50},
        {"role": "user", "content": latest},
    ], max_chars=120)
    assert len(query) <= 120 and latest in query


def test_long_latest_query_keeps_trailing_constraint() -> None:
    query = MemoryRetriever._extract_query([
        {"role": "user", "content": "请找小李的项目资料：" + "中间背景" * 300 + "只看最新有效地址，排除旧地址"},
    ], max_chars=120)
    assert len(query) <= 120
    assert query.startswith("请找小李的项目资料") and query.endswith("只看最新有效地址，排除旧地址")


def _result(rid: str, score: float, mtype: str = "semantic", ts: float = 0.0) -> MemorySearchResult:
    return MemorySearchResult(
        id=rid, snippet=f"内容{rid}", score=score, memory_type=mtype,
        timestamp=ts,
    )


async def test_rerank_tracks_active_configuration_and_preserves_originals(monkeypatch: pytest.MonkeyPatch) -> None:
    results = [_result("mem:1", 0.7), _result("mem:2", 0.5)]
    manager = MagicMock()
    models = ModelAPI(manager)
    manager.get_all_by_type.return_value = []
    sent: list[httpx.Request] = []
    body = {"results": [{"index": 1, "relevance_score": 0.9}, {"index": 0, "relevance_score": 0.8}]}

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json=body)

    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(MediaClient, "_http_client", lambda self: httpx.AsyncClient(transport=transport))
    now = asyncio.get_running_loop().time
    assert await rerank_candidates(models, "证据", results, 2, deadline=now() + 5) is None
    for name in ("first", "replacement"):
        cfg = LLMClientConfig(name=name, model=f"rank-{name}", base_url=f"https://{name}.test")
        manager.get_all_by_type.return_value = [SimpleNamespace(config=cfg)]
        reordered = await rerank_candidates(models, "证据", results, 2, deadline=now() + 5)
        assert reordered and [item.id for item in reordered] == ["mem:2", "mem:1"]
        assert [item.score for item in reordered] == [0.9, 0.8]
        assert sent[-1].url.host == f"{name}.test"
        assert json.loads(sent[-1].content)["model"] == cfg.model
    assert await rerank_candidates(models, "证据", results, 2, deadline=now()) is None
    assert await rerank_candidates(models, "证据", [results[0]] * 2, 2, deadline=now() + 5) is None
    assert len(sent) == 2
    body["results"] = []
    assert await rerank_candidates(models, "证据", results, 2, deadline=now() + 5) is None
    assert len(sent) == 3
    assert [item.score for item in results] == [0.7, 0.5]


class TestFocusQuery:
    def test_extracts_last_user_message(self) -> None:
        conv = [
            {"role": "user", "content": "今天天气怎么样"},
            {"role": "assistant", "content": "晴天"},
            {"role": "user", "content": "那适合出去玩吗"},
        ]
        assert MemoryRetriever._extract_focus_query(conv) == "那适合出去玩吗"

    def test_keeps_short_dialogue_without_metadata(self) -> None:
        conv = [{"role": "user", "content": "[uid:123] 嗯"}]
        assert MemoryRetriever._extract_focus_query(conv) == "嗯"

    def test_keeps_the_question_at_the_end_of_long_background(self) -> None:
        message = "项目背景。" * 200 + "请核对光谱校准时间。"
        focus = MemoryRetriever._extract_focus_query([{"role": "user", "content": message}], max_chars=80)
        assert len(focus) <= 80 and focus.endswith("请核对光谱校准时间。")

    def test_empty_conversation(self) -> None:
        assert MemoryRetriever._extract_focus_query([]) == ""


class TestMergeResults:
    """多路融合（merge_consensus）：同键取最高分、按分排序截断。"""

    def test_duplicates_in_one_lane_are_not_independent_evidence(self) -> None:
        merged = MemoryRetriever.merge_consensus(
            [[_result("a", 0.6), _result("a", 0.7)], [_result("b", 0.75)]], limit=10,
        )
        assert [(r.id, r.score) for r in merged] == [("b", 0.75), ("a", 0.7)]

    def test_consensus_preserves_source_scores_and_tags(self) -> None:
        first, second = _result("a", 0.7), _result("a", 0.6)
        first.id = second.id = "mem:1"
        first.tags = ["user:qq:123", "topic:检索"]
        for _ in range(2):
            merged = MemoryRetriever.merge_consensus([[first, first], [second]], limit=10)
            assert merged[0].score == 0.77
            assert merged[0].tags == first.tags
            assert [first.score, second.score] == [0.7, 0.6]

    def test_dedupes_by_key_keeps_higher_score(self) -> None:
        primary = [_result("a", 0.5), _result("b", 0.3)]
        secondary = [_result("a", 0.8), _result("c", 0.6)]
        merged = MemoryRetriever.merge_consensus(
            [primary, secondary], limit=10, consensus_lanes=1,
        )
        ids = [r.id for r in merged]
        assert ids == ["a", "c", "b"]
        assert merged[0].score == 0.8

    def test_limit_applied(self) -> None:
        primary = [_result(f"r{i}", 0.1 * i) for i in range(10)]
        merged = MemoryRetriever.merge_consensus([primary], limit=3)
        assert len(merged) == 3

    def test_focus_lane_counts_merge_but_not_consensus(self) -> None:
        """补充 lane（consensus_lanes 之外）参与合并竞争但不计共识加成。"""
        planned = [_result("a", 0.6)]
        focus = [_result("a", 0.7)]
        merged = MemoryRetriever.merge_consensus(
            [planned, focus], limit=10, consensus_lanes=1,
        )
        assert merged[0].score == 0.7  # 取最高分，单计划 lane 命中无共识加成


class TestTemporalBoost:
    def test_episodic_boosted(self) -> None:
        results = [
            _result("e1", 0.5, mtype=MemoryType.EPISODIC.value),
            _result("s1", 0.5, mtype=MemoryType.SEMANTIC.value),
        ]
        boosted = MemoryRetriever._apply_temporal_boost(results)
        episodic = next(r for r in boosted if r.id == "e1")
        semantic = next(r for r in boosted if r.id == "s1")
        assert episodic.score > semantic.score

    def test_recent_memory_boosted(self) -> None:
        now = time.time()
        results = [
            _result("new", 0.5, ts=now - 3600),           # 1 小时前
            _result("old", 0.5, ts=now - 30 * 86400),     # 30 天前
        ]
        boosted = MemoryRetriever._apply_temporal_boost(results)
        recent = next(r for r in boosted if r.id == "new")
        old = next(r for r in boosted if r.id == "old")
        assert recent.score > old.score

    def test_sorted_by_score(self) -> None:
        results = [_result("a", 0.3), _result("b", 0.9)]
        boosted = MemoryRetriever._apply_temporal_boost(results)
        assert boosted[0].score >= boosted[1].score


# ==================================================================
# tiktoken 精确切块：token 上限、重叠保留、超长行、降级路径
# ==================================================================

_enc = tiktoken.get_encoding("cl100k_base")


def _tokens(text: str) -> int:
    return len(_enc.encode(text))


def test_chunks_respect_token_limit_english() -> None:
    content = "\n".join(f"line {i}: " + "word " * 30 for i in range(50))
    chunks = chunk_markdown(content, chunk_tokens=100, overlap_tokens=20)
    assert len(chunks) > 1
    for ch in chunks:
        assert _tokens(ch["text"]) <= 100


def test_chunks_respect_token_limit_chinese() -> None:
    # 中文在 cl100k 下约 1 字 1 token，字符估算会严重超发
    content = "\n".join("这是一段中文测试文本，用于验证切块的准确性。" * 3 for _ in range(40))
    chunks = chunk_markdown(content, chunk_tokens=100, overlap_tokens=20)
    assert len(chunks) > 1
    for ch in chunks:
        assert _tokens(ch["text"]) <= 100


def test_overlap_lines_carried_to_next_chunk() -> None:
    lines = [f"unique-marker-{i} " + "x " * 20 for i in range(30)]
    chunks = chunk_markdown("\n".join(lines), chunk_tokens=80, overlap_tokens=30)
    assert len(chunks) > 1
    for prev, nxt in zip(chunks, chunks[1:], strict=False):
        prev_lines = prev["text"].split("\n")
        nxt_first = nxt["text"].split("\n")[0]
        # 下一块开头来自上一块尾部（重叠保留）
        assert nxt_first in prev_lines
        # 行号区间存在交叠
        assert nxt["start_line"] <= prev["end_line"]


def test_single_line_segments_preserve_every_character_and_original_line() -> None:
    long_line = "word 中文🦊<|endoftext|>" * 180
    for overlap in (0, 8):
        chunks = chunk_markdown(f"short\n{long_line}\ntail", chunk_tokens=64, overlap_tokens=overlap)
        assert all(len(_enc.encode_ordinary(ch["text"])) <= 64 for ch in chunks)
        assert chunks[0]["text"] == "short" and chunks[-1]["text"] == "tail"
        end = 0
        for part in chunks[1:-1]:
            assert part["start_line"] == part["end_line"] == 2
            start = part["column"]
            assert start <= end and long_line.startswith(part["text"], start)
            assert start + len(part["text"]) > end
            end = start + len(part["text"])
        assert end == len(long_line)


def test_empty_and_small_content() -> None:
    # 空内容按既有语义产出单个空 chunk（"".split 为 [""]），由 sync 层决定是否跳过
    chunks = chunk_markdown("")
    assert len(chunks) == 1 and chunks[0]["text"] == ""
    chunks = chunk_markdown("hello world")
    assert len(chunks) == 1
    assert chunks[0]["start_line"] == 1 and chunks[0]["end_line"] == 1
    assert len(chunks[0]["hash"]) == 64


def test_overlap_clamped_below_chunk_size() -> None:
    # overlap >= chunk_tokens 时必须收敛，不得死循环
    content = "\n".join("word " * 10 for _ in range(20))
    chunks = chunk_markdown(content, chunk_tokens=32, overlap_tokens=1000)
    assert len(chunks) >= 1
    for ch in chunks:
        assert _tokens(ch["text"]) <= 32


def test_char_estimation_fallback(monkeypatch) -> None:
    monkeypatch.setattr(memory_sync, "_get_encoder", lambda: None)
    content = "\n".join("abcde " * 5 for _ in range(30))  # 每行 30 字符 ≈ 11 token
    chunks = chunk_markdown(content, chunk_tokens=60, overlap_tokens=12)
    assert len(chunks) > 1
    # 降级路径：1 token ≈ 3 字符
    for ch in chunks:
        assert len(ch["text"]) <= 60 * 3 + 6


# ==================================================================
# 召回归属标注（归属标注 + 块头提示 + 回退路径）
# ==================================================================

class TestAttributionRendering:
    """召回行首归属标注：实体标签 → 称呼[uid:xxx] / [uid:xxx]（与消息标签同构）。"""

    def _retriever(self, store) -> MemoryRetriever:
        from types import SimpleNamespace
        return MemoryRetriever(store, SimpleNamespace(available=False))

    async def test_entity_tag_fallback_shows_uid(self, store) -> None:
        from agent.memory.recall_format import humanize_entity_tags
        display = await humanize_entity_tags(store.graph, ["user:qq:123", "topic:周报"])
        assert display == ["[channel:qq][uid:123]", "周报"]

    async def test_group_tag_shows_group_id(self, store) -> None:
        from agent.memory.recall_format import humanize_entity_tags
        display = await humanize_entity_tags(store.graph, ["group:qq:456"])
        assert display == ["[channel:qq][group_id:456]"]

    async def test_graph_label_prefixed_with_uid(self, store) -> None:
        await store.graph.upsert_node("user:qq:123", label="小李")
        from agent.memory.recall_format import humanize_entity_tags
        display = await humanize_entity_tags(store.graph, ["user:qq:123"])
        assert display == ["[channel:qq][name:小李][uid:123]"]

    async def test_recall_block_carries_attribution_and_guidance(self, store) -> None:
        r = self._retriever(store)
        results = [MemorySearchResult(
            id="mem:1", snippet="喜欢摇滚乐", score=0.9,
            memory_type=MemoryType.SEMANTIC.value,
            tags=["user:qq:123"], timestamp=time.time(),
        )]
        msgs = await r.format_results(results)
        assert len(msgs) == 1
        content = msgs[0]["content"]
        assert "[uid:123]" in content and "喜欢摇滚乐" in content
        # 块头含归属确认提示
        assert "归属标注" in content and "张冠李戴" in content

    async def test_fallback_recent_carries_attribution(self, store) -> None:
        from agent.memory.memory_types import MemoryEntry
        await store.add(MemoryEntry(
            memory_type=MemoryType.SEMANTIC, content="对花生过敏",
            tags=["user:qq:123", "type:fact"],
        ))
        r = self._retriever(store)
        msgs = await r._fallback_recent(3)
        assert len(msgs) == 1
        assert "[uid:123]" in msgs[0]["content"] and "对花生过敏" in msgs[0]["content"]
