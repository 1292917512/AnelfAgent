"""tool_calls 配对铁律的测试：原子落链 / CancelledError 无孤儿 / 长度截断跳过 tool_calls。"""

from __future__ import annotations

import asyncio
import base64
import json
from types import SimpleNamespace
from typing import Dict, List

import pytest

import agent.mind.execution.tool_execution as tl
from agent.llm.types import ToolCall
from agent.mind.execution.completion import _handle_security_leak
from agent.mind.execution.responses import _handle_length_recovery
from agent.mind.execution.state import ExecutionContext, RoundOutcome, RoundState


def _tc(name: str, call_id: str = ""):
    return SimpleNamespace(
        name=name, id=call_id or f"call_{name}",
        arguments="{}",
        raw={"id": call_id or f"call_{name}", "type": "function",
             "function": {"name": name, "arguments": "{}"}},
    )


def _make_ctx(tool_chain: List[Dict]) -> ExecutionContext:
    """构造最小可用 ExecutionContext（_handle_length_recovery 只需 tool_chain/execution_steps）。"""

    async def _noop_delta(_text: str, _reasoning: bool) -> None:
        return None

    return ExecutionContext(
        mind=SimpleNamespace(),
        mode=None,  # type: ignore[arg-type]
        anything=None,
        adapter_key="",
        options=None,
        base_messages=[],
        tool_chain=tool_chain,
        execution_steps=[],
        collected_text=[],
        active_tools=[],
        current_scope="",
        interrupts=None,
        background=None,
        wait_per_round=0.0,
        pure_tool_mode=False,
        mode_label="",
        guardrail=SimpleNamespace(),  # type: ignore[arg-type]
        pipeline=SimpleNamespace(),  # type: ignore[arg-type]
        turn_id="",
        delta_emitter=_noop_delta,
        completion=None,
    )


class TestAtomicChainAppend:
    """execute_tool_calls 原子落链：assistant 与全部 tool 响应一次写入。"""

    @pytest.fixture()
    def mock_mind(self, monkeypatch):
        async def fake_execute_one(mind, tc, iteration, anything=None):
            return json.dumps({"tool": tc.name})

        monkeypatch.setattr(tl, "execute_one_tool", fake_execute_one)
        monkeypatch.setattr(tl, "log_tool_round", lambda *a, **k: None)
        monkeypatch.setattr(tl, "preserve_reasoning_fields", lambda *a, **k: None)
        return SimpleNamespace(model_invoker=SimpleNamespace(get_context_length=lambda: 0))

    async def test_normal_path_assistant_then_tools(self, mock_mind):
        """正常路径：assistant 在前、N 条 tool 响应依次在后。"""
        tool_chain: List[dict] = []
        result = SimpleNamespace(content="")
        calls = [_tc("read_file", "a"), _tc("search_files", "b")]
        await tl.execute_tool_calls(mock_mind, tool_chain, result, calls, 1, available_tool_names={"read_file", "search_files"})
        assert [m["role"] for m in tool_chain] == ["assistant", "tool", "tool"]
        assert tool_chain[0]["tool_calls"]
        assert tool_chain[1]["tool_call_id"] == "a"
        assert tool_chain[2]["tool_call_id"] == "b"

    async def test_wait_rechecks_input_after_permission(self, mock_mind, monkeypatch) -> None:
        mock_mind.pfc = SimpleNamespace(message_revision=7)

        async def after_approval(mind, tc, iteration, anything=None, *, before_dispatch):
            mind.pfc.message_revision += 1
            return await before_dispatch(tc)

        monkeypatch.setattr(tl, "execute_one_tool", after_approval)
        name = "wait_background_tasks"
        chain: list[dict] = []
        _, successful = await tl.execute_tool_calls(
            mock_mind, chain, SimpleNamespace(content=""),
            [ToolCall.from_function("wait", name, '{"task_id":"job"}')], 1,
            available_tool_names={name}, message_revision=7,
        )
        receipt = json.loads(chain[-1]["content"])
        assert not successful and receipt["reason"] == "interrupted"
        assert receipt["task_id"] == "job" and receipt["task_success"] is None and receipt["done"] is False

    async def test_wait_yields_to_a_selected_conversation_without_cancelling_work(self, mock_mind, monkeypatch):
        calls = [_tc("switch_session", "select"), _tc("wait_background_tasks", "wait")]
        invoked = []

        async def execute(mind, tc, iteration, anything=None):
            invoked.append(tc.id)
            return json.dumps({"ok": True, "status": "yield_requested"})

        monkeypatch.setattr(tl, "execute_one_tool", execute)
        chain: list[dict] = []
        aborted, successful = await tl.execute_tool_calls(
            mock_mind, chain, SimpleNamespace(content=""), calls, 1,
            available_tool_names={c.name for c in calls}, switch_pending=lambda: "select" in invoked,
        )
        assert not aborted and successful == calls[:1] and invoked == ["select"]
        assert [m["tool_call_id"] for m in chain[1:]] == ["select", "wait"]
        receipt = json.loads(chain[-1]["content"])
        assert receipt["code"] == "WAIT_DEFERRED" and "切换" in receipt["hint"]

    @pytest.mark.parametrize(("name", "receipt", "should_wait"), [
        ("send_message", {"success": False, "error": "提及格式错误"}, False),
        ("send_message", {"success": False, "outcome": "unknown"}, False),
        ("send_message", {"success": True}, False),
        ("send_message", {"success": True, "delivery": "confirmed"}, True),
        ("run_shell_command", {"ok": False, "error": "执行超时"}, False),
        ("run_shell_command", {"status": "accepted", "task_id": "job"}, True),
    ])
    async def test_background_wait_cannot_hide_an_earlier_failure(
        self, mock_mind, monkeypatch, name: str, receipt: dict, should_wait: bool,
    ) -> None:
        from agent.channel.delivery import delivery_tags
        from agent.messages import build_entity_scope

        if receipt.get("delivery") == "confirmed":
            receipt = {**receipt, "delivery": delivery_tags("channel", "sent", build_entity_scope("group", "fake", "1"))}
        invoked: list[str] = []

        async def execute(mind, tc, iteration, anything=None):
            invoked.append(tc.id)
            if tc.id == "wait":
                return json.dumps({"ok": True, "reason": "completed", "done": True,
                                   "task_success": True, "completion_ready": True})
            return json.dumps(receipt if tc.id == "send" else {"ok": True})

        monkeypatch.setattr(tl, "execute_one_tool", execute)
        chain: list[dict] = []
        calls = [_tc(name, "send"), _tc("other", "read"), _tc("wait_background_tasks", "wait")]
        aborted, succeeded = await tl.execute_tool_calls(
            mock_mind, chain, SimpleNamespace(content=""), calls, 1, available_tool_names={c.name for c in calls},
        )
        assert not aborted and [m["tool_call_id"] for m in chain[1:]] == ["send", "read", "wait"]
        assert invoked == (["send", "read", "wait"] if should_wait else ["send", "read"])
        assert (calls[-1] in succeeded) == should_wait
        if not should_wait:
            deferred = json.loads(chain[-1]["content"])
            assert deferred["code"] == "WAIT_DEFERRED" and "未取消" in deferred["hint"]

    async def test_inline_image_survives_text_budget_and_is_not_repeated(self, mock_mind, monkeypatch):
        from agent.llm.config import LLMClientConfig

        data = base64.b64encode(b"image-bytes" * 8000).decode()
        source = "data:image/jpeg;base64," + data
        mock_mind.models = SimpleNamespace(llm=SimpleNamespace(config=LLMClientConfig(name="vision", supports_vision=True)))
        async def execute(mind, tc, iteration, anything=None):
            return json.dumps({"_multimodal": True, "success": True, "image_path": source, "images": [source]})
        monkeypatch.setattr(tl, "execute_one_tool", execute)
        chain = []
        calls = [_tc("recognize_image", "a"), _tc("recognize_image", "b")]
        base = [{"role": "system", "content": "stable prefix"}]
        await tl.execute_tool_calls(mock_mind, chain, SimpleNamespace(content=""), calls, 1,
                                    available_tool_names={"recognize_image"}, base_messages=base)
        assert [m["role"] for m in chain[:3]] == ["assistant", "tool", "tool"]
        assert all(data not in m["content"] for m in chain if m["role"] == "tool")
        blocks = [b for m in chain if isinstance(m["content"], list) for b in m["content"] if b["type"] == "image_url"]
        assert [b["image_url"]["url"] for b in blocks] == [source]
        assert base == [{"role": "system", "content": "stable prefix"}]
        assert "已在当前上下文中" in str(chain[-1])

    async def test_cancel_mid_batch_leaves_no_orphan(self, mock_mind, monkeypatch):
        """batch 中途 CancelledError 透传：tool_chain 不含该轮任何消息（无孤儿）。"""

        async def slow_execute(mind, tc, iteration, anything=None):
            if tc.name == "slow_tool":
                await asyncio.sleep(0.2)
            return json.dumps({"tool": tc.name})

        monkeypatch.setattr(tl, "execute_one_tool", slow_execute)
        from core.entity import EntityRegistry
        for name in ("slow_tool", "fast_tool"):
            if not EntityRegistry.get(name):
                EntityRegistry.register_tool(
                    name=name, func=lambda: "", description="t", group="test",
                    params=[], tags=[], source="internal",
                    meta={"concurrency_safe": True},
                )

        tool_chain: List[dict] = []
        result = SimpleNamespace(content="")
        calls = [_tc("slow_tool", "a"), _tc("fast_tool", "b")]
        task = asyncio.create_task(
            tl.execute_tool_calls(mock_mind, tool_chain, result, calls, 1, available_tool_names={"slow_tool", "fast_tool"})
        )
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert tool_chain == []

    async def test_abort_during_image_loading_keeps_tool_results_paired(self, mock_mind, monkeypatch):
        from agent.llm.config import LLMClientConfig

        mock_mind.models = SimpleNamespace(llm=SimpleNamespace(config=LLMClientConfig(name="vision", supports_vision=True)))
        loading = asyncio.Event()
        cancelled = asyncio.Event()
        abort = asyncio.Event()

        async def execute(mind, tc, iteration, anything=None):
            return json.dumps({"_multimodal": True, "images": ["https://example.com/image.jpg"]})

        async def download(url, timeout=30):
            loading.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        monkeypatch.setattr(tl, "execute_one_tool", execute)
        monkeypatch.setattr("agent.llm.image_utils.download_image_to_base64", download)
        chain = []
        task = asyncio.create_task(tl.execute_tool_calls(
            mock_mind, chain, SimpleNamespace(content=""), [_tc("recognize_image", "a"), _tc("write_file", "b")],
            1, available_tool_names={"recognize_image", "write_file"}, abort_event=abort,
        ))
        await asyncio.wait_for(loading.wait(), timeout=2)
        abort.set()
        await asyncio.wait_for(task, timeout=2)
        assert cancelled.is_set()
        assert [m["role"] for m in chain] == ["assistant", "tool", "tool"]
        assert [m["tool_call_id"] for m in chain[1:]] == ["a", "b"]
        assert "未执行" in chain[-1]["content"]

    async def test_per_tool_exception_still_pairs(self, mock_mind, monkeypatch):
        """单条工具异常被消化为合成错误结果，配对不变量仍成立。"""

        async def boom(mind, tc, iteration, anything=None):
            raise RuntimeError("炸了")

        monkeypatch.setattr(tl, "execute_one_tool", boom)
        tool_chain: List[dict] = []
        result = SimpleNamespace(content="")
        await tl.execute_tool_calls(mock_mind, tool_chain, result, [_tc("write_file", "a")], 1,
                                    available_tool_names={"write_file"})
        assert [m["role"] for m in tool_chain] == ["assistant", "tool"]
        assert "炸了" in tool_chain[1]["content"]

    async def test_image_preparation_exception_is_visible(self, mock_mind, monkeypatch):
        from agent.llm.config import LLMClientConfig

        mock_mind.models = SimpleNamespace(llm=SimpleNamespace(config=LLMClientConfig(name="vision", supports_vision=True)))

        async def execute(mind, tc, iteration, anything=None):
            return json.dumps({"_multimodal": True, "images": ["image.jpg"]})

        async def prepare(images):
            raise RuntimeError("image preparation failed")

        monkeypatch.setattr(tl, "execute_one_tool", execute)
        monkeypatch.setattr("agent.llm.image_utils.ensure_base64_report", prepare)
        chain = []
        await tl.execute_tool_calls(mock_mind, chain, SimpleNamespace(content=""), [_tc("recognize_image", "a")], 1,
                                    available_tool_names={"recognize_image"})
        assert [m["role"] for m in chain] == ["assistant", "tool"]
        assert "图片加载" in chain[1]["content"]
        assert "image preparation failed" in chain[1]["content"]

    async def test_multimodal_msgs_after_all_tool_results(self, mock_mind, monkeypatch):
        """多模态注入消息落在全部 tool 结果之后：tool 结果跨串行分批整体连续。

        混合分批（如 recognize_image + run_shell_command 两个串行批）下，
        图片 user 消息若插进两个 tool 结果之间，会破坏 Anthropic tool_result
        邻接与 Responses 端点的 output 紧邻校验（会话级 400）。
        """

        async def fake_execute(mind, tc, iteration, anything=None):
            if tc.name == "recognize_image":
                data = base64.b64encode(f"image-{tc.id}".encode()).decode()
                return json.dumps({"_multimodal": True, "text": "t", "images": ["data:image/png;base64," + data]})
            return json.dumps({"tool": tc.name})

        from agent.context.message_schema import normalize_for_send
        from agent.llm.config import LLMClientConfig

        mock_mind.models = SimpleNamespace(llm=SimpleNamespace(config=LLMClientConfig(name="v", supports_vision=True)))

        monkeypatch.setattr(tl, "execute_one_tool", fake_execute)

        tool_chain: List[dict] = []
        result = SimpleNamespace(content="")
        calls = [_tc("recognize_image", "a"), _tc("run_shell_command", "b"), _tc("recognize_image", "c")]
        calls[-1].arguments = '{"image_id":"c"}'
        await tl.execute_tool_calls(mock_mind, tool_chain, result, calls, 1,
                                    available_tool_names={"recognize_image", "run_shell_command"})
        assert [m["role"] for m in tool_chain] == ["assistant", "tool", "tool", "tool", "user", "user"]
        assert [m["tool_call_id"] for m in tool_chain[1:4]] == ["a", "b", "c"]
        assert [m["_source"]["position"] for m in tool_chain[4:]] == [1, 3]
        for message, name in zip(tool_chain[4:], ("a", "c"), strict=True):
            assert base64.b64encode(f"image-{name}".encode()).decode() in str(message["content"][1])
        wire = normalize_for_send(tool_chain)
        for position in (1, 3):
            assert f"第 {position} 项 recognize_image" in str(wire)
        assert "_source" not in str(wire) and "_layer" not in str(wire)


class TestLengthRecoveryPairing:
    """_handle_length_recovery 配对不变量：跳过 tool_calls 时 assistant 仅以纯文本入链。"""

    def _mk_result(self, *, content: str = "", tool_calls=None, finish: str = "length"):
        return SimpleNamespace(
            content=content,
            tool_calls=tool_calls or [],
            finish_reason=finish,
            reasoning_content="",
            raw=None,
        )

    def test_skip_tool_calls_no_orphan_in_recovery_exhausted(self):
        """恢复耗尽分支：上游带 tool_calls 的 result 被跳过，assistant 无 tool_calls 字段。"""
        tool_chain: List[dict] = []
        ctx = _make_ctx(tool_chain)
        state = RoundState(max_output_recoveries=3)
        result = self._mk_result(
            content="",
            tool_calls=[_tc("send_message", "x")],
        )
        out = _handle_length_recovery(ctx, state, result)
        assert out is RoundOutcome.CONTINUE
        for msg in tool_chain:
            if msg.get("role") == "assistant":
                assert "tool_calls" not in msg
        assert any("跳过" in (m.get("content") or "") for m in tool_chain if m["role"] == "system")

    def test_in_progress_recovery_drops_tool_calls_too(self):
        """恢复中分支：带 tool_calls 的 result 在续写路径同样被丢弃，assistant 无 tool_calls。"""
        tool_chain: List[dict] = []
        ctx = _make_ctx(tool_chain)
        state = RoundState(max_output_recoveries=0)
        result = self._mk_result(
            content="正在写入",
            tool_calls=[_tc("write_file", "y")],
        )
        out = _handle_length_recovery(ctx, state, result)
        assert out is RoundOutcome.CONTINUE
        for msg in tool_chain:
            if msg.get("role") == "assistant":
                assert "tool_calls" not in msg

    def test_non_length_finish_passes_through(self):
        """非 length finish_reason 不进入恢复路径。"""
        tool_chain: List[dict] = []
        ctx = _make_ctx(tool_chain)
        state = RoundState()
        result = self._mk_result(content="正常", finish="stop")
        out = _handle_length_recovery(ctx, state, result)
        assert out is RoundOutcome.PROCEED
        assert tool_chain == []


class TestSecurityLeakPairing:
    """_handle_security_leak：触发时丢弃本轮 tool_calls，须显式告知 LLM 下轮重新发起。"""

    async def test_security_leak_with_tool_calls_warns_redo(self, monkeypatch):
        """令牌泄露且本轮带 tool_calls：system 消息附「重新发起」提示，tool_chain 无孤儿。"""
        monkeypatch.setattr("agent.mind.execution.completion._detect_token_leak", lambda r, t: True)
        tool_chain: List[dict] = []
        ctx = _make_ctx(tool_chain)
        state = RoundState()
        result = SimpleNamespace(
            content="...", tool_calls=[_tc("send_message", "x")],
            finish_reason="stop", reasoning_content="", raw=None,
        )
        out = await _handle_security_leak(ctx, state, result, result.tool_calls)
        assert out is RoundOutcome.CONTINUE
        for msg in tool_chain:
            if msg.get("role") == "assistant":
                assert "tool_calls" not in msg
        sys_msgs = [m for m in tool_chain if m["role"] == "system"]
        assert any("重新发起" in (m.get("content") or "") for m in sys_msgs)

    async def test_security_leak_text_only_unchanged(self, monkeypatch):
        """令牌泄露但本轮无 tool_calls：system 消息不含「重新发起」提示。"""
        monkeypatch.setattr("agent.mind.execution.completion._detect_token_leak", lambda r, t: True)
        tool_chain: List[dict] = []
        ctx = _make_ctx(tool_chain)
        state = RoundState()
        result = SimpleNamespace(
            content="...", tool_calls=[],
            finish_reason="stop", reasoning_content="", raw=None,
        )
        out = await _handle_security_leak(ctx, state, result, [])
        assert out is RoundOutcome.CONTINUE
        sys_msgs = [m for m in tool_chain if m["role"] == "system"]
        assert not any("重新发起" in (m.get("content") or "") for m in sys_msgs)
