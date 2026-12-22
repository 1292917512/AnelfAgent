"""思维循环的收尾块：结束处理、执行摘要与状态清理。

回复入口位于 reply.py，循环位于 loop.py；本模块负责终态记录、执行摘要与完成事件。

模型可见：异常终止以系统记录写入原会话，附已有工具账本，明确禁止自动重放。
Token：仅失败时增加一条有界记录；缓存：写会话尾部，不触碰稳定前缀。
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from agent.mind.execution.operation_preview import result_preview
from agent.storage.work_history import WorkReceipt
from core.event_bus import EVENT_AFTER_REPLY, event_bus
from core.log import log
from core.tool_results import extract_error_text, redact_tool_messages

# 入库简版保留的尾部条数（历史每次窗口加载都计费，只留近期操作）
_HISTORY_TAIL_LINES = 5
# 完整摘要供工作查询与技能评审使用，超出预算时保留头尾。
_EXEC_SUMMARY_MAX_CHARS = 16000
_EXEC_SUMMARY_HEADER = "[已执行操作摘要]"
# 摘要行格式（生成与解析同模块维护，展示层不自行猜测格式）
_SUMMARY_LINE_RE = re.compile(r"^#\d+\s+(?P<call>.*)\s*→\s*(?P<result>.*)$")
_SUMMARY_COUNT_RE = re.compile(r"共执行\s*(\d+)\s*次")


def parse_execution_summary(content: str) -> Optional[Dict[str, Any]]:
    """把执行摘要解析为结构化条目（非执行摘要消息返回 None）。

    call 段贪婪匹配到行内最后一个 →：工具参数（如 memorize 正文）可能自带 →，
    生成端的分隔符是行末 result 前那一个。
    """
    text = (content or "").strip()
    if not text.startswith(_EXEC_SUMMARY_HEADER):
        return None
    lines = text.splitlines()
    entries: List[Dict[str, str]] = []
    for line in lines[1:]:
        stripped = line.strip()
        if not stripped:
            continue
        m = _SUMMARY_LINE_RE.match(stripped)
        if m:
            entries.append({"call": m["call"].strip(), "result": m["result"].strip()})
        else:
            entries.append({"call": stripped, "result": ""})
    count_match = _SUMMARY_COUNT_RE.search(lines[0])
    return {
        "count": int(count_match.group(1)) if count_match else len(entries),
        "entries": entries,
    }


def _compact_summary_for_history(summary: str) -> str:
    """把完整执行摘要裁剪为入库简版（统计头 + 最近几条 + 查询指引）。"""
    lines = summary.splitlines()
    if len(lines) <= _HISTORY_TAIL_LINES + 1:
        return summary
    omitted = len(lines) - 1 - _HISTORY_TAIL_LINES
    return "\n".join(
        [
            f"{lines[0]}（此处仅列最近 {_HISTORY_TAIL_LINES} 条，"
            f"此前 {omitted} 条已省略，完整清单可调用 get_execution_log 查看）：",
            *lines[-_HISTORY_TAIL_LINES:],
        ]
    )

if TYPE_CHECKING:
    from agent.messages import Everything
    from agent.mind.mind import Mind


def _settled_inputs(mind: Mind, anything: Everything, completion: dict | None) -> frozenset[int]:
    """正常收尾确认已展示的输入。明确停止还覆盖准备中的来信，关停留待下次核验。"""
    if not completion:
        return frozenset()
    reason = completion.get("reason")
    observed = frozenset[int](completion.get("observed_inputs", ()))
    if reason == "completed":
        return observed
    if reason == "interrupted" and not getattr(getattr(mind, "interrupts", None), "closing", False):
        return observed | getattr(anything, "_reply_input_ids", frozenset())
    return frozenset()


async def finish_think(
        mind: Mind,
        anything: Everything,
        execution_steps: List[str],
        iterations: int,
        tool_chain: Optional[List[Dict]] = None,
        completion: Optional[Dict] = None,
        *,
        turn_id: str = "",
        tool_order: tuple[str, ...] = (),
) -> None:
    """思维循环结束处理：工具摘要入库 + 经 EVENT_AFTER_REPLY 交给技能评审。

    completion 为本次回复的容器（已由 think_loop 写入完整消息链），透传给
    complete_reply 供 EVENT_AFTER_REPLY 附带 messages 快照。

    turn_id 为本次思维会话标识（与增量事件同源）：EVENT_AFTER_REPLY 携带它，
    实时语音引擎据此归因结算（旧轮迟到的完成事件不再误杀新一轮语音流）。
    """
    execution_summary = _build_execution_summary(tool_chain, execution_steps)
    scope = getattr(anything, "entity_scope", "")
    from agent.channel.delivery import delivered_inputs

    input_ids = _settled_inputs(mind, anything, completion)
    sent = delivered_inputs()
    interrupted = bool(completion and completion.get("reason") == "interrupted")
    if execution_summary.startswith(_EXEC_SUMMARY_HEADER):
        await mind.conversation_data.append_context(
            anything,
            _compact_summary_for_history(execution_summary), role="system",
            work=WorkReceipt(
                scope, execution_summary, iterations, input_ids=input_ids,
                interrupted=interrupted, turn_id=turn_id, delivered=sent,
            ) if scope else None,
        )
    elif scope and input_ids:
        await mind.conversation_data.router.sqlite.acknowledge_inputs(
            scope, input_ids, turn_id=turn_id, delivered=sent, interrupted=interrupted,
        )

    if completion is not None:
        completion["settled_inputs"] = input_ids
    await complete_reply(
        mind, anything, "", iterations,
        error=bool(completion and completion.get("reason") == "failed"),
        tool_chain=tool_chain,
        execution_summary=execution_summary,
        completion=completion,
        turn_id=turn_id, tool_order=tool_order,
    )


def _execution_facts(tool_chain: Optional[List[Dict]]) -> list[dict[str, Any]]:
    """提取本轮已返回结果的调用事实，不把历史调用算入本轮。"""
    calls = {call.get("id"): call.get("function", {}).get("name", "")
             for message in tool_chain or [] if message.get("role") == "assistant"
             for call in message.get("tool_calls") or []}
    return [{"name": calls[message["tool_call_id"]],
             "success": not bool(extract_error_text(message.get("content", "")))}
            for message in tool_chain or []
            if message.get("role") == "tool" and message.get("tool_call_id") in calls]


def _build_execution_summary(
    tool_chain: Optional[List[Dict]],
    execution_steps: List[str],
) -> str:
    """从工具链构建完整执行摘要；无工具结果时回退到步骤日志。

    摘要同时用于工作回执（get_execution_log 查询）与
    EVENT_AFTER_REPLY.execution_summary（SkillReviewer 契约）；
    入库历史由 ``_compact_summary_for_history`` 裁剪为尾部简版。
    """
    if tool_chain:
        call_map: Dict[str, str] = {}  # tool_call_id → "name(args_preview)"
        safe_chain = redact_tool_messages(tool_chain)
        for msg in safe_chain:
            if msg.get("role") == "assistant":
                for tc in msg.get("tool_calls") or []:
                    tc_id = tc.get("id", "")
                    fn = tc.get("function", {})
                    name = fn.get("name", "?")
                    args_raw = fn.get("arguments", "") or ""
                    try:
                        args_obj = json.loads(args_raw)
                        # send_message 的 content 是 AI 回复本体（已记录为 assistant），
                        # 摘要中剔除避免与 assistant 记录重复
                        if name == "send_message":
                            args_obj = {k: v for k, v in args_obj.items() if k != "content"}
                        args_preview = ", ".join(
                            f"{k}={v}" for k, v in args_obj.items()
                        )
                    except Exception:
                        args_preview = args_raw
                    # 参数值截断：长文本参数（update_skill content 等）全量进摘要
                    # 会让入库历史膨胀（摘要持久化在 DB，每次窗口加载都计费）
                    if len(args_preview) > 200:
                        args_preview = args_preview[:200] + "…"
                    call_map[tc_id] = f"{name}({args_preview})"

        result_lines: List[str] = []
        tool_idx = 0
        for msg in safe_chain:
            if msg.get("role") == "tool":
                tool_idx += 1
                tc_id = msg.get("tool_call_id", "")
                call_sig = call_map.get(tc_id, f"tool#{tool_idx}")
                result = result_preview(
                    call_map.get(tc_id, ""), msg.get("content") or "",
                )
                result_lines.append(f"  #{tool_idx} {call_sig} → {result}")

        if result_lines:
            # 总量截断：多轮长会话的工具摘要可能上万字符，保头保尾 + 中间省略
            summary_body = "\n".join(result_lines)
            if len(summary_body) > _EXEC_SUMMARY_MAX_CHARS:
                head_lines: List[str] = []
                used = 0
                for line in result_lines:
                    if used + len(line) > _EXEC_SUMMARY_MAX_CHARS // 2:
                        break
                    head_lines.append(line)
                    used += len(line)
                tail_lines: List[str] = []
                used = 0
                for line in reversed(result_lines):
                    if used + len(line) > _EXEC_SUMMARY_MAX_CHARS // 2:
                        break
                    tail_lines.append(line)
                    used += len(line)
                omitted = len(result_lines) - len(head_lines) - len(tail_lines)
                summary_body = (
                    "\n".join(head_lines)
                    + f"\n  …（中间 {omitted} 条已省略）…\n"
                    + "\n".join(reversed(tail_lines))
                )
            return (
                f"[已执行操作摘要] 本轮共执行 {len(result_lines)} 次工具\n"
                + summary_body
            )

    if execution_steps:
        return "[执行步骤]\n" + "\n".join(execution_steps[-20:])
    return ""


# ==================================================================
# 回复完成与状态清理
# ==================================================================

async def fail_reply(
        mind: Mind, anything: Everything, exc: Exception, *, completion: Optional[Dict] = None,
) -> None:
    """记录失败和已有操作事实并发出终态，不投递替代回复或重放请求。

    落库异常不阻止终态事件，仍向上抛出，由回复所有者保留检查点与工具账本。
    """
    from agent.mind.execution.reply_journal import build_reply_journal

    detail = f"{type(exc).__name__}: {exc}"
    log(f"回复失败 [{anything.entity_scope}]: {detail}", "ERROR", tag="思维")
    if completion is not None:
        completion["reason"] = "failed"
    journal = build_reply_journal(mind, anything.entity_scope)
    record = (
        f"[本轮执行失败] {detail[:500]}\n"
        "本轮已终止，不自动重试或重放请求；本记录未投递给用户。"
        "已有操作以工具结果和投递记录为准，不得因本轮失败重复执行。"
    )
    try:
        facts = await journal.render() if journal is not None else ""
        if facts:
            record += "\n" + facts
        await mind.conversation_data.append_context(anything, record, role="system",
                                                    work=WorkReceipt(anything.entity_scope, record, interrupted=True))
    finally:
        await complete_reply(mind, anything, detail, 0, error=True,
                             execution_summary=record, completion=completion,
                             turn_id=(completion or {}).get("turn_id", ""))


async def complete_reply(
        mind: Mind,
        anything: Everything,
        content: str,
        iterations: int,
        *,
        error: bool = False,
        tool_chain: Optional[List[Dict]] = None,
        execution_summary: str = "",
        completion: Optional[Dict] = None,
        turn_id: str = "",
        tool_order: tuple[str, ...] = (),
) -> None:
    """清理回复状态并发出完成事件。

    AI 的最终输出已由输出工具（send_message 等）以
    assistant 角色写入对话历史，此处不再重复记录。

    EVENT_AFTER_REPLY.execution_summary 是 SkillReviewer 的唯一评审材料来源。

    completion 非 None 且已写入完整消息链时，EVENT_AFTER_REPLY 附带 messages
    快照（base + tool_chain），供 hooks_llm 钩子面以 transcript 档位消费；
    快照为逐条浅拷贝的冻结副本，不随主对话后续 mutate 变化。

    turn_id 与增量事件同源（本次思维会话标识）：订阅方据此把完成事件与
    自己采纳的增量对齐（实时语音的结算归因）；空串 = 无法归因。
    """
    from agent.mind.autonomous import MindPhase

    mind.set_phase(MindPhase.REPLYING)
    content = (content or "").strip()

    # 会话用量账本：REPLY 完成 turns+1 并把该会话累计增量落盘
    # （fail-open：统计失败绝不影响回复完成路径）
    _scope = getattr(anything, "entity_scope", "") if anything is not None else ""
    if _scope:
        try:
            from agent.mind.scope_usage import scope_usage_stats
            scope_usage_stats.turn(_scope)
            await scope_usage_stats.flush(_scope)
        except Exception:
            pass  # 统计失败不影响主流程

    # 用户 hook（reply_end）：fire 型事件（记录/通知类脚本挂点）。空配置零开销
    from agent.hooks import hooks_active, run_event_hooks
    if hooks_active("reply_end"):
        try:
            await run_event_hooks(
                "reply_end", scope=_scope,
                iterations=iterations, error=error,
                summary=execution_summary[:400],
            )
        except Exception:
            pass  # hook 失败不影响回复完成

    # 回复上下文快照：completion 已写入完整消息链时带出（冻结副本），
    # 供 hooks_llm 钩子面以 transcript 档位并行消费；error / 缺失为空列表。
    reply_messages: List[Dict] = []
    if not error and completion:
        raw_messages = completion.get("messages")
        if isinstance(raw_messages, list):
            reply_messages = redact_tool_messages([m for m in raw_messages if isinstance(m, dict)])

    await event_bus.emit(EVENT_AFTER_REPLY, {
        "scope": _scope,
        "message_id": getattr(anything, "_trace_message_id", "") or getattr(anything, "adapter_message_id", ""),
        "content": content[:100] if content else "",
        "iterations": iterations,
        "error": error,
        "reason": "failed" if error else (completion or {}).get("reason", "completed"),
        "execution_summary": execution_summary,
        "executed_tools": _execution_facts(tool_chain),
        "messages": reply_messages,
        "tools": (completion or {}).get("tools"),
        **({"tool_order": tool_order} if tool_order else {}),
        "turn_id": turn_id,
    })
