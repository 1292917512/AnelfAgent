"""Microcompact / 压缩熔断 / rehydration 测试。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Dict, List

import pytest

from agent.context.compressor import CompressionConfig, ContextCompressor
from agent.llm.types import ModelWindow


def _compressor(**cfg) -> ContextCompressor:
    mind = SimpleNamespace(get_model_window=lambda: ModelWindow(100_000, 0, "context"))
    return ContextCompressor(mind, CompressionConfig(**cfg))


def _chain(pairs: int, tool_name: str = "read_file", content_len: int = 500) -> List[Dict]:
    chain: List[Dict] = []
    for i in range(pairs):
        chain.append({
            "role": "assistant", "content": None,
            "tool_calls": [{"id": f"c{i}", "type": "function",
                            "function": {"name": tool_name, "arguments": "{}"}}],
        })
        chain.append({"role": "tool", "tool_call_id": f"c{i}", "content": "x" * content_len})
    return chain


class TestMicrocompact:
    def test_reused_id_preserves_writes_and_labels_each_result_by_its_own_call(self):
        c = _compressor(microcompact_chain_threshold=4, microcompact_keep_recent=1, tool_result_fold_keep=1)
        chain = _chain(1, "write_file") + _chain(1) + _chain(1)
        chain[1]["content"] = "committed " * 40
        assert "[工具结果] write_file: committed" in c._render_for_summary(chain)
        assert "write_file: committed" in c._fold_tail_tool_results(chain)[1]["content"]
        assert c.microcompact(chain) == 1
        assert chain[1]["content"] == "committed " * 40
        assert chain[3]["content"] == c._MICROCOMPACT_PLACEHOLDER
        assert chain[5]["content"] == "x" * 500

    def test_old_readonly_results_cleared(self):
        c = _compressor(microcompact_chain_threshold=10, microcompact_keep_recent=2)
        chain = _chain(6)  # 12 条消息
        cleared = c.microcompact(chain)
        assert cleared == 4  # 6 个结果 - 保留最新 2 个
        tool_msgs = [m for m in chain if m["role"] == "tool"]
        assert tool_msgs[-1]["content"] == "x" * 500
        assert tool_msgs[-2]["content"] == "x" * 500
        for m in tool_msgs[:-2]:
            assert m["content"] == ContextCompressor._MICROCOMPACT_PLACEHOLDER

    @pytest.mark.parametrize("name", ["write_file", "run_shell_command", "web_request"])
    def test_write_tool_results_preserved(self, name):
        c = _compressor(microcompact_chain_threshold=4, microcompact_keep_recent=1)
        chain = _chain(4, tool_name=name)
        assert c.microcompact(chain) == 0

    @pytest.mark.parametrize("content", [json.dumps({"success": False, "error": "x" * 400}),
                                         "<persisted-output>" + "x" * 400 + "</persisted-output>"])
    def test_diagnostics_and_result_references_survive(self, content):
        c = _compressor(microcompact_chain_threshold=4, microcompact_keep_recent=1)
        chain = _chain(4)
        for message in chain:
            if message["role"] == "tool":
                message["content"] = content
        assert c.microcompact(chain) == 0

    def test_short_chain_untouched(self):
        c = _compressor(microcompact_chain_threshold=40)
        chain = _chain(5)
        assert c.microcompact(chain) == 0

    def test_short_results_not_cleared(self):
        c = _compressor(microcompact_chain_threshold=4, microcompact_keep_recent=1)
        chain = _chain(4, content_len=50)
        assert c.microcompact(chain) == 0

    def test_disabled_with_zero_threshold(self):
        c = _compressor(microcompact_chain_threshold=0)
        assert c.microcompact(_chain(30)) == 0


class TestCircuitBreaker:
    def test_broken_after_consecutive_failures(self, monkeypatch: pytest.MonkeyPatch) -> None:
        c = _compressor(max_consecutive_failures=3)
        assert c.should_compress([], last_input_tokens=80000)
        for _ in range(3):
            c._record_compress_result(False)
        assert c._cooling_down("")
        assert not c.should_compress([], last_input_tokens=80000)
        assert c.should_compress([], last_input_tokens=80000, scope="another")
        monkeypatch.setattr("agent.context.compressor.time.monotonic", lambda: float("inf"))
        assert c.should_compress([], last_input_tokens=80000)
        c._record_compress_result(True)
        assert not c._failures

    def test_success_resets_counter(self):
        c = _compressor(max_consecutive_failures=3)
        c._record_compress_result(False)
        c._record_compress_result(False)
        c._record_compress_result(True)
        c._record_compress_result(False)
        assert not c._cooling_down("")


class TestRehydration:
    async def test_partial_file_keeps_compression_useful(self, tmp_path: Path) -> None:
        from agent.context.message_schema import normalize_for_send
        from agent.mind.execution.compression import _compress_context
        from entities.filesystem import file_state

        scope = "test-file-restore"
        fp = tmp_path / "log.txt"
        text = "旧行\n" * 5000 + "末尾证据"
        fp.write_bytes(text.encode("gbk"))
        file_state.record_read(str(fp), text, scope=scope, encoding="gbk",
                               read_ranges=((len(text) - 4, len(text)),))
        try:
            base = [{"role": "system", "content": "固定"}]
            chain = [{"role": "assistant", "content": "工作记录" * 300}]
            compressor = _compressor()
            new_base, restored = await _compress_context(
                SimpleNamespace(compressor=compressor), base, chain, scope,
                prepared=(base, [{"role": "system", "content": "摘要"}]),
            )
            assert new_base == base and compressor.metrics.total_compressions == 1
            last = restored[-1]
            assert "末尾证据" in last["content"] and "旧行" not in last["content"]
            assert last["_source"]["origin"] == "rehydration" and last["_layer"] == "tool_chain"
            wire = normalize_for_send(restored)
            assert "_source" not in wire[-1] and "_layer" not in wire[-1]
            assert not file_state.check_writable(str(fp), text, scope=scope)[0]
        finally:
            file_state.clear_scope(scope)

    def test_ephemeral_file_state_released_on_error_and_misses_do_not_allocate(self, tmp_path: Path) -> None:
        from agent.mind.execution.compression import _rehydrate_recent_files
        from agent.mind.think_session import think_session
        from agent.mind.tool_assembly import ToolAssembly
        from entities.filesystem import file_state

        parent, child = "test-files", "reflect:test-files"
        path = str(tmp_path / "task.txt")
        file_state.record_write(path, "parent", scope=parent)
        try:
            with pytest.raises(RuntimeError, match="stop"):
                with think_session(ToolAssembly(), child, with_token=False):
                    file_state.record_write(path, "temporary")
                    assert file_state.previous_read(path, child) is not None
                    raise RuntimeError("stop")
            assert file_state.check_writable(path, "parent", parent)[0]
            assert not file_state.check_writable(path, "temporary", child)[0]
            assert _rehydrate_recent_files(child) == ""
            assert child not in file_state._caches
        finally:
            file_state.clear_scope(parent)
            file_state.clear_scope(child)

    def test_rehydrate_recent_files(self, tmp_path, monkeypatch):
        from agent.mind.execution.compression import _rehydrate_recent_files
        from entities.filesystem import file_state

        monkeypatch.setattr(file_state, "get_current_scope", lambda: "_rehy")
        file_state.clear_scope("_rehy")
        fp = tmp_path / "work.py"
        fp.write_text("print('hello')")
        file_state.record_read(str(fp), "print('hello')", read_ranges=((0, len("print('hello')")),))

        out = _rehydrate_recent_files("_rehy")
        assert "work.py" in out
        assert "print('hello')" in out
        file_state.clear_scope("_rehy")

    def test_rehydrate_empty_cache(self):
        from agent.mind.execution.compression import _rehydrate_recent_files
        from entities.filesystem import file_state
        file_state.clear_scope("_rehy_empty")
        # 未绑定 scope 时落入 _global，临时清空避免串扰
        file_state.clear_scope("_global")
        assert _rehydrate_recent_files("_rehy_empty") == ""
