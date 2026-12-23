"""工具结果预算截断。

根据当前模型的上下文窗口动态计算工具结果的大小预算：
- 单条结果预算：窗口字符数的 15%（clamp 到 [8K, 100K]）
- 整轮结果预算：窗口字符数的 30%（clamp 到 [16K, 200K]）

小窗口模型自动收紧预算，防止大结果撑爆上下文；
关键工具（pinned）的结果不截断，避免丢失核心交互信息。

模型可见：批量工具说明只展示完整定义，超预算的名称列入 omitted_methods。
Token 影响：沿用单条和整轮预算，不重复返回部分参数。
缓存影响：仅调整当前工具回执，不改变已有工具定义和历史消息。
"""
from __future__ import annotations

import json
from dataclasses import dataclass

from core.tool_results import parse_tool_result_json

_CHARS_PER_TOKEN = 4
_PER_RESULT_WINDOW_FRACTION = 0.15
_PER_TURN_WINDOW_FRACTION = 0.30

_MIN_RESULT_CHARS = 8_000
_MAX_RESULT_CHARS = 100_000
_MIN_TURN_CHARS = 16_000
_MAX_TURN_CHARS = 200_000

# 静态兜底预算（无法获取模型窗口时使用，与历史行为一致）
_FALLBACK_RESULT_CHARS = 8_000
_FALLBACK_TURN_CHARS = 24_000

# 关键工具：结果永不截断（交互确认类结果通常很短且必须完整）
PINNED_TOOLS = frozenset({
    "send_message", "end_reply", "schedule_reply",
})


@dataclass(frozen=True)
class ResultBudget:
    """一次思维会话的工具结果预算。"""

    per_result_chars: int
    per_turn_chars: int


def _clamp(value: float, low: int, high: int) -> int:
    return max(low, min(int(value), high))


def budget_for_context_window(context_length: int) -> ResultBudget:
    """按模型上下文窗口（tokens）计算结果预算。"""
    if context_length <= 0:
        return ResultBudget(_FALLBACK_RESULT_CHARS, _FALLBACK_TURN_CHARS)
    window_chars = context_length * _CHARS_PER_TOKEN
    return ResultBudget(
        per_result_chars=_clamp(
            window_chars * _PER_RESULT_WINDOW_FRACTION,
            _MIN_RESULT_CHARS, _MAX_RESULT_CHARS,
        ),
        per_turn_chars=_clamp(
            window_chars * _PER_TURN_WINDOW_FRACTION,
            _MIN_TURN_CHARS, _MAX_TURN_CHARS,
        ),
    )


def resolve_result_limit(tool_name: str, budget: ResultBudget) -> int:
    """解析单个工具的结果字符上限（pinned 工具返回 0 表示不截断）。"""
    if tool_name in PINNED_TOOLS:
        return 0
    return budget.per_result_chars


def fit_method_details(output: str, limit: int) -> str | None:
    """按最终额度整体取舍方法，跳过过大项后仍尝试后续项。"""
    payload = parse_tool_result_json(output)
    if not isinstance(payload, dict) or not isinstance(details := payload.get("method_details"), list):
        return None
    if not all(isinstance(item, dict) and isinstance(item.get("name"), str) for item in details):
        return None
    kept: list[dict] = []
    omitted = [item["name"] for item in details]
    payload.update(method_details=kept, omitted_methods=omitted)
    # 先预留所有名称。把名称换成完整定义后，两组数组的分隔符总数只会减少。
    remaining = limit - len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
    if remaining < 0:
        return json.dumps({"_truncated": True, "hint": "方法列表超出余额，请分批查询。"}, ensure_ascii=False)
    for item in details:
        size = len(json.dumps(item, ensure_ascii=False, separators=(",", ":")))
        cost = size - len(json.dumps(item["name"], ensure_ascii=False))
        if cost <= remaining:
            kept.append(item)
            omitted.remove(item["name"])
            remaining -= cost
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
