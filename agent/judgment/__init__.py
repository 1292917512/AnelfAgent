"""判断能力 — 结构化文本、图片判断和 Box 定位的统一通道。

为 AI 与系统代码提供"可编程常识"原语：输入 state + 类型化问题，
输出带概率分布与置信度的类型化答案。选定判断模型后走 System One
原生评判（云端与本地共用，密钥可选）。图像请求只经过具备相应能力的
原生模型；自动选择的纯文本请求可按策略回退普通聊天模型。

AI 调用面：judge 评判，list_judgment_models/configure_judgment/test_judgment_model 管理；
系统调用面：``get_judgment_engine().judge(state, questions)``；
治理面：模型目录 judgment.json，策略走 judgment/core 统一配置组。
"""
from __future__ import annotations

from agent.judgment import configs  # noqa: F401  导入即注册统一配置面
from agent.judgment.engine import JudgmentEngine, get_judgment_engine
from agent.judgment.types import (
    Answer,
    BoxAnswer,
    BoxCoordinates,
    BoxQuestion,
    ChoiceAnswer,
    ChoiceQuestion,
    EntryValue,
    JsonValue,
    JudgmentError,
    JudgmentReport,
    JudgmentSource,
    JudgmentUsage,
    NoulAnswer,
    NoulCriteria,
    NoulQuestion,
    Question,
    ScoreAnswer,
    ScoreQuestion,
    compute_confidence,
    parse_questions,
)
from core.entity import EntityRegistry

# 分组排序权重：0-9 输出思维段（thinking=1 之后）
EntityRegistry.register_group_order("judgment", 2)

__all__ = [
    "Answer",
    "BoxAnswer",
    "BoxCoordinates",
    "BoxQuestion",
    "ChoiceAnswer",
    "ChoiceQuestion",
    "EntryValue",
    "JsonValue",
    "JudgmentEngine",
    "JudgmentError",
    "JudgmentReport",
    "JudgmentSource",
    "JudgmentUsage",
    "NoulAnswer",
    "NoulCriteria",
    "NoulQuestion",
    "Question",
    "ScoreAnswer",
    "ScoreQuestion",
    "compute_confidence",
    "get_judgment_engine",
    "parse_questions",
]
