"""普通模型回退通道 — 用聊天模型完成与 TypeSafe 同构的结构化判断。

提示词携带与原生通道相同的问题定义（id 除外），要求严格 JSON 输出；
解析后由本地合成最终答案：概率归一化、置信度按 TypeSafe 同公式
(n·p−1)/(n−1) 计算、Score 位置按概率加权。单题解析失败不拖垮整批——
成功答案照出、失败 id 记入报告 missing。

Model Experience：格式无效时要求模型重发合法 JSON，不根据残缺输出猜测裁决。
Token 影响：仅无效响应最多增加一次内部调用，共用原等待预算。
缓存影响：只改变内部判断请求，不触碰主对话稳定前缀。
"""
from __future__ import annotations

import asyncio
import json
import math
import time
from typing import Any, Dict, List, Tuple

from agent.judgment.types import (
    Answer,
    ChoiceAnswer,
    ChoiceQuestion,
    JsonValue,
    JudgmentError,
    JudgmentUsage,
    NoulAnswer,
    NoulQuestion,
    Question,
    ScoreAnswer,
    ScoreQuestion,
    compute_confidence,
    question_payload,
)
from core.log import log
from core.tool_errors import ErrorCause

_SYSTEM_PROMPT = """你是结构化判断引擎。针对给定 state（被评判的内容）与 questions（问题定义），逐题独立评判，只输出 JSON。

题型与答案格式：
- choice：从 criteria 的选项键中选最合适的一项。输出 {"choice": "选项键", "probabilities": {"选项键": 概率}}——每个选项都要给概率，总和为 1。
- score：criteria 是有序等级数组（序号从 0 起）。输出 {"probabilities": {"等级序号字符串": 概率}}——每一级都要给概率，总和为 1。
- noul：判断命题是否成立。输出 {"noul": 概率}——1 表示确定成立，0 表示确定不成立。

纪律：
- 逐题独立评判，各题答案互不参照
- 概率如实反映不确定性：拿不准就把概率摊开，不要硬凑峰值
- criteria 中选项/等级的描述（含结构化对象）是评判依据，仔细对照
- 只输出一个 JSON 对象：{"answers": {"<问题id>": {...答案...}}}，不要输出任何其他文字"""


async def judge_via_llm(
    *,
    state: JsonValue,
    questions: Dict[str, Question],
    model_id: str,
    effort: str,
    timeout: float,
    purpose: str = "judgment",
) -> Tuple[Dict[str, Answer], List[str], str, JudgmentUsage]:
    """经聊天模型批量评判，返回（答案字典, 缺失 id 列表, 实际模型名, 用量）。"""
    from agent.llm import get_llm_manager

    manager = get_llm_manager()
    client = None
    if model_id:
        client = manager.get_enabled_client(model_id)
        if client is None:
            log(f"回退判断模型不可用，走默认链: {model_id}", "DEBUG", tag="判断")
    messages = [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": _render_user_message(state, questions)},
    ]
    deadline = time.monotonic() + timeout
    usage = JudgmentUsage()
    for attempt in range(2):
        remaining = min(timeout, deadline - time.monotonic())
        if remaining <= 0:
            raise JudgmentError("回退判断等待预算已用尽", cause=ErrorCause.TIMEOUT, retryable=True)
        try:
            async with asyncio.timeout(remaining):
                result = await manager.chat_with_fallback(
                    messages,
                    options={"reasoning_effort": effort} if effort else None,
                    client=client,
                    max_retries=1,
                    timeout=remaining,
                    purpose=purpose,
                )
        except TimeoutError as exc:
            raise JudgmentError("回退判断等待预算已用尽", cause=ErrorCause.TIMEOUT, retryable=True) from exc
        if result.usage is not None:
            usage.input_tokens += result.usage.prompt_tokens
            usage.output_tokens += result.usage.completion_tokens
        try:
            answers, missing = _parse_answers(_extract_json(result.content or ""), questions)
            if not answers:
                raise JudgmentError("回退通道输出无法解析为有效答案", cause=ErrorCause.INTERNAL, retryable=True)
        except JudgmentError:
            if attempt:
                raise
            messages.append({"role": "assistant", "content": result.content or ""})
            messages.append({"role": "user", "content": "上一条响应格式无效。请重新逐题判断，只输出完整、合法的 JSON 对象；"
                             "确保所有括号闭合，answers 包含所需答案，不要解释。"})
        else:
            return answers, missing, result.model or "", usage
    raise AssertionError("判断重试必须返回结果或抛出格式错误")


def _render_user_message(state: JsonValue, questions: Dict[str, Question]) -> str:
    question_defs = {qid: question_payload(q) for qid, q in questions.items()}
    state_text = state if isinstance(state, str) else json.dumps(state, ensure_ascii=False, indent=2)
    return (
        f"state:\n{state_text}\n\n"
        f"questions:\n{json.dumps(question_defs, ensure_ascii=False, indent=2)}"
    )


def _extract_json(text: str) -> Dict[str, Any]:
    """从容错边界提取首个完整 JSON 对象（容忍首尾杂质文本）。"""
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        raise JudgmentError("回退通道输出不含 JSON", cause=ErrorCause.INTERNAL, retryable=True)
    try:
        data = json.loads(text[start:end + 1])
    except (json.JSONDecodeError, ValueError) as exc:
        raise JudgmentError(
            "回退通道输出 JSON 解析失败", cause=ErrorCause.INTERNAL, retryable=True
        ) from exc
    if not isinstance(data, dict):
        raise JudgmentError("回退通道输出不是 JSON 对象", cause=ErrorCause.INTERNAL, retryable=True)
    return data


def _parse_answers(
    data: Dict[str, Any], questions: Dict[str, Question]
) -> Tuple[Dict[str, Answer], List[str]]:
    raw_answers = data.get("answers")
    if not isinstance(raw_answers, dict):
        raise JudgmentError(
            "回退通道输出缺少 answers 对象", cause=ErrorCause.INTERNAL, retryable=True
        )
    answers: Dict[str, Answer] = {}
    missing: List[str] = []
    for qid, question in questions.items():
        raw = raw_answers.get(qid)
        if not isinstance(raw, dict):
            missing.append(qid)
            continue
        try:
            answers[qid] = _synthesize_answer(question, raw)
        except JudgmentError:
            missing.append(qid)
            log(f"回退答案解析失败（跳过该题）: {qid}", "DEBUG", tag="判断")
    return answers, missing


def _synthesize_answer(question: Question, raw: Dict[str, Any]) -> Answer:
    if isinstance(question, ChoiceQuestion):
        return _synthesize_choice(question, raw)
    if isinstance(question, ScoreQuestion):
        return _synthesize_score(question, raw)
    if isinstance(question, NoulQuestion):
        return _synthesize_noul(raw)
    raise JudgmentError(  # pragma: no cover - 判别联合已穷尽
        f"未知问题类型: {type(question)}", cause=ErrorCause.INTERNAL, retryable=False
    )


def _synthesize_choice(question: ChoiceQuestion, raw: Dict[str, Any]) -> ChoiceAnswer:
    probabilities = _normalize_probabilities(raw.get("probabilities"), list(question.criteria))
    peak = max(probabilities, key=probabilities.__getitem__)
    choice = raw.get("choice", peak)
    if not isinstance(choice, str) or probabilities.get(choice) != probabilities[peak]:
        raise JudgmentError("回退选项与概率分布不一致", cause=ErrorCause.INTERNAL, retryable=True)
    return ChoiceAnswer(
        choice=choice,
        probabilities=probabilities,
        confidence=compute_confidence(list(probabilities.values())),
    )


def _synthesize_score(question: ScoreQuestion, raw: Dict[str, Any]) -> ScoreAnswer:
    levels = [str(index) for index in range(len(question.criteria))]
    probabilities = _normalize_probabilities(raw.get("probabilities"), levels)
    score = sum(index * probabilities[str(index)] for index in range(len(levels)))
    return ScoreAnswer(
        score=round(score, 4),
        probabilities=probabilities,
        legend={str(i): level for i, level in enumerate(question.criteria)},
        confidence=compute_confidence(list(probabilities.values())),
    )


def _synthesize_noul(raw: Dict[str, Any]) -> NoulAnswer:
    value = raw.get("noul")
    return NoulAnswer(noul=_probability(value))


def _probability(value: Any) -> float:
    if (not isinstance(value, (int, float)) or isinstance(value, bool)
            or not 0 <= value <= 1 or not math.isfinite(value)):
        raise JudgmentError("答案概率需要 0–1 之间的有限数值", cause=ErrorCause.INTERNAL, retryable=True)
    return float(value)


def _normalize_probabilities(raw: Any, keys: List[str]) -> Dict[str, float]:
    """保留合法的稀疏分布并归一化；空分布与越界概率作为无效回答处理。"""
    raw_map = raw if isinstance(raw, dict) else {}
    values = {key: _probability(raw_map.get(key, 0.0)) for key in keys}
    total = sum(values.values())
    if total <= 0:
        raise JudgmentError("答案缺少有效概率分布", cause=ErrorCause.INTERNAL, retryable=True)
    return {key: round(values[key] / total, 4) for key in keys}
