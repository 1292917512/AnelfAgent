"""检索窗口保留证据、原文位置与字符预算。"""

import re

import pytest

from core.text_passage import matching_span, passage_around, select_passage


@pytest.mark.parametrize("term", ["目标证据", "needle", "İstanbul"])
def test_tail_evidence_and_source_offsets(term: str) -> None:
    text = "无关内容\n" * 180 + f"结论：{term}，需要保留。\n" + "附录\n" * 60
    passage = select_passage(text, [term], max_chars=90)
    assert term in passage.text
    assert len(passage.text) <= 90
    assert text[passage.start:passage.end] in passage.text
    assert passage.start > 0


def test_distinct_terms_beat_repeated_noise() -> None:
    text = "alpha " * 150 + "\n" + "padding " * 100 + "\nalpha beta gamma\n"
    passage = select_passage(text, ["alpha", "beta", "gamma"], max_chars=70)
    assert "alpha beta gamma" in passage.text


def test_priority_window_drops_expired_terms_and_breaks_ties_by_coverage() -> None:
    text = "A A A" + " " * 50 + "w x y z" + " " * 50 + "A x y"
    span = matching_span(re.finditer("[A-Za-z]", text), max_chars=12, preferred=frozenset({"a"}))
    assert span == (len(text) - 5, len(text))


def test_window_never_discards_match_to_align_lines() -> None:
    text = "header\n" + "x" * 800 + "needle\n" + "tail\n" * 50
    start = text.index("needle")
    passage = passage_around(text, start, start + 6, max_chars=40)
    assert "needle" in passage.text
    assert passage.text.startswith("…")
    assert len(passage.text) <= 40


def test_window_preserves_complete_boundary_lines_and_reuses_space() -> None:
    text = "标题\n问题及背景\n答案在这里\n" + "附注\n" * 12
    start = text.index("问题")
    passage = passage_around(text, start, start + 2, max_chars=16)
    assert passage.text == "标题\n问题及背景\n答案在这里…"
    assert passage.line_range(text, 10) == (10, 12)

    text = "多余的前一段说明\n申请条件\n审批通过\n结论"
    start = text.index("申请")
    passage = passage_around(text, start, start + 2, max_chars=15)
    assert passage.text == "…申请条件\n审批通过\n结论"
    assert passage.line_range(text, 1) == (2, 4)


def test_short_text_and_no_literal_match() -> None:
    assert select_passage("完整原文", ["原文"]).text == "完整原文"
    text = "原文" * 500
    passage = select_passage(text, ["无字面匹配"], max_chars=50)
    assert passage.start == 0
    assert passage.text.endswith("…")
    assert len(passage.text) <= 50
    assert "原文" in select_passage("\n \n" + text, [], max_chars=50).text


def test_oversized_match_stays_bounded() -> None:
    text = "x" * 1000
    passage = passage_around(text, 0, 900, max_chars=30)
    assert passage.start == 0
    assert len(passage.text) <= 30


@pytest.mark.parametrize(("text", "lines"), [
    ("", (7, 7)), ("标题\n", (7, 7)), ("a\nb\n", (7, 8)), ("a" * 130 + "\nb\nc\n", (8, 9)),
])
def test_line_range_tracks_only_the_visible_source(text: str, lines: tuple[int, int]) -> None:
    passage = select_passage(text, ("b",), max_chars=50)
    assert passage.line_range(text, 7) == lines


def test_passage_keeps_adjacent_qualification_and_original_text() -> None:
    evidence = "约束：不要对所有站点启用代理。\nssh_exec 默认直连，仅在调用参数明确要求时使用代理。"
    text = "背景信息\n" * 100 + evidence + "\n其他内容\n" * 100
    passage = select_passage(text, ["ssh_exec"], max_chars=250)
    assert evidence in passage.text
    assert passage.text.startswith("…") and passage.text.endswith("…")
