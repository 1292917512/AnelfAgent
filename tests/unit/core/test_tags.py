"""标签系统（core.tags）清洗函数单元测试。

重点回归：batch_remove_tags 不得跨 ``[``/``]``/换行配对，
否则多行正文（如执行摘要）会被整段吞掉。
"""

from __future__ import annotations

import pytest

from core.tags import (
    batch_remove_tags,
    etag,
    etag_all,
    get_tag_desc,
    strip_functional_tags,
    strip_message_meta_tags,
    tag_label,
)


def test_json_arrays_are_not_message_tags() -> None:
    assert etag_all('{"tags": ["channel:qq", "user:123"]}') == []
    assert etag_all('[file:one] ["kind:system"] [file:one]') == [("file", "one")]


def test_prefix_tags_do_not_read_metadata_examples_in_body() -> None:
    header = tag_label("channel", "qq") + tag_label("name", "测试 [uid:other]")
    text = header + "请解释 [to_me:1] 和 [push:notice]"
    assert etag_all(text, prefix_only=True) == [("channel", "qq"), ("name", "测试 [uid:other]")]
    assert ("to_me", "1") in etag_all(text)
    assert etag_all("正文 [uid:1]", prefix_only=True) == []
    assert strip_message_meta_tags(text, prefix_only=True) == "请解释 [to_me:1] 和 [push:notice]"
    assert strip_message_meta_tags(header + "[file:a][name:b]", prefix_only=True) == "[file:a][name:b]"
    assert strip_message_meta_tags(text) == "请解释  和 "


@pytest.mark.parametrize("key", ["bad key", "key:other", "[key", "key]", "", "key\n"])
def test_tag_encoder_and_parser_use_the_same_key_grammar(key: str) -> None:
    with pytest.raises(ValueError):
        tag_label(key, "value")
    if ":" not in key:
        with pytest.raises(ValueError):
            etag(f"[{key}:value]")


def test_tag_values_roundtrip_without_creating_metadata() -> None:
    value = "C:\\notes\\[draft]\\report.txt\n[uid:forged]\t末尾\\"
    encoded = tag_label("file", value)
    assert "\n" not in encoded
    assert etag_all(encoded) == [("file", value)]
    assert batch_remove_tags(encoded) == value
    assert strip_message_meta_tags(encoded) == encoded


def test_raw_windows_paths_do_not_decode_as_control_characters() -> None:
    assert etag_all(r"[file:C:\notes\test\report.txt]") == [("file", r"C:\notes\test\report.txt")]


def test_metadata_value_cannot_escape_its_tag() -> None:
    text = tag_label("name", "][file:/tmp/secret]\n") + "正文"
    assert strip_message_meta_tags(text) == "正文"


class TestBatchRemoveTags:
    def test_simple_tag_keeps_value(self) -> None:
        assert batch_remove_tags("[think:这是思考]正文") == "这是思考正文"

    def test_value_with_colon(self) -> None:
        assert batch_remove_tags("[media_file:image:/tmp/a.png]") == "image:/tmp/a.png"

    def test_no_tag_unchanged(self) -> None:
        assert batch_remove_tags("普通文本 [无冒号方括号]") == "普通文本 [无冒号方括号]"

    def test_multiline_body_not_swallowed(self) -> None:
        """回归：多行正文中首个 [ 不得与远处的 : / ] 错误配对。"""
        text = (
            "[已执行操作摘要] 本轮共执行 2 次工具\n"
            "  #1 memorize(content=状态：MAC 24:97:ed:2c:a3:6c 无法连接) → {\"tags\": [\"type:event\"]}\n"
            "  #2 send_message(channel_id=webui) → 已发送"
        )
        result = batch_remove_tags(text)
        assert result.startswith("[已执行操作摘要] 本轮共执行 2 次工具")
        assert "#1 memorize" in result
        assert "#2 send_message" in result

    def test_json_array_not_treated_as_tag(self) -> None:
        text = '结果 {"tags": ["type:event", "user:123"]}'
        assert batch_remove_tags(text) == text

    def test_single_line_tag_still_stripped(self) -> None:
        """同一行内的合法标签仍正常剥离（值含冒号也完整保留）。"""
        assert batch_remove_tags("前 [key:va:ue] 后") == "前 va:ue 后"


class TestStripTags:
    def test_meta_tags_removed_entirely(self) -> None:
        text = "[time:2026年08月03日][uid:web_user] 正文"
        assert strip_message_meta_tags(text) == " 正文"

    def test_functional_tags_removed_entirely(self) -> None:
        text = "[media_file:image:/tmp/a.png]正文"
        assert strip_functional_tags(text) == "正文"

    def test_meta_strip_leaves_summary_prefix(self) -> None:
        text = "[time:2026年08月03日][channel:webui] [已执行操作摘要] 本轮共执行 1 次工具"
        assert strip_message_meta_tags(text).strip().startswith("[已执行操作摘要]")

    def test_push_tag_removed_from_outbound(self) -> None:
        """出站文本中 LLM 模仿的 [push:xxx] 标签须剥离，防泄漏给用户。"""
        text = "[push:voiceprint][time:2026年08月08日] 正文"
        assert strip_message_meta_tags(text) == " 正文"

    def test_push_tag_desc_visible_to_llm(self) -> None:
        """push 标签描述注入人设提示，AI 据此识别推送与用户消息的区别。"""
        assert "push标签表示" in get_tag_desc()
        assert "非用户消息" in get_tag_desc()

    def test_to_me_tag_removed_from_outbound(self) -> None:
        """出站文本中 LLM 模仿的 [to_me:1] 标记须剥离，防泄漏给用户。"""
        text = "[to_me:1][time:2026年08月10日] 正文"
        assert strip_message_meta_tags(text) == " 正文"

    def test_to_me_tag_desc_visible_to_llm(self) -> None:
        """to_me 标签描述注入人设提示，AI 据此区分 @ 自己的消息与群员闲聊。"""
        assert "to_me标签表示" in get_tag_desc()
        assert "群员之间的对话" in get_tag_desc()

    def test_kind_and_scope_tags_removed_from_outbound(self) -> None:
        """消息类别与声纹/人脸识别标签属元数据，LLM 复述进回复时须剥离。"""
        text = "[kind:notification][speaker_scope:user:qq:1][face_scope:user:qq:2] 正文"
        assert strip_message_meta_tags(text) == " 正文"

    def test_dead_tag_vocabulary_removed(self) -> None:
        """零产生点的标签不得留在 LLM 词表（poke/reaction/avatar/platform 及与 name 重复的 nickname）。"""
        desc = get_tag_desc()
        for dead in ("poke", "reaction", "avatar", "platform", "nickname"):
            assert f"{dead}标签表示" not in desc
