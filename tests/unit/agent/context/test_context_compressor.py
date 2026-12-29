"""上下文压缩管线（agent.context.compressor）单元测试。"""

from __future__ import annotations

from typing import List
from unittest.mock import AsyncMock

from agent.context.compressor import (
    CompressionConfig,
    ContextCompressor,
)
from agent.llm.types import ModelWindow


class _FakeMind:
    """最小 Mind 替身：提供窗口查询与摘要生成。"""

    def __init__(self, context_length: int = 10_000, max_output: int = 0) -> None:
        self._context_length = context_length
        self._max_output = max_output
        self.summarize_text = AsyncMock(return_value="【摘要】早期对话要点")

    def get_model_window(self) -> ModelWindow:
        return ModelWindow(self._context_length, self._max_output, "context" if self._context_length else "unknown")


def _make_messages(n: int, prefix: str = "消息") -> List[dict]:
    return [{"role": "user" if i % 2 == 0 else "assistant", "content": f"{prefix}{i}"} for i in range(n)]


def _compressor(context_length: int = 10_000, max_output: int = 0, **cfg) -> ContextCompressor:
    config = CompressionConfig(enabled=True, **cfg)
    return ContextCompressor(_FakeMind(context_length, max_output), config)


class TestThreshold:
    def test_independent_input_limit_does_not_reserve_output_twice(self) -> None:
        from types import SimpleNamespace
        host = SimpleNamespace(get_model_window=lambda: ModelWindow(100_000, 32_000, "input"))
        assert ContextCompressor(host).input_budget() == 100_000

    def test_threshold_from_window(self) -> None:
        c = _compressor(10_000, threshold_percent=0.75)
        assert c.threshold_tokens() == 7_500

    def test_threshold_deducts_output_budget(self) -> None:
        """输出预留从窗口扣除：128K 窗口 + 32K 输出，阈值按 (128K-32K)×0.75。"""
        c = _compressor(128_000, max_output=32_000, threshold_percent=0.75)
        assert c.threshold_tokens() == int((128_000 - 32_000) * 0.75)

    def test_output_budget_capped_at_quarter_window(self) -> None:
        """输出预留上限为窗口 1/4：超过时按窗口的 3/4 计算。"""
        c = _compressor(10_000, max_output=8_000, threshold_percent=0.8)
        assert c.threshold_tokens() == int((10_000 - 2_500) * 0.8)

    def test_unknown_window_has_local_pressure_budget(self) -> None:
        c = _compressor(0)
        assert 0 < c.threshold_tokens() < c.input_budget()
        assert c.should_compress([], last_input_tokens=150_000)

    def test_estimate_tokens(self) -> None:
        # tiktoken 可用时按真实分词计数（含每条消息结构开销），不可用时 chars/4
        msgs = [{"role": "user", "content": "a" * 400}]
        estimated = ContextCompressor.estimate_tokens(msgs)
        assert 50 <= estimated <= 500, "计数应在合理数量级内"

    def test_estimate_tokens_chinese_not_underestimated(self) -> None:
        """chars/4 对中文严重低估；tiktoken 下 100 字中文应明显超过 25 token。"""
        msgs = [{"role": "user", "content": "你好世界" * 25}]
        assert ContextCompressor.estimate_tokens(msgs) > 50

    def test_estimate_tokens_includes_visible_reasoning_once(self) -> None:
        text = "思考步骤" * 1000
        msg = {"role": "assistant", "content": "答", "reasoning_content": text, "reasoning_details": [{"text": text}],
               "thinking_blocks": [{"type": "thinking", "thinking": text, "signature": "sig"}]}
        with_both = ContextCompressor.estimate_tokens([msg])
        with_one = ContextCompressor.estimate_tokens([
            {key: value for key, value in msg.items() if key != "thinking_blocks"}
        ])
        plain = {"role": "assistant", "content": "答", "reasoning_content": text}
        assert with_both == with_one == ContextCompressor.estimate_tokens([plain])
        assert with_both > 1000

    def test_estimate_tokens_includes_encrypted_reasoning(self) -> None:
        msg = {"role": "assistant", "content": "",
               "responses_output": [{"type": "reasoning", "encrypted_content": "x" * 8000}]}
        assert ContextCompressor.estimate_tokens([msg]) >= 2000

    def test_estimate_tokens_includes_redacted_thinking(self) -> None:
        msg = {"role": "assistant", "content": "",
               "thinking_blocks": [{"type": "redacted_thinking", "data": "x" * 8000}]}
        assert ContextCompressor.estimate_tokens([msg]) >= 2000

    def test_tokenizer_cold_start_retries_on_resource_change(self, monkeypatch, tmp_path) -> None:
        import tiktoken

        from agent.memory import memory_sync
        from core import text_tokens

        ready = tiktoken.get_encoding("cl100k_base")
        monkeypatch.setattr(text_tokens, "_encoding", None)
        monkeypatch.setattr(text_tokens, "_retry_after", 0.0)
        monkeypatch.setattr(text_tokens, "_failed_dir", None)
        monkeypatch.setenv("TIKTOKEN_CACHE_DIR", str(tmp_path))
        assert memory_sync._get_encoder() is None
        assert text_tokens.estimate_text_tokens("字" * 100) == 75
        target = tmp_path / "loaded"
        target.mkdir()
        (target / text_tokens._CL100K_FILE).touch()
        monkeypatch.setenv("TIKTOKEN_CACHE_DIR", str(target))
        assert memory_sync._get_encoder() is ready
        assert text_tokens.estimate_text_tokens("字" * 100) == len(ready.encode_ordinary("字" * 100))

    def test_estimate_tokens_fallback(self, monkeypatch) -> None:
        """无分词器时仍计算消息结构，中文按字节保底。"""
        import agent.context.compressor as cc
        monkeypatch.setattr(cc, "_get_tiktoken_encoding", lambda: None)
        msgs = [{"role": "user", "content": "a" * 400}]
        assert ContextCompressor.estimate_tokens(msgs) == 104
        assert ContextCompressor.estimate_tokens([{"content": "中" * 400}]) == 304

    def test_literal_marker_preserves_message_and_tool_costs(self) -> None:
        import json

        import tiktoken

        enc = tiktoken.get_encoding("cl100k_base")
        texts = ["核对所有来源和执行结果" * 70, "日志含 <|endoftext|> 和 <|fim_prefix|> 原文"]
        messages = [{"role": "user", "content": texts[0]}, {"role": "tool", "content": texts[1]}]
        tools = [{"type": "function", "function": {"name": f"test_{i}", "description": t}} for i, t in enumerate(texts)]
        expected = [len(enc.encode_ordinary(json.dumps(t, ensure_ascii=False, sort_keys=True))) + 3 for t in tools]
        assert ContextCompressor.tool_token_costs(tools) == expected
        assert ContextCompressor.estimate_request_tokens(messages, tools) == (
            sum(len(enc.encode_ordinary(t)) + 4 for t in texts) + sum(expected)
        )

    def test_one_failed_part_is_retried_without_reencoding_other_parts(self, monkeypatch) -> None:
        from collections import OrderedDict
        from types import SimpleNamespace

        import agent.context.compressor as cc

        encoded = []
        def encode(part: str) -> list[str]:
            encoded.append(part)
            if part == "fail" and encoded.count(part) == 1:
                raise ValueError("temporary error")
            return list(part)

        monkeypatch.setattr(cc, "_get_tiktoken_encoding", lambda: SimpleNamespace(encode_ordinary=encode))
        monkeypatch.setattr(ContextCompressor, "_token_est_cache", OrderedDict())
        messages = [{"content": "first"}, {"content": "fail"}, {"content": "last"}]
        assert ContextCompressor.estimate_tokens(messages) == 5 + 1 + 4 + 12
        assert ContextCompressor.estimate_tokens(messages) == 5 + 4 + 4 + 12
        assert encoded == ["first", "fail", "last", "fail"]

    def test_same_prefix_different_sizes_and_media_types_are_independent(self) -> None:
        cost = ContextCompressor._estimate_media_block
        short = "data:image/png;base64," + "A" * 90_000
        large = short + "B" * 1_200_000
        assert cost({"type": "image_url", "image_url": {"url": short}}) == 472
        assert cost({"type": "input_image", "image_url": large}) == 1439
        assert cost({"type": "input_audio", "input_audio": {"data": large}}) == 944
        assert cost({"type": "image", "source": {"data": large, "media_type": "image/png"}}) == 1439
        assert cost({"type": "image_url", "image_url": short}) == 472

    def test_estimate_request_tokens_includes_tool_schemas(self) -> None:
        messages = [{"role": "user", "content": "读取配置"}]
        tools = [{
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "读取指定文件",
                "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
            },
        }]
        message_tokens = ContextCompressor.estimate_tokens(messages)
        tool_tokens = ContextCompressor.estimate_tool_tokens(tools)
        assert tool_tokens > 0
        assert ContextCompressor.estimate_request_tokens(messages, tools) == (
            message_tokens + tool_tokens
        )


class TestShouldCompress:
    def test_disabled(self) -> None:
        c = _compressor(10_000)
        c.config = CompressionConfig(enabled=False)
        assert not c.should_compress(_make_messages(100), last_input_tokens=999_999)

    def test_real_usage_triggers(self) -> None:
        c = _compressor(10_000, threshold_percent=0.75)
        assert c.should_compress([], last_input_tokens=8_000)
        assert not c.should_compress([], last_input_tokens=5_000)

    def test_new_content_exceeds_previous_usage(self) -> None:
        c = _compressor(1_000, threshold_percent=0.75)
        assert c.should_compress(
            [{"role": "user", "content": "新增内容" * 2000}], last_input_tokens=100,
        )

    def test_estimated_fallback(self) -> None:
        c = _compressor(1_000, threshold_percent=0.75)
        big = [{"role": "user", "content": "x" * 8000}]  # tiktoken ~1000 / chars4 2000 tokens
        assert c.should_compress(big)

    def test_manual_request(self) -> None:
        c = _compressor(10_000)
        c.request_manual("scope1")
        assert c.should_compress([], scope="scope1")
        assert not c.should_compress([], scope="scope2")


class TestCompressMessages:
    async def test_compress_middle(self) -> None:
        c = _compressor(10_000, protect_first_n=2, protect_last_n=3)
        base = [{"role": "system", "content": "系统提示"}] + [
            {"role": "user" if i % 2 == 0 else "assistant", "content": f"历史{i} " + "内容" * 200}
            for i in range(10)
        ]
        chain = [
            {"role": "user" if i % 2 == 0 else "assistant", "content": f"工具链{i} " + "数据" * 200}
            for i in range(6)
        ]

        new_base, new_chain = await c.compress_messages(base, chain, scope="s")

        # 头部 system 保留
        assert new_base[0]["content"] == "系统提示"
        # 保首轮 2 条
        assert new_base[1]["content"].startswith("历史0")
        # 压缩反馈注入
        feedback = [m for m in new_base if "上下文压缩" in str(m.get("content", ""))]
        assert feedback and "【摘要】" in feedback[0]["content"]
        # 保尾轮
        assert len(new_chain) <= 3 + 6 - 3  # 尾部来自 compressible 末尾
        # 指标记录
        assert c.metrics.total_compressions == 1
        assert c.metrics.last_after_tokens < c.metrics.last_before_tokens

    async def test_manual_request_consumed(self) -> None:
        c = _compressor(10_000)
        c.request_manual("s")
        base = [{"role": "system", "content": "sys"}] + _make_messages(12)
        await c.compress_messages(base, [], scope="s")
        assert not c.should_compress([], scope="s")

    async def test_too_few_messages_skipped(self) -> None:
        c = _compressor(10_000)
        base = [{"role": "system", "content": "sys"}] + _make_messages(3)
        new_base, new_chain = await c.compress_messages(base, [], scope="s")
        assert new_base == base and new_chain == []
        assert c.metrics.total_compressions == 0

    async def test_orphan_tool_messages_removed(self) -> None:
        c = _compressor(10_000, protect_first_n=1, protect_last_n=3)
        base = [{"role": "system", "content": "sys"}] + _make_messages(8)
        chain = [
            {"role": "tool", "tool_call_id": "x", "content": "孤儿结果"},
            {"role": "assistant", "content": "最近回复"},
            {"role": "user", "content": "最新消息"},
        ]
        _, new_chain = await c.compress_messages(base, chain, scope="s")
        assert new_chain[0]["role"] != "tool"

    async def test_fallback_summary_on_llm_failure(self) -> None:
        mind = _FakeMind(10_000)
        mind.summarize_text = AsyncMock(side_effect=RuntimeError("LLM 不可用"))
        c = ContextCompressor(mind, CompressionConfig(enabled=True, protect_first_n=1, protect_last_n=2))
        base = [{"role": "system", "content": "sys"}] + _make_messages(10)
        new_base, _ = await c.compress_messages(base, [], scope="s")
        feedback = [m for m in new_base if "上下文压缩" in str(m.get("content", ""))]
        assert feedback, "摘要失败时应回退确定性摘要"
        assert c.metrics.failures == 1


class TestUserMessagePreservation:
    """用户原话保护：中间段真 user 消息原文保留，仅执行块进摘要（参考 Mini-Agent）。

    真用户消息 = 渠道到达、content 前缀带元数据标签（[time:…][uid:…] 等）；
    机器生成的 user 角色消息（proactive 指令/prefill 修复的独白）随摘要压缩。
    """

    @staticmethod
    def _user(text: str) -> dict:
        """模拟真实入库的用户消息（到达标签前缀 + 正文）。"""
        return {"role": "user", "content": f"[time:2026年07月21日23时][uid:10001] {text}"}

    async def test_user_messages_preserved_verbatim(self) -> None:
        mind = _FakeMind(10_000)
        c = ContextCompressor(mind, CompressionConfig(
            enabled=True, protect_first_n=1, protect_last_n=2, min_compressible=4,
        ))
        base = [{"role": "system", "content": "sys"}]
        genuine = self._user("我喜欢在周五晚上看电影，记住哦")
        compressible = [
            self._user("首轮问题"),
            {"role": "assistant", "content": "首轮回答 " + "内容" * 100},
            genuine,
            {"role": "assistant", "content": "好的已记住 " + "内容" * 100},
            self._user("最近问题"),
            {"role": "assistant", "content": "最近回答"},
        ]
        new_base, _ = await c.compress_messages(base, compressible, scope="s")
        # 中间段用户原话完整保留在 new_base 中
        assert any(m.get("content") == genuine["content"] for m in new_base)
        # 摘要 prompt 不再包含用户原话（仅执行块进摘要）
        prompt = mind.summarize_text.call_args[0][0]
        conversation_part = prompt.split("[待压缩对话]")[-1]
        assert "我喜欢在周五晚上看电影" not in conversation_part
        # 压缩反馈提示用户原话已保留
        feedback = [m for m in new_base if "上下文压缩" in str(m.get("content", ""))]
        assert feedback and "完整保留" in feedback[0]["content"]

    async def test_machine_user_messages_compressed(self) -> None:
        """机器生成的 user 角色消息（无到达标签）不属于用户原话，随摘要正常压缩。"""
        mind = _FakeMind(10_000)
        c = ContextCompressor(mind, CompressionConfig(
            enabled=True, protect_first_n=1, protect_last_n=2, min_compressible=4,
        ))
        base = [{"role": "system", "content": "sys"}]
        proactive = {"role": "user", "content": "你要主动联系 user_1。原因：主动关心。请自然地说话。"}
        compressible = [
            self._user("首轮问题"),
            {"role": "assistant", "content": "首轮回答 " + "内容" * 100},
            proactive,
            {"role": "assistant", "content": "执行过程 " + "内容" * 100},
            self._user("最近问题"),
            {"role": "assistant", "content": "最近回答"},
        ]
        new_base, _ = await c.compress_messages(base, compressible, scope="s")
        # proactive 指令不被原文保留
        assert not any(m.get("content") == proactive["content"] for m in new_base)
        # 而是进入摘要输入
        prompt = mind.summarize_text.call_args[0][0]
        assert "你要主动联系" in prompt

    async def test_prefill_fixed_monologue_compressed(self) -> None:
        """prefill 修复被改写为 user 的 assistant 独白（无到达标签）随摘要压缩。"""
        mind = _FakeMind(10_000)
        c = ContextCompressor(mind, CompressionConfig(
            enabled=True, protect_first_n=1, protect_last_n=2, min_compressible=4,
        ))
        base = [{"role": "system", "content": "sys"}]
        monologue = {"role": "user", "content": "[内心独白] 我应该先查一下资料再回复"}
        compressible = [
            self._user("首轮问题"),
            {"role": "assistant", "content": "首轮回答 " + "内容" * 100},
            monologue,
            {"role": "assistant", "content": "执行过程 " + "内容" * 100},
            self._user("最近问题"),
            {"role": "assistant", "content": "最近回答"},
        ]
        new_base, _ = await c.compress_messages(base, compressible, scope="s")
        assert not any(m.get("content") == monologue["content"] for m in new_base)
        prompt = mind.summarize_text.call_args[0][0]
        assert "内心独白" in prompt

    async def test_user_max_chars_truncation(self) -> None:
        """超长用户消息截断兜底，防超大粘贴常驻上下文。"""
        mind = _FakeMind(10_000)
        c = ContextCompressor(mind, CompressionConfig(
            enabled=True, protect_first_n=1, protect_last_n=2,
            min_compressible=4, user_max_chars=80,
        ))
        base = [{"role": "system", "content": "sys"}]
        compressible = [
            self._user("首轮"),
            {"role": "assistant", "content": "回答 " + "内容" * 100},
            {**self._user("粘贴" * 100 + "最终要求，先不要发布"), "_source": {"origin": "conversation", "id": 42}},
            {"role": "assistant", "content": "回答2 " + "内容" * 100},
            self._user("最近"),
            {"role": "assistant", "content": "回答3"},
        ]
        new_base, _ = await c.compress_messages(base, compressible, scope="s")
        preserved = [m for m in new_base if m.get("role") == "user" and "已截断" in str(m.get("content", ""))]
        excerpt = preserved[0]["content"]
        assert "row_id=42" in excerpt and excerpt.endswith("最终要求，先不要发布") and len(excerpt) < 150
        assert all("完整保留" not in m["content"] for m in new_base)
        original = {**compressible[2], "_source": {"origin": "conversation", "id": 42, "pending": True}}
        assert c._extract_user_messages([original])[0] == [original]

    async def test_disabled_falls_back_to_summary(self) -> None:
        """keep_user_messages=False 时退回旧行为：user 消息一并进摘要。"""
        mind = _FakeMind(10_000)
        c = ContextCompressor(mind, CompressionConfig(
            enabled=True, protect_first_n=1, protect_last_n=2,
            min_compressible=4, keep_user_messages=False,
        ))
        base = [{"role": "system", "content": "sys"}]
        genuine = self._user("中期追问的细节")
        compressible = [
            self._user("首轮"),
            {"role": "assistant", "content": "回答 " + "内容" * 100},
            genuine,
            {"role": "assistant", "content": "回答2 " + "内容" * 100},
            self._user("最近"),
            {"role": "assistant", "content": "回答3"},
        ]
        new_base, _ = await c.compress_messages(base, compressible, scope="s")
        assert not any(m.get("content") == genuine["content"] for m in new_base)
        prompt = mind.summarize_text.call_args[0][0]
        assert "中期追问的细节" in prompt

    async def test_only_user_messages_no_summary_call(self) -> None:
        """中间段只剩用户原话时无需摘要（原文保留即无损），不调用 LLM。"""
        mind = _FakeMind(10_000)
        c = ContextCompressor(mind, CompressionConfig(
            enabled=True, protect_first_n=1, protect_last_n=1, min_compressible=3,
        ))
        base = [
            {"role": "system", "content": "sys"},
            self._user("首条"),
            self._user("中期原话一"),
            self._user("中期原话二"),
            {"role": "assistant", "content": "尾部回答"},
        ]
        new_base, _ = await c.compress_messages(base, [], scope="s")
        mind.summarize_text.assert_not_called()
        assert any("中期原话一" in str(m.get("content", "")) for m in new_base)
        assert any("中期原话二" in str(m.get("content", "")) for m in new_base)


class TestIterativeSummary:
    """迭代压缩：前次摘要作为输入更新，而非混在对话里被二次摘要。"""

    async def test_previous_summary_iterated_not_re_summarized(self) -> None:
        mind = _FakeMind(10_000)
        c = ContextCompressor(mind, CompressionConfig(enabled=True, protect_first_n=1, protect_last_n=2))
        base1 = [{"role": "system", "content": "sys"}] + _make_messages(12, "第一轮")
        new_base, _ = await c.compress_messages(base1, [], scope="s")
        feedback = [m for m in new_base if str(m.get("content", "")).startswith("[上下文压缩]")]
        assert feedback

        # 第二轮：前次反馈消息 + 更多新消息
        base2 = [{"role": "system", "content": "sys"}] + new_base[1:] + _make_messages(12, "第二轮")
        await c.compress_messages(base2, [], scope="s")

        prompt = mind.summarize_text.call_args_list[-1].args[0]
        # 前次摘要以迭代块形式传入
        assert "前次摘要" in prompt
        assert "【摘要】早期对话要点" in prompt
        # 前次反馈消息不再作为普通对话进入待压缩片段
        conversation_part = prompt.split("[待压缩对话]")[-1]
        assert "上下文压缩" not in conversation_part

    async def test_previous_summary_reused_without_fresh(self) -> None:
        """中间段只剩前次摘要时：直接沿用，不再调用 LLM。"""
        mind = _FakeMind(10_000)
        c = ContextCompressor(mind, CompressionConfig(
            enabled=True, protect_first_n=1, protect_last_n=2, min_compressible=4,
        ))
        previous_feedback = {
            "role": "system",
            "content": "[上下文压缩] 为节省上下文空间，之前 8 条对话已压缩为以下摘要。"
                       "其中包含未完成任务与关键信息，请基于摘要继续：\n【摘要】既有要点",
        }
        base = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "首条"},
            previous_feedback,
            {"role": "user", "content": "尾一"},
            {"role": "assistant", "content": "尾二"},
        ]
        new_base, _ = await c.compress_messages(base, [], scope="s")
        mind.summarize_text.assert_not_called()
        feedback = [m for m in new_base if "上下文压缩" in str(m.get("content", ""))]
        assert feedback and "【摘要】既有要点" in feedback[0]["content"]


class TestToolResultFolding:
    """工具结果规则折叠（摘要输入 + 尾部常驻）。"""

    def test_render_folds_tool_results(self) -> None:
        msgs = [
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "t1", "function": {"name": "web_search", "arguments": "{}"}},
            ]},
            {"role": "tool", "tool_call_id": "t1", "content": "很长的搜索结果" * 50},
        ]
        text = ContextCompressor._render_for_summary(msgs)
        assert "[工具结果] web_search:" in text
        assert "原文" in text
        assert len(text) < 500

    def test_render_preserves_error_reason(self) -> None:
        import json
        msgs = [{"role": "tool", "tool_call_id": "t1", "content": json.dumps({"error": "连接超时"})}]
        text = ContextCompressor._render_for_summary(msgs)
        assert "执行失败" in text and "连接超时" in text

    def test_render_dedupes_identical_results(self) -> None:
        msgs = [
            {"role": "tool", "tool_call_id": "t1", "content": "相同结果"},
            {"role": "tool", "tool_call_id": "t2", "content": "相同结果"},
        ]
        text = ContextCompressor._render_for_summary(msgs)
        assert "与上文重复" in text

    async def test_tail_folding_keeps_recent_full(self) -> None:
        c = _compressor(10_000, protect_first_n=1, protect_last_n=8, tool_result_fold_keep=2)
        base = [{"role": "system", "content": "sys"}] + _make_messages(10)
        chain: List[dict] = []
        for i in range(6):
            chain.append({"role": "assistant", "content": "", "tool_calls": [
                {"id": f"t{i}", "function": {"name": "web_search", "arguments": "{}"}},
            ]})
            chain.append({"role": "tool", "tool_call_id": f"t{i}", "content": f"结果{i}-" + "数据" * 100})

        _, new_chain = await c.compress_messages(base, chain, scope="s")
        tool_msgs = [m for m in new_chain if m.get("role") == "tool"]
        assert len(tool_msgs) == 4
        # 较早的 2 条被折叠为单行摘要，最新 2 条保留完整原文
        assert tool_msgs[0]["content"].startswith("[工具结果]")
        assert tool_msgs[1]["content"].startswith("[工具结果]")
        assert tool_msgs[-1]["content"] == "结果5-" + "数据" * 100
        assert tool_msgs[-2]["content"] == "结果4-" + "数据" * 100


class TestFocusTopic:
    async def test_focus_directive_in_summary_prompt(self) -> None:
        """手动压缩带焦点时，摘要 prompt 包含焦点指令。"""
        mind = _FakeMind(10_000)
        c = ContextCompressor(mind, CompressionConfig(enabled=True, protect_first_n=1, protect_last_n=2))
        c.request_manual("s", focus_topic="发布计划")
        base = [{"role": "system", "content": "sys"}] + _make_messages(12)
        await c.compress_messages(base, [], scope="s")
        prompt = mind.summarize_text.call_args[0][0]
        assert "发布计划" in prompt
        assert "压缩焦点" in prompt

    async def test_no_focus_no_directive(self) -> None:
        mind = _FakeMind(10_000)
        c = ContextCompressor(mind, CompressionConfig(enabled=True, protect_first_n=1, protect_last_n=2))
        base = [{"role": "system", "content": "sys"}] + _make_messages(12)
        await c.compress_messages(base, [], scope="s")
        prompt = mind.summarize_text.call_args[0][0]
        assert "压缩焦点" not in prompt

    async def test_manual_focus_consumed_once(self) -> None:
        """焦点随手动请求消费一次，后续自动压缩不带焦点。"""
        mind = _FakeMind(10_000)
        c = ContextCompressor(mind, CompressionConfig(enabled=True, protect_first_n=1, protect_last_n=2))
        c.request_manual("s", focus_topic="预算")
        base = [{"role": "system", "content": "sys"}] + _make_messages(12)
        await c.compress_messages(base, [], scope="s")
        await c.compress_messages(base, [], scope="s")
        assert "预算" not in mind.summarize_text.call_args[0][0]

    def test_explicit_focus_param(self) -> None:
        """focus_topic 也可作为参数直接传入（非手动请求路径）。"""
        c = _compressor(10_000)
        c.request_manual("s")  # 无焦点手动请求
        assert c.pop_manual_focus("s") == ""
        assert c.pop_manual_focus("s") is None  # 已消费


class TestScopeLock:
    async def test_same_scope_serialized(self) -> None:
        """同一 scope 的压缩经锁串行，锁对象按 scope 独立。"""
        c = _compressor(10_000)
        lock_a1 = c.scope_lock("a")
        lock_a2 = c.scope_lock("a")
        lock_b = c.scope_lock("b")
        assert lock_a1 is lock_a2, "同 scope 应返回同一把锁"
        assert lock_a1 is not lock_b, "不同 scope 锁应独立"

    async def test_lock_actually_excludes(self) -> None:
        import asyncio
        c = _compressor(10_000)
        lock = c.scope_lock("x")
        order: list[str] = []

        async def worker(tag: str) -> None:
            async with lock:
                order.append(f"{tag}-in")
                await asyncio.sleep(0.01)
                order.append(f"{tag}-out")

        await asyncio.gather(worker("1"), worker("2"))
        # 串行：一个完整进出后另一个才进入
        assert order in (
            ["1-in", "1-out", "2-in", "2-out"],
            ["2-in", "2-out", "1-in", "1-out"],
        )


class TestHeadOrphanRepair:
    async def test_dangling_tool_calls_repaired(self) -> None:
        """head 末尾 assistant 的 tool_calls 结果若落入 middle，
        压缩后序列不得残留悬空调用。"""
        mind = _FakeMind(10_000)
        c = ContextCompressor(mind, CompressionConfig(
            enabled=True, protect_first_n=2, protect_last_n=2, min_compressible=4,
        ))
        base = [{"role": "system", "content": "sys"}]
        compressible = [
            {"role": "user", "content": "早期问题"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "call_1", "function": {"name": "web_search", "arguments": "{}"}},
            ]},
            {"role": "tool", "tool_call_id": "call_1", "content": "搜索结果"},
            {"role": "assistant", "content": "搜索后的回答"},
            {"role": "user", "content": "中期追问"},
            {"role": "assistant", "content": "中期回答"},
            {"role": "user", "content": "最近问题"},
            {"role": "assistant", "content": "最近回答"},
        ]
        new_base, new_chain = await c.compress_messages(base, compressible, scope="s")
        seq = new_base + new_chain
        for i, msg in enumerate(seq):
            if msg.get("tool_calls"):
                # 该 assistant 之后必须紧跟 tool 结果，不得悬空
                assert i + 1 < len(seq) and seq[i + 1].get("role") == "tool", \
                    f"发现悬空 tool_calls: index={i}"

    def test_repair_moves_matching_tool_into_head(self) -> None:
        """middle 开头恰为对应 tool 结果时并入 head。"""
        head = [
            {"role": "user", "content": "q"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}]},
        ]
        middle = [
            {"role": "tool", "tool_call_id": "c1", "content": "r"},
            {"role": "assistant", "content": "a"},
        ]
        new_head, new_middle = ContextCompressor._repair_head_orphans(head, middle)
        assert len(new_head) == 3 and new_head[-1]["role"] == "tool"
        assert len(new_middle) == 1

    def test_repair_demotes_unmatched_assistant(self) -> None:
        """tool 结果不在 middle 开头时，悬空 assistant 下放进 middle。"""
        head = [
            {"role": "user", "content": "q"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}]},
        ]
        middle = [{"role": "assistant", "content": "其他内容"}]
        new_head, new_middle = ContextCompressor._repair_head_orphans(head, middle)
        assert not new_head[-1].get("tool_calls")
        assert new_middle[0].get("tool_calls"), "被下放的 assistant 应在 middle 开头"

    def test_repair_moves_all_parallel_results(self) -> None:
        """并行工具组（多 tool_calls）边界切在组内：全部结果并入 head，不只一条。"""
        head = [
            {"role": "user", "content": "q"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}, {"id": "c2"}]},
        ]
        middle = [
            {"role": "tool", "tool_call_id": "c1", "content": "r1"},
            {"role": "tool", "tool_call_id": "c2", "content": "r2"},
            {"role": "assistant", "content": "a"},
        ]
        new_head, new_middle = ContextCompressor._repair_head_orphans(head, middle)
        assert len(new_head) == 4, "assistant + 两条 tool 结果都应保留在 head"
        assert [m.get("tool_call_id") for m in new_head[2:]] == ["c1", "c2"]
        assert len(new_middle) == 1

    def test_repair_boundary_inside_result_sequence(self) -> None:
        """边界切在结果序列中间（head 尾部已是部分 tool 结果）：
        middle 开头的剩余结果并入 head 补齐整组。"""
        head = [
            {"role": "user", "content": "q"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}, {"id": "c2"}]},
            {"role": "tool", "tool_call_id": "c1", "content": "r1"},
        ]
        middle = [
            {"role": "tool", "tool_call_id": "c2", "content": "r2"},
            {"role": "assistant", "content": "a"},
        ]
        new_head, new_middle = ContextCompressor._repair_head_orphans(head, middle)
        assert len(new_head) == 4
        assert new_head[-1].get("tool_call_id") == "c2"
        assert len(new_middle) == 1

    def test_repair_demotes_unrepairable_group_keeps_order(self) -> None:
        """结果完全缺失时整组下放 middle，且全局消息顺序不变。"""
        head = [
            {"role": "user", "content": "q0"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}, {"id": "c2"}]},
            {"role": "tool", "tool_call_id": "c1", "content": "r1"},
        ]
        middle = [{"role": "user", "content": "q1"}]
        new_head, new_middle = ContextCompressor._repair_head_orphans(head, middle)
        assert len(new_head) == 1
        # 下放保持原顺序：assistant → tool(c1) → 原 middle
        assert [m["role"] for m in new_middle] == ["assistant", "tool", "user"]

    def test_find_incomplete_group(self) -> None:
        """配对断言辅助：完整序列返回 None，残缺返回缺失的 call id。"""
        complete = [
            {"role": "assistant", "tool_calls": [{"id": "c1"}]},
            {"role": "tool", "tool_call_id": "c1", "content": "r"},
        ]
        assert ContextCompressor._find_incomplete_group(complete) is None
        broken = [
            {"role": "assistant", "tool_calls": [{"id": "c1"}, {"id": "c2"}]},
            {"role": "tool", "tool_call_id": "c1", "content": "r"},
        ]
        assert ContextCompressor._find_incomplete_group(broken) == "c2"



class TestPrefixReuseSummary:
    """前缀复用摘要：压缩摘要调用复用主对话 system+tools+消息前缀命中 KV 缓存。

    对齐 dsh compaction-basic/summarizer 设计——摘要指令作为末条 user 消息
    追加在主对话前缀之后，使辅助调用成为上一次真实请求的字节级前缀扩展。
    """

    class _InvokeMind(_FakeMind):
        """带 invoke 的 Mind 替身，记录调用参数。"""

        def __init__(self, context_length: int = 10_000, content: str = "【前缀摘要】要点") -> None:
            super().__init__(context_length)
            self._content = content
            self.invoke_calls: list = []

        async def invoke(self, messages, tools, anything=None, **kwargs):
            self.invoke_calls.append({"messages": messages, "tools": tools, "kwargs": kwargs})
            from types import SimpleNamespace
            return SimpleNamespace(content=self._content)

    def _compressor(self, mind, **cfg) -> ContextCompressor:
        return ContextCompressor(mind, CompressionConfig(
            enabled=True, protect_first_n=1, protect_last_n=2, min_compressible=4, **cfg,
        ))

    async def test_prefix_reuse_invokes_unified(self) -> None:
        mind = self._InvokeMind()
        c = self._compressor(mind)
        base = [{"role": "system", "content": "sys"}] + _make_messages(10)
        tools = [{"type": "function", "function": {"name": "t1"}}]
        new_base, _ = await c.compress_messages(base, [], scope="s", tools=tools)
        # 前缀复用路径被使用
        assert len(mind.invoke_calls) == 1
        assert len(mind.summarize_text.call_args_list) == 0
        # 摘要文本注入反馈
        feedback = [m for m in new_base if "上下文压缩" in str(m.get("content", ""))]
        assert feedback and "【前缀摘要】" in feedback[0]["content"]

    async def test_prefix_is_bytewise_prefix_of_base(self) -> None:
        mind = self._InvokeMind()
        c = self._compressor(mind)
        base = [{"role": "system", "content": "sys"}] + _make_messages(10)
        tools = [{"type": "function", "function": {"name": "t1"}}]
        await c.compress_messages(base, [], scope="s", tools=tools)
        sent = mind.invoke_calls[0]["messages"]
        # 末条是指令（user），其余是 base 的前缀
        assert sent[-1]["role"] == "user"
        assert "压缩" in sent[-1]["content"]
        prefix = sent[:-1]
        assert prefix == base[: len(prefix)], "前缀须与 base_messages 逐条一致"

    async def test_directive_passes_tool_choice_and_purpose(self) -> None:
        mind = self._InvokeMind()
        c = self._compressor(mind)
        base = [{"role": "system", "content": "sys"}] + _make_messages(10)
        tools = [{"type": "function", "function": {"name": "t1"}}]
        await c.compress_messages(base, [], scope="s", tools=tools)
        kwargs = mind.invoke_calls[0]["kwargs"]
        assert kwargs.get("tool_choice") == "none"
        assert kwargs.get("purpose") == "compress"

    async def test_prefix_reuse_disabled_by_config(self) -> None:
        mind = self._InvokeMind()
        c = self._compressor(mind, prefix_reuse=False)
        base = [{"role": "system", "content": "sys"}] + _make_messages(10)
        tools = [{"type": "function", "function": {"name": "t1"}}]
        await c.compress_messages(base, [], scope="s", tools=tools)
        assert len(mind.invoke_calls) == 0
        assert len(mind.summarize_text.call_args_list) == 1

    async def test_no_tools_uses_text_path(self) -> None:
        mind = self._InvokeMind()
        c = self._compressor(mind)
        base = [{"role": "system", "content": "sys"}] + _make_messages(10)
        await c.compress_messages(base, [], scope="s")
        assert len(mind.invoke_calls) == 0
        assert len(mind.summarize_text.call_args_list) == 1

    async def test_invoke_failure_falls_back_to_text(self) -> None:
        mind = self._InvokeMind()

        async def _boom(*a, **k):
            raise RuntimeError("LLM 不可用")

        mind.invoke = _boom
        c = self._compressor(mind)
        base = [{"role": "system", "content": "sys"}] + _make_messages(10)
        tools = [{"type": "function", "function": {"name": "t1"}}]
        new_base, _ = await c.compress_messages(base, [], scope="s", tools=tools)
        # 前缀路径失败后回退文本渲染路径（summarize_text 被调用）
        assert len(mind.summarize_text.call_args_list) == 1
        assert c.metrics.failures >= 1
        feedback = [m for m in new_base if "上下文压缩" in str(m.get("content", ""))]
        assert feedback, "回退后仍应产出摘要反馈"

    async def test_empty_invoke_result_falls_back_to_text(self) -> None:
        mind = self._InvokeMind(content="")
        c = self._compressor(mind)
        base = [{"role": "system", "content": "sys"}] + _make_messages(10)
        tools = [{"type": "function", "function": {"name": "t1"}}]
        await c.compress_messages(base, [], scope="s", tools=tools)
        # 前缀路径返回空 → 回退文本路径
        assert len(mind.summarize_text.call_args_list) == 1


class TestMediaBlockEstimate:
    """estimate_tokens 的多模态块估算（不再计 0，按字节启发式 + 缓存复用）。"""

    def test_image_block_counted(self) -> None:
        from agent.context.compressor import ContextCompressor
        text_only = [{"role": "user", "content": "你好"}]
        with_image = [{
            "role": "user",
            "content": [
                {"type": "text", "text": "你好"},
                {"type": "image_url", "image_url": {
                    "url": "data:image/jpeg;base64," + "A" * 100_000,
                }},
            ],
        }]
        base = ContextCompressor.estimate_tokens(text_only)
        with_img = ContextCompressor.estimate_tokens(with_image)
        # 100KB base64 ≈ 75KB 图片 → 约 400 + 75*1.1 ≈ 480+ tokens
        assert with_img - base >= 400

    def test_remote_url_image_uses_typical_estimate(self) -> None:
        from agent.context.compressor import ContextCompressor
        msgs = [{
            "role": "user",
            "content": [
                {"type": "image_url",
                 "image_url": {"url": "https://example.com/a.jpg"}},
            ],
        }]
        assert ContextCompressor.estimate_tokens(msgs) >= 1100

    def test_media_estimate_cached(self) -> None:
        """同一图片块逐轮重发时走缓存（第二次调用结果一致且命中 LRU）。"""
        from agent.context.compressor import ContextCompressor
        block = {"type": "image_url", "image_url": {
            "url": "data:image/png;base64," + "B" * 50_000,
        }}
        msgs = [{"role": "user", "content": [block]}]
        first = ContextCompressor.estimate_tokens(msgs)
        second = ContextCompressor.estimate_tokens(msgs)
        assert first == second

    def test_audio_block_counted(self) -> None:
        from agent.context.compressor import ContextCompressor
        msgs = [{
            "role": "user",
            "content": [
                {"type": "input_audio", "input_audio": {"data": "C" * 200_000}},
            ],
        }]
        assert ContextCompressor.estimate_tokens(msgs) >= 400


class TestSummarizeOverflowRetry:
    """摘要请求自身上下文溢出：丢弃最老三分之一重试一次。"""

    async def test_overflow_retries_with_head_trimmed(self) -> None:
        import litellm

        calls: List[str] = []

        async def summarizer(prompt: str):
            calls.append(prompt)
            if len(calls) == 1:
                raise litellm.ContextWindowExceededError(
                    "context window exceeded", model="m", llm_provider="openai")
            from types import SimpleNamespace
            return SimpleNamespace(content="摘要完成")

        c = _compressor()
        middle = _make_messages(9, "中段")
        text = await c._summarize(middle, summarizer)
        assert text == "摘要完成"
        assert len(calls) == 2
        # 重试渲染的消息数少于首次（头部被丢弃）
        assert len(calls[1]) < len(calls[0])

    async def test_second_overflow_falls_back(self) -> None:
        import litellm

        async def summarizer(prompt: str):
            raise litellm.ContextWindowExceededError(
                "context window exceeded", model="m", llm_provider="openai")

        c = _compressor()
        middle = _make_messages(9, "中段")
        text = await c._summarize(middle, summarizer)
        # 二次溢出后回退确定性摘要（非异常）
        assert text

    async def test_non_overflow_no_retry(self) -> None:
        calls = 0

        async def summarizer(prompt: str):
            nonlocal calls
            calls += 1
            raise ConnectionError("network down")

        c = _compressor()
        text = await c._summarize(_make_messages(9, "中段"), summarizer)
        assert calls == 1  # 非溢出不重试
        assert text  # 确定性回退
