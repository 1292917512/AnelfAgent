"""模型输出解析、工具事实配对与截断恢复。

Model Experience:
- 模型看到什么：仅含推理载体的 assistant 结果也进入当前执行链。
- token 影响：这类结果增加对应推理载体的轮内输入。
- 缓存影响：只追加执行链，不改稳定前缀。
"""


from __future__ import annotations

import re
from typing import TYPE_CHECKING, Dict, List, NamedTuple

from agent.channel.reply_policy import ReplyToolResult
from agent.context.message_schema import preserve_reasoning_fields
from agent.context.tool_pairing import latest_tool_results, tool_result_functions
from agent.mind.execution.state import ExecutionContext, RoundOutcome, RoundState
from agent.mind.tools.core import END_REPLY_TOOL_NAME
from agent.operation_results import operation_receipt
from core.log import log
from core.tool_results import parse_tool_result_json

if TYPE_CHECKING:
    from agent.llm import ChatResult, ToolCall


_MAX_OUTPUT_RECOVERY_LIMIT = 3


_PROMPT_MAX_OUTPUT_CONTINUE = (
    "[系统] 你的上一条输出达到了长度上限被截断。"
    "请直接从中断处继续，不要道歉、不要复述之前的内容；"
    "如果剩余工作较多，请拆分为更小的步骤逐步完成。"
)


def _handle_length_recovery(
        ctx: ExecutionContext,
        state: RoundState,
        result: "ChatResult",
) -> RoundOutcome:
    """输出被截断时先提示续写，再给一次拆分机会。

    截断轮的 tool_calls 参数可能不完整（JSON 断裂），一律丢弃不执行；
    恢复次数耗尽时同样跳过本轮 tool_calls 并提示拆分/结束。
    """

    if getattr(result, "finish_reason", "") != "length":
        state.max_output_recoveries = 0
        return RoundOutcome.PROCEED

    partial_text = _strip_think_blocks(result.content or "").strip()

    if state.max_output_recoveries < _MAX_OUTPUT_RECOVERY_LIMIT:
        state.max_output_recoveries += 1
        log(f"输出被 max_tokens 截断，注入续写提示 (第 {state.max_output_recoveries} 次)",
            "WARNING", tag="思维")
        if partial_text:
            ctx.tool_chain.append({"role": "assistant", "content": partial_text})
        ctx.tool_chain.append({"role": "system", "content": _PROMPT_MAX_OUTPUT_CONTINUE,
                               "_source": {"origin": "length_recovery"}})
        ctx.execution_steps.append(f"→ 第{state.iteration + 1}轮: 输出截断，已注入续写提示")
        state.iteration += 1
        return RoundOutcome.CONTINUE

    if state.max_output_recoveries > _MAX_OUTPUT_RECOVERY_LIMIT:
        state.completion_reason = "failed"
        ctx.execution_steps.append(f"→ 第{state.iteration + 1}轮: 拆分提示后输出仍被截断，停止本次执行")
        return RoundOutcome.BREAK
    state.max_output_recoveries += 1
    log("输出截断恢复次数耗尽，跳过本轮 tool_calls 并提示拆分", "WARNING", tag="思维")
    if partial_text:
        ctx.tool_chain.append({"role": "assistant", "content": partial_text})
    ctx.tool_chain.append({
        "role": "system",
        "content": "[系统] 输出多次被截断，本轮工具调用参数可能不完整，已跳过执行。"
                   "请拆分为更小的步骤或调用 end_reply 结束。",
        "_source": {"origin": "length_recovery"},
    })
    ctx.execution_steps.append(f"→ 第{state.iteration + 1}轮: 截断恢复耗尽，跳过 tool_calls")
    state.iteration += 1
    return RoundOutcome.CONTINUE


def should_end_reply(tool_calls: List["ToolCall"]) -> bool:
    """检测本轮是否应结束：AI 调用了 end_reply。"""
    return any(tc.name == END_REPLY_TOOL_NAME for tc in tool_calls)


_THINK_BLOCK_RE = re.compile(r"<think(?:ing)?>.*?(?:</think(?:ing)?>|$)", re.DOTALL | re.IGNORECASE)


def _strip_think_blocks(text: str) -> str:
    """剥离 content 中内联的 <think>/<thinking> 推理块。

    推理内容应只走 reasoning_content 独立字段，内联 think 块若留在 content
    会泄漏到对话记录与频道消息中，并膨胀上下文。
    """
    if not text or "<think" not in text.lower():
        return text
    return _THINK_BLOCK_RE.sub("", text).strip()


def resolve_tool_calls(result: "ChatResult") -> List["ToolCall"]:
    """从 LLM 回复中提取工具调用。"""
    if result.tool_calls:
        log(
            f"原生工具调用 {len(result.tool_calls)} 个: "
            f"{', '.join(tc.name for tc in result.tool_calls)}",
            tag="思维",
        )
        return result.tool_calls
    return []


def _detect_token_leak(result: "ChatResult", tool_calls: List["ToolCall"]) -> bool:
    """检测 AI 输出（文本或工具调用参数）是否复述了会话令牌。"""
    from agent.security.session_token import detect_leak
    if result.content and detect_leak(result.content):
        return True
    for tc in tool_calls:
        if tc.arguments and detect_leak(tc.arguments):
            return True
    return False


_ERROR_BRIEF_MAX = 150


class _RoundFailures(NamedTuple):
    all_failed: bool
    briefs: list[str]
    reported: bool


def _round_failures(tool_chain: list[dict], tool_calls: list["ToolCall"]) -> _RoundFailures:
    """每条回执只解析一次，计数与失败提示共用本批实际返回的结果。"""
    results = latest_tool_results(tool_chain)
    matched = 0
    progress = False
    reported = True
    briefs: list[str] = []
    for call in tool_calls:
        message = results.get(call.id)
        if message is None:
            continue
        matched += 1
        payload = parse_tool_result_json(message.get("content") or "")
        receipt = operation_receipt(call.name, payload)
        if receipt.status == "incomplete":
            progress = True
        if error := receipt.error:
            diagnostic = payload.get("diagnostic") if isinstance(payload, dict) else None
            if not isinstance(diagnostic, dict) or not diagnostic.get("call_id"):
                reported = False
            if len(error) > _ERROR_BRIEF_MAX:
                error = error[:_ERROR_BRIEF_MAX] + "…"
            briefs.append(f"{call.name}: {error}")
    return _RoundFailures(not progress and matched > 0 and len(briefs) == matched, briefs, reported)


def _append_assistant_msg(
        tool_chain: List[Dict],
        result: ChatResult,
        content: str,
        *,
        tools_present: bool,
) -> None:
    """追加 assistant 消息并保留推理字段（维持多轮思维链连续性）。

    空 content 且无工具或推理载体时不入链：litellm 会对空文本注入占位文本
    常驻历史并被模型复述。content 入链时做孤代理清洗（模型输出是脏字符
    来源之一；发送边界的全量扫描仍是兜底）。
    """
    if content:
        from core.sanitizer import clean_surrogates, has_surrogates
        if has_surrogates(content):
            content = clean_surrogates(content)
    assistant_msg = {"role": "assistant", "content": content}
    preserve_reasoning_fields(assistant_msg, result, tools_present=tools_present)
    if not content and not result.tool_calls and len(assistant_msg) == 2:
        return
    tool_chain.append(assistant_msg)


def _reply_tool_results(tool_chain: List[Dict]) -> list[ReplyToolResult]:
    """按实际调用 ID 配对已返回事实，不解析模型正文或结束备注。"""
    functions = tool_result_functions(tool_chain)
    results: list[ReplyToolResult] = []
    for index, message in enumerate(tool_chain):
        if index in functions:
            content = message.get("content")
            results.append(ReplyToolResult(
                functions[index].get("name", ""),
                parse_tool_result_json(content) if isinstance(content, str) else None,
            ))
    return results


_END_REPLY_TEXT_RE = re.compile(r"^end_reply\s*\(.*\)\s*$", re.DOTALL)
