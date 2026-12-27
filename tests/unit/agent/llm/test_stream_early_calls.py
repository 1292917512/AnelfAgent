"""流中早发射测试：_iter_stream 在新更高 index 出现时发射低位完整缓冲。

约束：参数必须通过 JSON 自证完整；缓冲不消费（最终批次仍含全量）；
发射去重；无更高 index（单调用流）不发射。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import List

import pytest

import agent.llm.response_parsing as rp


def test_signature_only_thinking_block_survives_stream() -> None:
    accumulator = rp._ThinkingAccumulator()
    accumulator.feed(SimpleNamespace(thinking_blocks=[
        {"type": "thinking", "thinking": "", "signature": "sig"},
    ], reasoning_details=None))
    assert accumulator.thinking_blocks() == [
        {"type": "thinking", "thinking": "", "signature": "sig"},
    ]


def _frag(idx: int | None, call_id: str = "", name: str = "", args: str = "") -> SimpleNamespace:
    return SimpleNamespace(
        index=idx, id=call_id,
        function=SimpleNamespace(name=name, arguments=args),
    )


async def test_stream_and_nonstream_agree_on_complete_tool_batches() -> None:
    message = SimpleNamespace(content="", tool_calls=[_frag(0, "1", "write", "{}")])
    complete = {"tool_calls", "function_call", "tool_use", "end_turn", "stop"}
    for reason in ("length", "error", "content_filter", "cancelled", *sorted(complete), None):
        response = SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason=reason)])
        result = rp._parse_response(response)
        assert bool(result.tool_calls) == (reason in complete or reason is None)
        if reason:
            chunks = [_chunk(message.tool_calls, finish=reason)]
            deltas = [d async for d in rp._iter_stream(_gen(chunks), {})]
            assert deltas[-1].tool_calls == result.tool_calls


async def test_missing_name_never_dispatches_a_partial_chat_batch() -> None:
    calls = [_frag(0, "a", "write", "{}"), _frag(1, "b", " ", "{}")]
    message = SimpleNamespace(content="", tool_calls=calls)
    with pytest.raises(ValueError, match="tool_call"):
        rp._parse_response(SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="tool_calls")]))
    buffers: dict = {}
    with pytest.raises(ValueError, match="tool_call"):
        async for delta in rp._iter_stream(_gen([_chunk(calls), _finish_chunk()]), buffers):
            assert not delta.tool_calls
    assert not buffers


def _chunk(frags: List[SimpleNamespace] = None, content: str = "", finish: str = "") -> SimpleNamespace:
    delta = SimpleNamespace(
        content=content, tool_calls=frags or [],
        reasoning_content=None, reasoning_details=None, thinking_blocks=None,
    )
    return SimpleNamespace(
        choices=[SimpleNamespace(delta=delta, finish_reason=finish or None)],
        usage=None,
    )


def _finish_chunk() -> SimpleNamespace:
    """finish 落在无 delta 的 chunk 上（工具缓冲收尾分支）。"""
    return SimpleNamespace(
        choices=[SimpleNamespace(delta=None, finish_reason="tool_calls")],
        usage=None,
    )


async def _gen(chunks: List[SimpleNamespace]):
    for c in chunks:
        yield c


def _early_ids(deltas) -> List[str]:
    return [c.id for d in deltas for c in d.early_tool_calls]


async def test_unindexed_calls_in_separate_litellm_chunks_keep_their_arguments() -> None:
    from litellm.types.utils import Delta

    def unindexed(call_id: str, name: str, args: str) -> SimpleNamespace:
        chunk = _chunk()
        chunk.choices[0].delta = Delta(tool_calls=[
            {"id": call_id, "function": {"name": name, "arguments": args}},
        ])
        return chunk

    chunks = [
        unindexed("a", "lookup", '{"q":"A"}'),
        unindexed("b", "inspect", '{"path":'),
        _chunk([_frag(0, args='"B"}')]),
        _finish_chunk(),
    ]
    deltas = [d async for d in rp._iter_stream(_gen(chunks), {})]
    assert not _early_ids(deltas)
    assert [(c.id, c.name, c.arguments) for c in deltas[-1].tool_calls] == [
        ("a", "lookup", '{"q":"A"}'), ("b", "inspect", '{"path":"B"}'),
    ]


async def test_conflicting_fragments_never_form_a_different_valid_call() -> None:
    for second in [
        _frag(0, "b", "deliver", '"B"}'),
        _frag(0, "a", "deliver", '"B"}'),
        _frag(0, "b", "lookup", '"B"}'),
    ]:
        chunks = [_chunk([_frag(0, "a", "lookup", '{"text":')]), _chunk([second]), _finish_chunk()]
        with pytest.raises(ValueError, match="tool_call"):
            async for delta in rp._iter_stream(_gen(chunks), {}):
                assert not delta.early_tool_calls and not delta.tool_calls


async def test_parallel_fragment_without_index_requires_a_unique_id() -> None:
    first = _chunk([_frag(0, "a", "lookup", '{"a":'), _frag(1, "b", "inspect", '{"b":')])
    chunks = [first, _chunk([_frag(None, "b", args="2}"), _frag(None, "a", args="1}")]), _finish_chunk()]
    deltas = [d async for d in rp._iter_stream(_gen(chunks), {})]
    assert [(c.id, c.arguments) for c in deltas[-1].tool_calls] == [("a", '{"a":1}'), ("b", '{"b":2}')]
    chunks[1] = _chunk([_frag(None, args="2}")])
    with pytest.raises(ValueError, match="tool_call"):
        async for delta in rp._iter_stream(_gen(chunks), {}):
            assert not delta.early_tool_calls and not delta.tool_calls


async def test_generated_ids_avoid_later_explicit_ids_without_rewriting_real_duplicates() -> None:
    ids = ["", "tc_0", "", "tc_2", "tc_2"]
    fragments = [_frag(i, ident, f"action_{i}", "{}") for i, ident in enumerate(ids)]
    chunks = [_chunk(fragments), _finish_chunk()]
    deltas = [d async for d in rp._iter_stream(_gen(chunks), {})]
    calls = rp._parse_tool_calls(fragments)
    assert deltas[-1].tool_calls == calls
    assert [c.id for c in calls if c.id in {"tc_0", "tc_2"}] == ["tc_0", "tc_2", "tc_2"]
    assert len({c.id for c in calls}) == 4
    assert all(c.id == c.raw["id"] for c in calls)


async def test_empty_terminal_delta_keeps_usage_and_discards_truncated_buffers() -> None:
    finish = _finish_chunk()
    finish.choices[0].finish_reason = "length"
    finish.usage = SimpleNamespace(prompt_tokens=8, completion_tokens=2, total_tokens=10)
    chunks = [_chunk([_frag(0, "a", "lookup", "{}")]), finish, _finish_chunk()]
    deltas = [d async for d in rp._iter_stream(_gen(chunks), {})]
    assert not any(d.tool_calls for d in deltas)
    assert deltas[1].finish_reason == "length"
    assert deltas[1].usage and deltas[1].usage.total_tokens == 10


class TestEarlyEmission:
    async def test_new_higher_index_emits_lower_complete_call(self):
        chunks = [
            _chunk([_frag(0, "c0", "read_a", '{"a"')]),
            _chunk([_frag(0, args=': 1}')]),
            _chunk([_frag(1, "c1", "read_b", "")]),
            _chunk([_frag(1, args='{"b": 2}')]),
            _finish_chunk(),
        ]
        bufs: dict = {}
        deltas = [d async for d in rp._iter_stream(_gen(chunks), bufs)]
        early_ids = _early_ids(deltas)
        assert early_ids == ["c0"]  # idx1 出现即发射低位 c0，且只发一次
        early = [c for d in deltas for c in d.early_tool_calls][0]
        assert early.name == "read_a"
        assert early.arguments == '{"a": 1}'
        # 缓冲不消费：最终批次仍含全量（含已发射的 c0）
        final = [d for d in deltas if d.tool_calls][-1]
        assert [c.id for c in final.tool_calls] == ["c0", "c1"]
        assert final.tool_calls[0].arguments == '{"a": 1}'

    async def test_incomplete_json_not_emitted(self):
        chunks = [
            _chunk([_frag(0, "c0", "read_a", '{"a"')]),
            _chunk([_frag(1, "c1", "read_b", "{}")]),
            _finish_chunk(),
        ]
        bufs: dict = {}
        deltas = [d async for d in rp._iter_stream(_gen(chunks), bufs)]
        assert _early_ids(deltas) == []
        final = [d for d in deltas if d.tool_calls][-1]
        assert len(final.tool_calls) == 2  # 无效缓冲仍进最终批次（原始形态）

    async def test_missing_id_or_name_not_emitted(self):
        chunks = [
            _chunk([_frag(0, "", "read_a", "{}")]),   # 无 id
            _chunk([_frag(1, "c1", "read_b", "{}")]),
            _finish_chunk(),
        ]
        bufs: dict = {}
        deltas = [d async for d in rp._iter_stream(_gen(chunks), bufs)]
        assert _early_ids(deltas) == []

    async def test_late_lower_index_holds_back_complete_reads(self):
        chunks = [
            _chunk([_frag(1, "read", "read_value", "{}"), _frag(2, "end", "end_reply", "{}")]),
            _chunk([_frag(0, "write", "set_value", '{"value":')]),
            _chunk([_frag(0, args="1}")]),
            _finish_chunk(),
        ]
        early = []
        async def stream():
            for i, chunk in enumerate(chunks):
                if i in (1, 2):
                    assert early == []
                yield chunk
        async for delta in rp._iter_stream(stream(), {}):
            early.extend(c.id for c in delta.early_tool_calls)
        assert early == ["write", "read"]

    async def test_single_call_stream_no_early(self):
        chunks = [
            _chunk([_frag(0, "c0", "read_a", '{"q"')]),
            _chunk([_frag(0, args=': 1}')]),
            _finish_chunk(),
        ]
        bufs: dict = {}
        deltas = [d async for d in rp._iter_stream(_gen(chunks), bufs)]
        assert _early_ids(deltas) == []
        final = [d for d in deltas if d.tool_calls][-1]
        assert [c.id for c in final.tool_calls] == ["c0"]

    async def test_three_calls_emit_in_order_as_indices_advance(self):
        chunks = [
            _chunk([_frag(0, "c0", "read_a", "{}")]),
            _chunk([_frag(1, "c1", "read_b", "{}")]),
            _chunk([_frag(2, "c2", "read_c", "{}")]),
            _finish_chunk(),
        ]
        bufs: dict = {}
        deltas = [d async for d in rp._iter_stream(_gen(chunks), bufs)]
        # idx1 出现发 c0；idx2 出现发 c1（c0 已发过不再重发）
        assert _early_ids(deltas) == ["c0", "c1"]
