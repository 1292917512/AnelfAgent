"""判断自检使用的合成样例及可验证的图像事实。

模型看到：固定的模拟工单或仅含单色矩形的合成图片。
Token：仅显式推理测试提交所选样例，每个样例一次请求。
缓存：不读取用户数据或聊天上下文。
"""
from __future__ import annotations

import base64
import io
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Literal

from PIL import Image, ImageDraw

from agent.judgment.types import (
    BoxAnswer,
    BoxQuestion,
    ChoiceAnswer,
    ChoiceQuestion,
    EntryValue,
    JudgmentReport,
    NoulAnswer,
    NoulQuestion,
    Question,
    ScoreAnswer,
    ScoreQuestion,
)

ProbeCase = Literal["text", "single", "multi", "box"]
_RECT = (96, 112, 335, 351)
_SIDE = 448
_COLORS: dict[str, EntryValue] = {"red": "Red", "blue": "Blue", "green": "Green"}


@lru_cache(maxsize=2)
def _picture(color: str) -> str:
    image = Image.new("RGB", (_SIDE, _SIDE), "white")
    ImageDraw.Draw(image).rectangle(_RECT, fill=color)
    stream = io.BytesIO()
    image.save(stream, "PNG")
    return "data:image/png;base64," + base64.b64encode(stream.getvalue()).decode("ascii")


@dataclass(frozen=True)
class ProbeSample:
    state: str
    questions: dict[str, Question]
    images: tuple[str, ...] = ()
    colors: dict[str, str] = field(default_factory=dict)

    def error(self, report: JudgmentReport) -> str:
        if report.missing or self.questions.keys() != report.answers.keys():
            return "自检未收到全部题目的有效答案"
        if "is_repeat" in self.questions:
            repeat, team, severity = (report.answers[key] for key in ("is_repeat", "team", "severity"))
            if not isinstance(repeat, NoulAnswer) or repeat.noul <= 0.5:
                return "未识别出样例工单中的重复反馈"
            if not isinstance(team, ChoiceAnswer) or team.choice != "engineering":
                return "样例中的导出故障未分派给工程团队"
            if not isinstance(severity, ScoreAnswer) or severity.score < 1:
                return "样例中的功能故障被判为轻微外观问题"
        for key, color in self.colors.items():
            answer = report.answers[key]
            if not isinstance(answer, ChoiceAnswer) or answer.choice != color:
                return "图片颜色判断与合成样图不符"
        if "target" in self.questions:
            target, present = report.answers["target"], report.answers["present"]
            if not isinstance(present, NoulAnswer) or present.noul <= 0.5 or not isinstance(target, BoxAnswer):
                return "未识别出样图中的目标"
            box = target.box
            left, top, right, bottom = (edge / _SIDE for edge in _RECT)
            intersection = max(0, min(right, box.right) - max(left, box.left)) * max(
                0, min(bottom, box.bottom) - max(top, box.top))
            union = (right - left) * (bottom - top) + (box.right - box.left) * (box.bottom - box.top) - intersection
            if intersection / union < 0.5:
                return "定位框与已知目标的交并比低于 0.5"
        return ""


def probe_sample(case: ProbeCase) -> ProbeSample:
    if case == "text":
        return ProbeSample("用户反馈：导出按钮点击后一直转圈，换了浏览器也无法导出，没有其他导出办法。这已经是我第三次报这个问题，请交给工程团队排查。", {
            "severity": ScoreQuestion(instructions="这个问题的严重程度？",
                                      criteria=["表面问题，不影响使用", "功能受损但有替代方案", "阻塞问题，无法继续使用"]),
            "is_repeat": NoulQuestion(instructions="用户是否在重复反馈同一个问题？"),
            "team": ChoiceQuestion(instructions="应该由哪个团队处理？",
                                   criteria={"engineering": "缺陷与故障排查", "support": "使用咨询与安抚", "billing": "费用与订单"}),
        })
    if case == "box":
        return ProbeSample("Inspect the supplied image.", {
            "present": NoulQuestion(instructions="Is a solid red rectangle visible?"),
            "target": BoxQuestion(instructions="Locate the solid red rectangle."),
        }, (_picture("red"),))
    colors = {"first": "red", "second": "blue"} if case == "multi" else {"first": "red"}
    return ProbeSample("Inspect the images in the supplied order.", {
        key: ChoiceQuestion(instructions=f"What color is the filled rectangle in the {key} image?", criteria=_COLORS.copy())
        for key in colors
    }, tuple(_picture(color) for color in colors.values()), colors)
