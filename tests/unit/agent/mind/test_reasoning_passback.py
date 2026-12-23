"""reasoning 字段条件回传（message_schema.preserve_reasoning_fields）单元测试。

带工具请求保留原生推理文本或详情，签名块始终保留。
双源取值：流式聚合字段优先，非流式回退 raw 响应体。
"""

from __future__ import annotations

from agent.context.message_schema import preserve_reasoning_fields
from agent.llm.types import ChatResult
from agent.mind.execution.responses import _append_assistant_msg


def _result(reasoning: str = "思考过程", details: bool = True, blocks: bool = True) -> ChatResult:
    message: dict = {}
    if details:
        message["reasoning_details"] = [{"type": "reasoning", "text": reasoning}]
    if blocks:
        message["thinking_blocks"] = [{"type": "thinking", "thinking": reasoning, "signature": "sig"}]
    return ChatResult(content="", raw={"choices": [{"message": message}]}, reasoning_content=reasoning)


class TestConditionalPassback:
    def test_native_text_preserves_whitespace_and_does_not_create_a_synthetic_reply(self) -> None:
        text = "  步骤一\n步骤二  "
        raw = {"choices": [{"message": {"reasoning_content": text}}]}
        for result in (ChatResult(content="答", reasoning_content=text), ChatResult(content="答", raw=raw)):
            chain: list[dict] = []
            _append_assistant_msg(chain, result, "答", tools_present=True)
            _append_assistant_msg(chain, result, "答", tools_present=False)
            _append_assistant_msg(chain, result, "", tools_present=True)
            assert chain == [
                {"role": "assistant", "content": "答", "reasoning_content": text},
                {"role": "assistant", "content": "答"},
            ]

    def test_no_replay_from_inline_display_or_responses_summary(self) -> None:
        msg: dict = {"role": "assistant", "content": "答"}
        raw = {"choices": [{"message": {"content": "<think>显示</think>答"}}]}
        preserve_reasoning_fields(msg, ChatResult(content="答", raw=raw, reasoning_content="显示"), True)
        assert "reasoning_content" not in msg
        native = [{"type": "reasoning", "encrypted_content": "opaque"}]
        preserve_reasoning_fields(msg, ChatResult(content="答", reasoning_content="摘要", responses_output=native), True)
        assert msg["responses_output"] == native and "reasoning_content" not in msg

    def test_tools_present_keeps_both(self) -> None:
        msg: dict = {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}]}
        preserve_reasoning_fields(msg, _result(), tools_present=True)
        assert "reasoning_details" in msg
        assert "thinking_blocks" in msg

    def test_no_tools_drops_reasoning_details(self) -> None:
        msg: dict = {"role": "assistant", "content": "回答"}
        preserve_reasoning_fields(msg, _result(), tools_present=False)
        assert "reasoning_details" not in msg
        assert "thinking_blocks" in msg, "Anthropic 签名块保持无条件保留"

    def test_text_turn_with_tools_keeps_details(self) -> None:
        msg: dict = {"role": "assistant", "content": "继续处理"}
        preserve_reasoning_fields(msg, _result(), tools_present=True)
        assert "reasoning_details" in msg

    def test_default_is_plain_turn(self) -> None:
        msg: dict = {"role": "assistant", "content": "回答"}
        preserve_reasoning_fields(msg, _result())
        assert "reasoning_details" not in msg
        assert "thinking_blocks" in msg

    def test_no_reasoning_content_noop(self) -> None:
        msg: dict = {"role": "assistant", "content": "回答"}
        preserve_reasoning_fields(
            msg, ChatResult(content="", raw={"choices": [{"message": {}}]}, reasoning_content=""))
        assert msg == {"role": "assistant", "content": "回答"}

    def test_signature_only_block_preserved(self) -> None:
        msg: dict = {"role": "assistant", "content": ""}
        result = ChatResult(
            content="", reasoning_content="",
            thinking_blocks=[{"type": "thinking", "thinking": "", "signature": "sig"}],
        )
        preserve_reasoning_fields(msg, result)
        assert msg["thinking_blocks"][0]["signature"] == "sig"

    def test_signature_only_output_enters_execution_chain(self) -> None:
        chain: list[dict] = []
        result = ChatResult(content="", thinking_blocks=[
            {"type": "thinking", "thinking": "", "signature": "sig"},
        ])
        _append_assistant_msg(chain, result, "", tools_present=True)
        assert chain[0]["thinking_blocks"][0]["signature"] == "sig"

    def test_missing_raw_noop(self) -> None:
        msg: dict = {"role": "assistant", "content": "回答"}
        preserve_reasoning_fields(msg, ChatResult(content="", raw=None, reasoning_content="x"))
        assert msg == {"role": "assistant", "content": "回答"}

    def test_malformed_raw_swallowed(self) -> None:
        msg: dict = {"role": "assistant", "content": "回答"}
        preserve_reasoning_fields(
            msg, ChatResult(content="", raw={"choices": "not-a-list"}, reasoning_content="x"))
        assert msg == {"role": "assistant", "content": "回答"}


class TestStreamingAggregatedFields:
    """流式路径：raw 为 None，推理字段来自聚合层装配（修复流式恒丢失回归）。"""

    def test_streaming_tool_turn_keeps_both(self) -> None:
        msg: dict = {"role": "assistant", "content": "", "tool_calls": [{"id": "c1"}]}
        result = ChatResult(
            content="", reasoning_content="思考过程",
            thinking_blocks=[{"type": "thinking", "thinking": "思考过程", "signature": "sig"}],
            reasoning_details=[{"type": "reasoning", "text": "思考过程"}],
        )
        preserve_reasoning_fields(msg, result, tools_present=True)
        assert msg["reasoning_details"] == [{"type": "reasoning", "text": "思考过程"}]
        assert "reasoning_content" not in msg
        assert msg["thinking_blocks"][0]["signature"] == "sig"

    def test_streaming_plain_turn_drops_details(self) -> None:
        msg: dict = {"role": "assistant", "content": "回答"}
        result = ChatResult(
            content="", reasoning_content="思考过程",
            thinking_blocks=[{"type": "thinking", "thinking": "思考过程", "signature": "sig"}],
            reasoning_details=[{"type": "reasoning", "text": "思考过程"}],
        )
        preserve_reasoning_fields(msg, result, tools_present=False)
        assert "reasoning_details" not in msg
        assert "thinking_blocks" in msg
