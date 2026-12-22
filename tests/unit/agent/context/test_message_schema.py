"""内部消息契约与发送边界规整层（agent.context.message_schema）单元测试。

发送边界规则统一收拢于 normalize_for_send：
- normalize_roles：头部连续 system 块保持，中途 system 注入转 user
- fix_trailing_assistant：尾部 assistant 转 user（Anthropic prefill 400）
"""

from __future__ import annotations

import pytest

from agent.context.message_schema import (
    ChatMessage,
    ensure_tool_result_pairing,
    fix_empty_tool_call_content,
    fix_trailing_assistant,
    is_genuine_user_message,
    normalize_for_send,
    normalize_roles,
    validate_messages,
)


class TestChatMessage:
    def test_construct_and_dump(self) -> None:
        msg = ChatMessage.user("你好")
        assert msg.to_dict() == {"role": "user", "content": "你好"}

    def test_tool_result_helper(self) -> None:
        msg = ChatMessage.tool_result("call_1", "结果")
        dumped = msg.to_dict()
        assert dumped["role"] == "tool"
        assert dumped["tool_call_id"] == "call_1"

    def test_extra_fields_passthrough(self) -> None:
        """提供商扩展字段（cache_control / reasoning_details 等）透传。"""
        msg = ChatMessage.model_validate({
            "role": "system",
            "content": "提示词",
            "cache_control": {"type": "ephemeral"},
        })
        assert msg.to_dict()["cache_control"] == {"type": "ephemeral"}

    def test_validate_messages(self) -> None:
        msgs = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "yo"}]
        assert validate_messages(msgs) == msgs
        with pytest.raises(Exception):
            validate_messages([{"content": "缺 role"}])


class TestNormalizeRoles:
    def test_head_system_preserved(self) -> None:
        msgs = [
            {"role": "system", "content": "人设"},
            {"role": "system", "content": "便签"},
            {"role": "user", "content": "你好"},
        ]
        result = normalize_roles(msgs)
        assert [m["role"] for m in result] == ["system", "system", "user"]

    def test_mid_system_becomes_user(self) -> None:
        msgs = [
            {"role": "system", "content": "提示词"},
            {"role": "user", "content": "你好"},
            {"role": "system", "content": "[系统提示] 纠正"},
        ]
        result = normalize_roles(msgs)
        assert [m["role"] for m in result] == ["system", "user", "user"]
        assert result[2]["content"] == "[系统提示] 纠正"

    def test_extra_keys_kept_on_conversion(self) -> None:
        msgs = [
            {"role": "user", "content": "q"},
            {"role": "system", "content": "反馈", "custom": 1},
        ]
        result = normalize_roles(msgs)
        assert result[1] == {"role": "user", "content": "反馈", "custom": 1}


class TestFixTrailingAssistant:
    def test_trailing_assistant_converted(self) -> None:
        msgs = [
            {"role": "user", "content": "q"},
            {"role": "assistant", "content": "a"},
        ]
        result = fix_trailing_assistant(msgs)
        assert result[-1]["role"] == "user"
        assert result[-1]["content"] == "a"

    def test_trailing_user_untouched(self) -> None:
        msgs = [{"role": "user", "content": "q"}]
        assert fix_trailing_assistant(msgs)[-1]["role"] == "user"

    def test_trailing_system_skipped_to_last_non_system(self) -> None:
        """末尾 system 不参与判断，向前找最后一条非 system 消息。"""
        msgs = [
            {"role": "assistant", "content": "a"},
            {"role": "system", "content": "尾部提示"},
        ]
        result = fix_trailing_assistant(msgs)
        assert result[0]["role"] == "user"


class TestFixEmptyToolCallContent:
    def test_empty_content_with_tool_calls_becomes_none(self) -> None:
        """纯工具调用的 assistant 空 content 置 None，避免 anthropic 端点占位符污染。"""
        msgs = [
            {"role": "user", "content": "q"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{"id": "call_1", "type": "function",
                                "function": {"name": "recall", "arguments": "{}"}}],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": "结果"},
        ]
        result = fix_empty_tool_call_content(msgs)
        assert result[1]["content"] is None
        assert result[1]["tool_calls"]

    def test_whitespace_content_also_fixed(self) -> None:
        msgs = [{
            "role": "assistant", "content": "  \n",
            "tool_calls": [{"id": "c", "type": "function",
                            "function": {"name": "t", "arguments": "{}"}}],
        }]
        assert fix_empty_tool_call_content(msgs)[0]["content"] is None

    def test_non_empty_or_toolless_untouched(self) -> None:
        """有文本的 assistant、无 tool_calls 的空 assistant 均不动。"""
        msgs = [
            {"role": "assistant", "content": "有文本",
             "tool_calls": [{"id": "c", "type": "function",
                             "function": {"name": "t", "arguments": "{}"}}]},
            {"role": "assistant", "content": ""},
            {"role": "user", "content": ""},
        ]
        result = fix_empty_tool_call_content(msgs)
        assert result[0]["content"] == "有文本"
        assert result[1]["content"] == ""
        assert result[2]["content"] == ""

    def test_original_dict_not_mutated(self) -> None:
        """修复产生新 dict，不污染调用方持有的原消息（tool_chain 内部复用）。"""
        original = {
            "role": "assistant", "content": "",
            "tool_calls": [{"id": "c", "type": "function",
                            "function": {"name": "t", "arguments": "{}"}}],
        }
        result = fix_empty_tool_call_content([original])
        assert original["content"] == ""
        assert result[0] is not original


class TestNormalizeForSend:
    def test_combined_rules(self) -> None:
        """角色归一 + prefill 修复组合生效。"""
        msgs = [
            {"role": "system", "content": "人设"},
            {"role": "user", "content": "q"},
            {"role": "system", "content": "中途反馈"},
            {"role": "assistant", "content": "尾部独白"},
        ]
        result = normalize_for_send(msgs)
        assert [m["role"] for m in result] == ["system", "user", "user", "user"]

    def test_stable_prefix_byte_stable(self) -> None:
        """头部 system 块内容不变（Anthropic 前缀缓存复用的前提）。"""
        head = {"role": "system", "content": "稳定层", "cache_control": {"type": "ephemeral"}}
        msgs = [head, {"role": "user", "content": "q"}]
        result = normalize_for_send(msgs)
        assert result[0] == head


# ==================================================================
# tool_use/tool_result 配对铁律（发送边界最后一道防线）
# ==================================================================

def _assistant_with_calls(*ids: str) -> dict:
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {"id": i, "type": "function", "function": {"name": "t", "arguments": "{}"}}
            for i in ids
        ],
    }


class TestPairingRepair:
    def test_reused_id_never_borrows_a_result_from_another_round(self):
        from agent.context.message_schema import orphan_tool_call_ids

        receipt = {"role": "tool", "tool_call_id": "tc_0", "content": "second"}
        messages = [
            {**receipt, "content": "before any call"},
            _assistant_with_calls("tc_0"),
            _assistant_with_calls("tc_0"),
            {"role": "system", "content": "unrelated notice"},
            receipt,
            {**receipt, "content": "duplicate"},
            _assistant_with_calls("tc_0"),
        ]
        assert orphan_tool_call_ids(messages) == ["tc_0", "tc_0"]
        paired = ensure_tool_result_pairing(messages)
        assert [msg["role"] for msg in paired] == ["assistant", "tool", "assistant", "tool", "system", "assistant", "tool"]
        assert paired[3] is receipt
        assert "中断" in paired[1]["content"] and "中断" in paired[-1]["content"]
        assert ensure_tool_result_pairing(paired) == paired
        assert orphan_tool_call_ids(paired) == []

    def test_synthetic_id_does_not_capture_a_real_receipt(self):
        assistant = _assistant_with_calls("", "tc_synth_1")
        receipt = {"role": "tool", "tool_call_id": "tc_synth_1", "content": "real"}
        paired = ensure_tool_result_pairing([assistant, receipt])
        synthetic, real = paired[0]["tool_calls"]
        assert synthetic["id"] != real["id"] == "tc_synth_1"
        assert assistant["tool_calls"][0]["id"] == ""
        assert {msg["tool_call_id"] for msg in paired[1:]} == {real["id"], synthetic["id"]}
        assert receipt in paired

    def test_missing_result_synthesized(self):
        messages = [
            {"role": "user", "content": "hi"},
            _assistant_with_calls("a", "b"),
            {"role": "tool", "tool_call_id": "a", "content": "ok"},
        ]
        out = ensure_tool_result_pairing(messages)
        tool_msgs = [m for m in out if m["role"] == "tool"]
        assert len(tool_msgs) == 2
        synth = [m for m in tool_msgs if m["tool_call_id"] == "b"][0]
        assert "中断" in synth["content"]
        # 合成结果紧跟 assistant 消息
        idx_assistant = next(i for i, m in enumerate(out) if m.get("tool_calls"))
        assert out[idx_assistant + 1]["tool_call_id"] in ("a", "b")

    def test_orphan_result_removed(self):
        messages = [
            _assistant_with_calls("a"),
            {"role": "tool", "tool_call_id": "a", "content": "ok"},
            {"role": "tool", "tool_call_id": "ghost", "content": "???"},
        ]
        out = ensure_tool_result_pairing(messages)
        assert all(m.get("tool_call_id") != "ghost" for m in out)

    def test_complete_pairing_untouched(self):
        messages = [
            _assistant_with_calls("a"),
            {"role": "tool", "tool_call_id": "a", "content": "ok"},
            {"role": "user", "content": "next"},
        ]
        out = ensure_tool_result_pairing(messages)
        assert out == messages

    def test_multiple_assistant_rounds(self):
        messages = [
            _assistant_with_calls("a"),
            {"role": "tool", "tool_call_id": "a", "content": "ok"},
            _assistant_with_calls("b", "c"),
            {"role": "tool", "tool_call_id": "c", "content": "ok"},
        ]
        out = ensure_tool_result_pairing(messages)
        ids = [m["tool_call_id"] for m in out if m["role"] == "tool"]
        assert sorted(ids) == ["a", "b", "c"]

    def test_empty_tool_call_id_synthesized_and_paired(self):
        """tool_call id 为空字符串时合成 tc_synth_N 并补齐配对。"""
        messages = [
            {"role": "user", "content": "hi"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "", "type": "function", "function": {"name": "send_message", "arguments": "{}"}},
                    {"id": "", "type": "function", "function": {"name": "present_plan", "arguments": "{}"}},
                ],
            },
        ]
        out = ensure_tool_result_pairing(messages)
        # assistant 的 tool_calls 已被重写为合成 id
        assistant_msg = next(m for m in out if m.get("role") == "assistant")
        synth_ids = [tc["id"] for tc in assistant_msg["tool_calls"]]
        assert all(sid.startswith("tc_synth_") for sid in synth_ids)
        assert len(set(synth_ids)) == 2  # 各自独立
        # 每个合成 id 都有对应 tool 响应
        tool_ids = [m["tool_call_id"] for m in out if m["role"] == "tool"]
        assert sorted(tool_ids) == sorted(synth_ids)

    def test_empty_tool_call_id_orphan_tool_dropped(self):
        """tool_call_id 为空字符串的孤儿 tool 消息被剔除（端点对空 call_id 静默丢弃会导致 400）。"""
        messages = [
            {"role": "user", "content": "hi"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": "", "type": "function", "function": {"name": "send_message", "arguments": "{}"}},
                ],
            },
            # 空 tool_call_id 的孤儿 tool 消息（无法配对任何 tool_call）
            {"role": "tool", "tool_call_id": "", "content": "orphan"},
            {"role": "user", "content": "继续"},
        ]
        out = ensure_tool_result_pairing(messages)
        # 空 tool_call_id 的孤儿被剔除
        tool_msgs = [m for m in out if m["role"] == "tool"]
        assert all(m.get("tool_call_id") for m in tool_msgs), "空 tool_call_id 应被剔除"
        # assistant 的 tool_calls 已被替换为合成 id 并配对
        assistant_msg = next(m for m in out if m.get("role") == "assistant")
        synth_id = assistant_msg["tool_calls"][0]["id"]
        assert synth_id.startswith("tc_synth_")
        assert any(m.get("tool_call_id") == synth_id for m in tool_msgs)

    def test_none_tool_call_id_also_synthesized(self):
        """tool_call id 为 None（缺失）时同样合成并配对。"""
        messages = [
            {"role": "user", "content": "hi"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"type": "function", "function": {"name": "send_message", "arguments": "{}"}},
                ],
            },
        ]
        out = ensure_tool_result_pairing(messages)
        assistant_msg = next(m for m in out if m.get("role") == "assistant")
        assert assistant_msg["tool_calls"][0]["id"].startswith("tc_synth_")
        tool_msgs = [m for m in out if m["role"] == "tool"]
        assert len(tool_msgs) == 1
        assert tool_msgs[0]["tool_call_id"] == assistant_msg["tool_calls"][0]["id"]


class TestNormalizeForSendPairing:
    def test_pairing_repaired_before_send(self):
        messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "hi"},
            _assistant_with_calls("a"),
        ]
        out = normalize_for_send(messages)
        assert any(m["role"] == "tool" and m["tool_call_id"] == "a" for m in out)


# ==================================================================
# 发送边界角色归一（message_schema.normalize_roles）
# ==================================================================

class TestNormalizeMessageRoles:
    def test_head_system_preserved(self) -> None:
        """头部连续 system 块（stable/context 提示词分层）保持不变。"""
        msgs = [
            {"role": "system", "content": "人设与工具提示"},
            {"role": "system", "content": "便签上下文"},
            {"role": "user", "content": "你好"},
        ]
        result = normalize_roles(msgs)
        assert [m["role"] for m in result] == ["system", "system", "user"]

    def test_mid_conversation_system_becomes_user(self) -> None:
        """首个非 system 之后的 system 注入转为 user，内容与顺序不变。"""
        msgs = [
            {"role": "system", "content": "提示词"},
            {"role": "user", "content": "你好"},
            {"role": "assistant", "content": "内心独白…"},
            {"role": "system", "content": "[系统提示] 你刚才的文字是内心独白"},
            {"role": "system", "content": "[系统] 执行上下文"},
        ]
        result = normalize_roles(msgs)
        assert [m["role"] for m in result] == [
            "system", "user", "assistant", "user", "user",
        ]
        # 内容与顺序不变
        assert result[3]["content"] == "[系统提示] 你刚才的文字是内心独白"
        assert result[4]["content"] == "[系统] 执行上下文"

    def test_tool_messages_untouched(self) -> None:
        """assistant.tool_calls 与 tool 结果消息原样保留。"""
        msgs = [
            {"role": "system", "content": "提示词"},
            {"role": "user", "content": "画图"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "tc1"}]},
            {"role": "tool", "tool_call_id": "tc1", "content": "{}"},
            {"role": "system", "content": "[后台任务完成] …"},
        ]
        result = normalize_roles(msgs)
        assert result[2]["tool_calls"] == [{"id": "tc1"}]
        assert result[3]["role"] == "tool"
        assert result[4]["role"] == "user"

    def test_history_meta_messages_become_user(self) -> None:
        """DB 历史中的元消息（[已执行操作摘要] 等）在发送边界转为 user。"""
        msgs = [
            {"role": "system", "content": "提示词"},
            {"role": "user", "content": "帮我搜索"},
            {"role": "assistant", "content": "好的"},
            {"role": "system", "content": "[已执行操作摘要] 本轮共执行 1 次工具"},
            {"role": "user", "content": "结果呢"},
        ]
        result = normalize_roles(msgs)
        assert [m["role"] for m in result] == [
            "system", "user", "assistant", "user", "user",
        ]

    def test_input_not_mutated(self) -> None:
        """输入消息 dict 不被修改（转换产生新 dict）。"""
        original = {"role": "system", "content": "中途注入"}
        msgs = [{"role": "user", "content": "你好"}, original]
        result = normalize_roles(msgs)
        assert original["role"] == "system"
        assert result[1] is not original

    def test_all_system_preserved(self) -> None:
        """全 system 列表（纯提示词场景）整体保持。"""
        msgs = [{"role": "system", "content": "a"}, {"role": "system", "content": "b"}]
        assert [m["role"] for m in normalize_roles(msgs)] == ["system", "system"]

    def test_no_system_unchanged(self) -> None:
        msgs = [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}]
        assert normalize_roles(msgs) == msgs

    def test_empty_list(self) -> None:
        assert normalize_roles([]) == []


class TestIsGenuineUserMessage:
    """真用户原话判定：到达标签存在 + 平台事件/推送排除。"""

    def test_plain_user_message_with_arrival_tags(self) -> None:
        msg = {"role": "user", "content": "[time:2026年10月08日13时04分50秒][uid:123][channel:qq] 你好"}
        assert is_genuine_user_message(msg) is True

    def test_message_without_arrival_tags_rejected(self) -> None:
        """机器生成的 user 角色消息（无到达标签）不算用户原话。"""
        assert is_genuine_user_message({"role": "user", "content": "自主操作提示"}) is False

    def test_non_user_role_rejected(self) -> None:
        assert is_genuine_user_message({"role": "assistant", "content": "[uid:123] x"}) is False

    def test_empty_content_rejected(self) -> None:
        assert is_genuine_user_message({"role": "user", "content": ""}) is False

    def test_platform_event_kind_excluded(self) -> None:
        """群通知（kind=event）经渠道到达且带 uid 标签，但不是用户请求。"""
        msg = {
            "role": "user",
            "content": "[time:2026年10月08日13时04分50秒][channel:qq][session_id:110]"
                       "[message_id:1966659fec4a462c][group_id:110][uid:2457978041]"
                       "[name:2457978041][kind:event](新成员 2457978041 加入了群聊)",
        }
        assert is_genuine_user_message(msg) is False

    def test_notification_and_system_kind_excluded(self) -> None:
        for kind in ("notification", "system"):
            msg = {"role": "user", "content": f"[time:2026年10月08日][uid:1][channel:qq][kind:{kind}] 推送"}
            assert is_genuine_user_message(msg) is False

    def test_kind_marker_beyond_head_window_still_excluded(self) -> None:
        """完整解析长元数据前缀中的事件类型。"""
        long_name = "风" * 500
        tags = "[time:2026年10月08日13时04分50秒][channel:qq][session_id:1104224649]" \
               "[message_id:eb24e9ea1ccf42f8][group_id:1104224649][uid:1608497969]" \
               f"[name:{long_name}]"
        assert len(tags) > 200
        msg = {"role": "user", "content": f"{tags}[kind:event](成员 1608497969 撤回了一条消息)"}
        assert is_genuine_user_message(msg) is False

    def test_body_and_quoted_kind_are_not_envelope_metadata(self) -> None:
        for body in ("请解释 [kind:event] 标签", "[reply_to:old] [kind:system]\n这是用户回复"):
            assert is_genuine_user_message({"role": "user", "content": "[uid:123]" + body})
        assert not is_genuine_user_message({"role": "user", "content": "[说明] 正文里的 [uid:123]"})
        assert not is_genuine_user_message({"role": "user", "content": "[push:worker][time:now] 后台任务完成"})


def test_sensitive_result_marker_is_internal_and_does_not_change_model_content() -> None:
    messages = [
        {"role": "assistant", "content": "", "tool_calls": [{
            "id": "temporary", "function": {"name": "absent_tool", "arguments": "{}"},
        }]},
        {"role": "tool", "tool_call_id": "temporary", "content": '{"password":"temporary-secret"}',
         "_sensitive_result": True},
    ]
    sent = normalize_for_send(messages)
    assert sent[1]["content"] == messages[1]["content"]
    assert "_sensitive_result" not in sent[1]
    assert messages[1]["_sensitive_result"] is True


def test_pair_diagnostics_preserve_order_and_require_later_results():
    from agent.context.message_schema import orphan_tool_call_ids
    messages = [
        {"role": "tool", "tool_call_id": "earlier"},
        {"role": "assistant", "tool_calls": [{"id": "earlier"}, {"id": "good"}, {"id": "missing"}, {"id": ""}]},
        {"role": "tool", "tool_call_id": "good"},
        {"role": "assistant", "tool_calls": [{"id": "later"}]},
    ]
    assert orphan_tool_call_ids(messages) == ["earlier", "missing", "later"]
