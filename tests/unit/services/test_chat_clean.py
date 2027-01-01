"""聊天历史展示清洗（services.chat.clean_message_for_display）单元测试。

重点回归：执行摘要正文含冒号/JSON 数组时，
kind 判定与内容完整性不被标签剥离正则破坏。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from agent.messages.media import media_reference
from core.path import ConfigPaths, upload_url_for
from core.tags import tag_label
from services.chat import clean_message_for_display


def test_history_preserves_client_message_identity() -> None:
    result = clean_message_for_display({
        "id": 12, "role": "user",
        "content": "[time:2026-10-09][message_id:client-id][channel:webui] Hello",
    })
    assert result["cid"] == "client-id"
    assert result["content"] == "Hello"


def test_assistant_content_does_not_claim_a_user_message_identity() -> None:
    result = clean_message_for_display({"role": "assistant", "content": "[message_id:client-id] Done"})
    assert "cid" not in result


def test_user_uploads_survive_reload_without_exposing_local_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "uploads"
    monkeypatch.setattr(ConfigPaths, "UPLOAD_DIR", str(root))
    path = (root / "image" / "a[1].png").as_posix()
    image = media_reference("image", path)
    audio = upload_url_for("audio", "b.mp3")
    content = "\n".join([
        tag_label("message_id", "test-id"), "示例", tag_label("file", path),
        image, media_reference("audio", audio), media_reference("image", "https://example.test/private"),
    ])
    result = clean_message_for_display({"role": "user", "content": content})
    assert result["cid"] == "test-id" and result["content"] == "示例"
    assert result["attachments"] == [
        {"media_type": "image", "url": upload_url_for("image", "a[1].png"), "caption": "a[1].png"},
        {"media_type": "audio", "url": audio, "caption": "b.mp3"},
    ]
    assert clean_message_for_display({"role": "user", "content": image})["attachments"] == result["attachments"][:1]
    for text in ("example: " + image, image + "\nexample", media_reference("image", "/api/other/secret")):
        assert "attachments" not in clean_message_for_display({"role": "user", "content": text})
    assert "attachments" not in clean_message_for_display({"role": "assistant", "content": image})

_SUMMARY = (
    "[time:2026年08月03日20时39分22秒][uid:web_user][channel:webui] "
    "[已执行操作摘要] 本轮共执行 3 次工具\n"
    "  #1 memorize(content=【NAS .38更新】主人决定暂不折腾，状态：MAC 24:97:ed:2c:a3:6c 无法连接, "
    "tags=type:event,user:1292917512, importance=0.8) → "
    '{"ok": true, "id": 6330, "tags": ["type:event", "user:1292917512"]}\n'
    "  #2 send_message(channel_id=webui, target_id=web_user) → 已发送 -> web_user\n"
    "  #3 end_reply(reason=已回复主人) → {\"ok\": true, \"action\": \"end_reply\"}"
)


class TestCleanMessageKind:
    def test_tool_summary_kind_detected(self) -> None:
        result = clean_message_for_display({"role": "system", "content": _SUMMARY})
        assert result["kind"] == "tool_summary"

    def test_tool_summary_content_intact(self) -> None:
        """回归：正文中的 MAC 冒号/JSON tags 数组不得吞掉摘要前缀与条目。"""
        result = clean_message_for_display({"role": "system", "content": _SUMMARY})
        content = result["content"]
        assert content.startswith("[已执行操作摘要] 本轮共执行 3 次工具")
        assert "#1 memorize" in content
        assert "#2 send_message" in content
        assert "#3 end_reply" in content
        assert "24:97:ed:2c:a3:6c" in content

    def test_tool_summary_structured_entries(self) -> None:
        """tool_summary 消息附结构化条目：前端不再解析 prose。"""
        result = clean_message_for_display({"role": "system", "content": _SUMMARY})
        summary = result["summary"]
        assert summary["count"] == 3
        calls = [e["call"] for e in summary["entries"]]
        assert any(c.startswith("memorize(") for c in calls)
        assert any(c.startswith("send_message(") for c in calls)
        assert any(c.startswith("end_reply(") for c in calls)
        memorize = next(e for e in summary["entries"] if e["call"].startswith("memorize("))
        # 参数正文自带冒号与 JSON 数组，result 仍取行末 → 之后的内容
        assert memorize["result"].startswith('{"ok": true')
        send = next(e for e in summary["entries"] if e["call"].startswith("send_message("))
        assert send["result"] == "已发送 -> web_user"

    def test_system_notice_kind(self) -> None:
        result = clean_message_for_display({"role": "system", "content": "[系统] 计划已完成"})
        assert result["kind"] == "system_notice"

    def test_execution_steps_kind(self) -> None:
        result = clean_message_for_display({"role": "system", "content": "[执行步骤]\n1. 检索记忆"})
        assert result["kind"] == "system_notice"

    def test_plain_message_no_kind(self) -> None:
        result = clean_message_for_display({"role": "assistant", "content": "普通回复"})
        assert "kind" not in result
        assert "summary" not in result
        assert result["content"] == "普通回复"

    def test_meta_tags_stripped_from_summary(self) -> None:
        result = clean_message_for_display({"role": "system", "content": _SUMMARY})
        assert "[time:" not in result["content"]
        assert "[uid:" not in result["content"]


class TestCleanMessageTs:
    def test_ts_ns_seconds_to_epoch(self) -> None:
        result = clean_message_for_display({"role": "user", "content": "hi", "ts_ns": 1785900000})
        assert result["ts"] == 1785900000
        assert result["timestamp"]

    def test_ts_ns_nanoseconds_to_epoch(self) -> None:
        result = clean_message_for_display({"role": "user", "content": "hi", "ts_ns": 1785900000_000_000_000})
        assert result["ts"] == 1785900000

    def test_missing_ts_ns_no_ts(self) -> None:
        result = clean_message_for_display({"role": "user", "content": "hi"})
        assert "ts" not in result
        assert "timestamp" not in result
