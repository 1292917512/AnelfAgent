"""前缀稳定性守卫（agent.context.prefix_guard）单元测试。

覆盖：首次无基线、前缀稳定、逐位置断裂归因、纯追加免疫、链收缩检测、
用途（kind）隔离、reset 重置、fail-open 健壮性。
"""

from __future__ import annotations

from agent.context.prefix_guard import PrefixGuard


async def test_request_prefix_tracks_real_tools_without_capturing_messages():
    from agent.llm.protocol import ChatProtocol
    from agent.llm.request_observation import RequestObservation

    guard = PrefixGuard()
    chat = ChatProtocol.CHAT_COMPLETIONS
    a = {"type": "function", "function": {"name": "a", "description": "private"}}
    b = {"type": "function", "function": {"name": "b"}}
    c = {"type": "function", "function": {"name": "c"}}
    observer = RequestObservation(capture_fields=False, prefix=guard.request_prefix("chat", "reply"))

    async def compare(tools, change, shared=None):
        await observer.record({
            "tools": tools, "messages": [object()], "model": "m", "prompt_cache_key": "private",
        }, chat, "openai")
        data = observer.cache_diagnostics()
        assert data["tool_change"] == change and data.get("shared_tools") == shared
        assert not observer.attempts and "private" not in str(data)

    await compare([a], "initial")
    await compare([a, b], "append", 1)
    await compare([a, b], "stable", 2)
    await compare([b, a], "reorder", 0)
    await compare([b, c, a], "membership", 1)
    await compare([b, c], "remove", 2)
    c["function"]["parameters"] = {"type": "object", "properties": {"order": {"type": "number"}}}
    await compare([b, c], "definition", 1)
    await observer.record({
        "model": "fallback", "api_base": "https://private.example", "tools": [a, b],
        "extra_body": {"tools": [{"type": "function", "name": "b"}], "tool_choice": "none"},
        "reasoning": {"effort": "low"},
    }, ChatProtocol.RESPONSES, "openai")
    data = observer.cache_diagnostics()
    assert data["attempts"] == 8 and data["tool_count"] == 1 and "private" not in str(data)
    assert set(data["changed_fields"]) == {
        "model", "protocol", "endpoint", "reasoning_effort", "prompt_cache_key", "tool_choice",
    }
    assert guard.request_prefix("chat", "reflect") is not observer.prefix
    assert guard.request_prefix("other", "reply") is not observer.prefix
    assert guard.request_prefix("chat", "reply") is observer.prefix
    guard.reset("chat")
    assert guard.request_prefix("chat", "reply") is not observer.prefix


async def test_retries_keep_first_attempt_and_only_success_advances_shared_prefix(monkeypatch):
    from itertools import count
    from types import SimpleNamespace

    from agent.llm.protocol import ChatProtocol
    from agent.llm.request_observation import RequestObservation

    ticks = count(1)
    monkeypatch.setattr("agent.llm.request_prefix.time", SimpleNamespace(monotonic=lambda: next(ticks)))
    prefix = PrefixGuard().request_prefix("chat", "reply")
    a = {"type": "function", "name": "a"}
    b = {"type": "function", "name": "b"}

    async def request(*tools: dict) -> RequestObservation:
        observer = RequestObservation(prefix=prefix, capture_fields=False)
        await observer.record({"tools": list(tools)}, ChatProtocol.RESPONSES, "openai")
        return observer

    first = await request(a)
    assert first.request_change == "initial"
    first.confirm_prefix()
    assert (await request(a)).request_change == "stable"
    failed = await request(b)
    assert failed.cache_diagnostics()["tool_change"] == "membership"
    retry = await request(a, b)
    assert retry.request_change == "append"
    await retry.record({"tools": [a, b]}, ChatProtocol.CHAT_COMPLETIONS, "openai")
    changes = retry.cache_diagnostics()
    assert changes["first_attempt"]["tool_change"] == "append"
    assert changes["first_attempt"]["protocol"] == "responses"
    assert changes["tool_change"] == "stable" and changes["changed_fields"] == ["protocol"]
    assert not retry.attempts and retry.request_change == "retry"
    retry.confirm_prefix()
    first.confirm_prefix()
    observed = await request(a, b)
    assert observed.request_change == "settings"
    following = observed.cache_diagnostics()
    assert "first_attempt" not in following and following["tool_change"] == "stable"
    assert following["changed_fields"] == ["protocol"]


async def test_request_observation_is_bounded_and_never_blocks_custom_tools():
    from agent.llm.protocol import ChatProtocol
    from agent.llm.request_observation import RequestObservation

    guard = PrefixGuard()
    for number in range(200):
        guard.request_prefix(str(number), "reply")
    assert len(guard._requests) == 128
    observer = RequestObservation(prefix=guard.request_prefix("scope", "reply"))
    await observer.record({"tools": [object()]}, ChatProtocol.CHAT_COMPLETIONS, "openai")
    assert "observation_error" in observer.cache_diagnostics()
    assert observer.attempts[0]["observation_error"] == "TypeError"
    tools = iter([{"type": "web_search"}])
    await observer.record({"tools": tools}, ChatProtocol.RESPONSES, "openai")
    assert list(tools) == [{"type": "web_search"}]


def _msg(layer: str, content: str, role: str = "system") -> dict:
    return {"role": role, "content": content, "_layer": layer}


class TestPrefixGuardBaseline:
    def test_first_call_no_baseline(self) -> None:
        g = PrefixGuard()
        msgs = [_msg("stable", "人设"), _msg("conversation", "你好", role="user")]
        assert g.check("s1", msgs) is None

    def test_identical_prefix_stable(self) -> None:
        g = PrefixGuard()
        msgs = [_msg("stable", "人设"), _msg("summary", "摘要"), _msg("conversation", "你好", role="user")]
        assert g.check("s1", msgs) is None
        # 完全相同的前缀再次调用 → 稳定
        assert g.check("s1", msgs) is None

    def test_unrelated_layers_ignored(self) -> None:
        """非守卫层（volatile/exec_context）变化不触发断裂。"""
        g = PrefixGuard()
        base = [_msg("stable", "人设"), _msg("conversation", "你好", role="user")]
        assert g.check("s1", base) is None
        # 追加 volatile/exec_context 层消息 → 不影响守卫链
        extended = base + [_msg("volatile", "动态内容"), _msg("exec_context", "第2轮")]
        assert g.check("s1", extended) is None


class TestPrefixGuardDrift:
    def test_stable_layer_change_detected(self) -> None:
        g = PrefixGuard()
        assert g.check("s1", [_msg("stable", "人设A")]) is None
        drift = g.check("s1", [_msg("stable", "人设B")])
        assert drift is not None
        assert drift["layer"] == "stable"
        assert drift["broken_at_index"] == 0
        assert drift["prev_hash"] != drift["cur_hash"]

    def test_drift_reports_first_position(self) -> None:
        g = PrefixGuard()
        assert g.check("s1", [_msg("stable", "p"), _msg("summary", "s")]) is None
        # summary 变、stable 未变 → 断裂点在 index 1
        drift = g.check("s1", [_msg("stable", "p"), _msg("summary", "s2")])
        assert drift is not None
        assert drift["broken_at_index"] == 1
        assert drift["layer"] == "summary"

    def test_append_is_stable(self) -> None:
        """conversation 纯追加（新消息）不构成断裂。"""
        g = PrefixGuard()
        assert g.check("s1", [_msg("stable", "p"), _msg("conversation", "m1", role="user")]) is None
        drift = g.check("s1", [
            _msg("stable", "p"),
            _msg("conversation", "m1", role="user"),
            _msg("conversation", "m2", role="assistant"),
        ])
        assert drift is None

    def test_shrunk_chain_detected(self) -> None:
        g = PrefixGuard()
        assert g.check("s1", [_msg("stable", "p"), _msg("conversation", "m1", role="user")]) is None
        # 守卫链收缩（消息被删/压缩）→ 断裂
        drift = g.check("s1", [_msg("stable", "p")])
        assert drift is not None
        assert drift.get("reason") == "guarded_chain_shrunk"


def test_prewarm_tracks_only_the_next_turn_in_the_same_generation():
    guard = PrefixGuard()
    first = guard.begin_prewarm("a", "model")
    other = guard.begin_prewarm("b", "model")
    guard.note_legal_break("a", "fold")
    first.ready_at = 10
    assert first.superseded and guard.take_prewarm("a") is None
    other.ready_at = 11
    assert guard.take_prewarm("b") is other
    assert guard.take_prewarm("b") is None
    building = guard.begin_prewarm("a", "model")
    assert guard.take_prewarm("a") is None and building.superseded


class TestPrefixGuardIsolation:
    def test_scope_isolation(self) -> None:
        g = PrefixGuard()
        assert g.check("s1", [_msg("stable", "A")]) is None
        # 不同 scope 互不干扰：s2 首次调用无基线
        assert g.check("s2", [_msg("stable", "B")]) is None

    def test_kind_isolation(self) -> None:
        """reply 与 reflect 前缀族独立，交替调用不误报。"""
        g = PrefixGuard()
        assert g.check("s1", [_msg("stable", "reply前缀")], kind="reply") is None
        # reflect 族首次调用（不同前缀）→ 无基线不报断裂
        assert g.check("s1", [_msg("stable", "reflect前缀")], kind="reflect") is None
        # 回到 reply 族 → 与 reply 基线一致，稳定
        assert g.check("s1", [_msg("stable", "reply前缀")], kind="reply") is None

    def test_reset_clears_baseline(self) -> None:
        g = PrefixGuard()
        assert g.check("s1", [_msg("stable", "A")]) is None
        g.reset("s1")
        # 重置后内容变化不再报断裂（视为新基线）
        assert g.check("s1", [_msg("stable", "B")]) is None

    def test_reset_all(self) -> None:
        g = PrefixGuard()
        g.check("s1", [_msg("stable", "A")])
        g.check("s2", [_msg("stable", "B")])
        g.reset()
        assert g.check("s1", [_msg("stable", "A2")]) is None
        assert g.check("s2", [_msg("stable", "B2")]) is None


class TestLegalBreak:
    """合法断裂登记（fold/compress）：清基线不误报 + 窗口内可取因。"""

    def test_note_clears_baseline_no_false_drift(self) -> None:
        """折叠重写 summary 后首轮校验：不报断裂（已知重写，基线重建）。"""
        g = PrefixGuard()
        g.check("s1", [_msg("stable", "头"), _msg("summary", "旧摘要")])
        g.note_legal_break("s1", "fold")
        assert g.check("s1", [_msg("stable", "头"), _msg("summary", "新摘要")]) is None
        assert g.drift_count == 0

    def test_reason_available_within_window(self) -> None:
        """窗口内每次调用均可取因（覆盖首轮失败的重试链）。"""
        g = PrefixGuard()
        g.note_legal_break("s1", "fold")
        assert g.legal_break_reason("s1") == "fold"
        assert g.legal_break_reason("s1") == "fold"

    def test_reason_expires_after_ttl(self, monkeypatch) -> None:
        """窗口过期后取因为 None（惰性清除）。"""
        import agent.context.prefix_guard as guard_mod
        g = PrefixGuard()
        g.note_legal_break("s1", "compress")
        assert g.legal_break_reason("s1") == "compress"
        future = guard_mod.time.monotonic() + 200.0
        monkeypatch.setattr(guard_mod.time, "monotonic", lambda: future)
        assert g.legal_break_reason("s1") is None
        assert g.legal_break_reason("s1") is None

    def test_note_isolates_scopes(self) -> None:
        """登记按 scope 隔离：其他 scope 的基线与标记不受影响。"""
        g = PrefixGuard()
        g.check("s1", [_msg("stable", "A")])
        g.check("s2", [_msg("stable", "B")])
        g.note_legal_break("s1", "fold")
        assert g.legal_break_reason("s2") is None
        # s2 基线仍在：内容变化正常报断裂
        assert g.check("s2", [_msg("stable", "B2")]) is not None

    def test_empty_scope_noop(self) -> None:
        g = PrefixGuard()
        g.note_legal_break("", "fold")
        assert g.legal_break_reason("") is None
        assert g.legal_break_reason("s1") is None


class TestPrefixGuardRobustness:
    def test_non_string_content_no_crash(self) -> None:
        g = PrefixGuard()
        msgs = [{"role": "user", "content": [{"type": "image", "data": "xxx"}], "_layer": "conversation"}]
        assert g.check("s1", msgs) is None
        # 内容变化仍可检测
        msgs2 = [{"role": "user", "content": [{"type": "image", "data": "yyy"}], "_layer": "conversation"}]
        assert g.check("s1", msgs2) is not None

    def test_extra_fields_captured(self) -> None:
        """cache_control 等 extra 字段漂移也被捕捉。"""
        g = PrefixGuard()
        assert g.check("s1", [{**_msg("stable", "p"), "cache_control": {"type": "ephemeral"}}]) is None
        drift = g.check("s1", [_msg("stable", "p")])  # extra 字段消失
        assert drift is not None

    def test_stats_tracked(self) -> None:
        g = PrefixGuard()
        g.check("s1", [_msg("stable", "A")])
        g.check("s1", [_msg("stable", "B")])
        stats = g.stats()
        assert stats["check_count"] == 2
        assert stats["drift_count"] == 1
        assert stats["tracked_scopes"] == 1


def test_guard_bounds_cold_scopes_and_keeps_active_baseline():
    guard = PrefixGuard()
    messages = [{"role": "system", "content": "same", "_layer": "stable"}]
    for i in range(2000):
        guard.check(str(i), messages)
        guard.check("active", messages)
    assert guard.stats()["tracked_scopes"] <= guard._MAX_SCOPES
    assert guard.check("active", [{**messages[0], "content": "changed"}]) is not None
    guard.note_legal_break("finished", "compress")
    guard.reset("finished")
    assert guard.legal_break_reason("finished") is None
