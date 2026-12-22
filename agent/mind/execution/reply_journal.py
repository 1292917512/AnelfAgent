"""主回复工具日志 — 副作用可见性的崩溃尾部账本。

模型可见：中断恢复消息标明哪些调用可能已派发、哪些仅获受理，以及何时应先核对结果。
Token：仅恢复时注入有界的操作和回执摘要。
缓存：恢复记录属于会话历史，工具运行期间的派发状态不进入提示词前缀。
"""
from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, Optional

from agent.channel.delivery import is_delivery_tool
from agent.mind.execution.operation_preview import result_preview, safe_arguments
from agent.operation_results import operation_receipt
from core.log import log
from core.sanitizer import sanitize_text
from core.tool_results import parse_tool_result_json

if TYPE_CHECKING:
    from agent.mind.mind import Mind

_ARG_HEAD_CHARS = 400
_RENDER_MAX_ROWS = 12
_RENDER_ARG_CHARS = 80
_RENDER_RESULT_CHARS = 120


def _argument_preview(tool: str, arguments: str) -> str:
    if is_delivery_tool(tool):
        params = safe_arguments(tool, arguments)
        return json.dumps(params, ensure_ascii=False)[:_ARG_HEAD_CHARS] if isinstance(params, dict) else ""
    return sanitize_text(arguments)[:_ARG_HEAD_CHARS]


def _recovery_status(row: dict) -> str:
    status = row.get("status", "ok")
    head = row.get("result_head") or ""
    if status == "ok" and head.lstrip().startswith("{"):
        return operation_receipt(row.get("tool_name", ""), parse_tool_result_json(head)).status
    return status


class ReplyToolJournal:
    """主回复检查点内按调用记录派发意图和回执。"""

    def __init__(self, sqlite: Any, scope_key: str) -> None:
        self._sqlite = sqlite
        self._scope_key = scope_key

    async def mark_dispatched(self, tool: str, arguments: str) -> int:
        """提交成功才允许进入工具，记录失败向调用方传播。"""
        return await self._sqlite.append_reply_tool_row(
            self._scope_key, tool, _argument_preview(tool, arguments), "", "dispatched",
        )

    async def record(
            self, tool: str, arguments: str, result: str, *, status: str = "ok",
            sensitive_result: bool = False, row_id: int | None = None,
    ) -> None:
        """将回执写回派发行，其他调用直接追加；结算失败仍保留原派发意图。"""
        if not self._scope_key:
            return
        try:
            observed, head = result_preview(tool, result, sensitive_result=sensitive_result)
            if status == "ok":
                status = observed
            if row_id is None:
                await self._sqlite.append_reply_tool_row(
                    self._scope_key, tool, _argument_preview(tool, arguments), head, status,
                )
            else:
                await self._sqlite.finish_reply_tool_row(self._scope_key, row_id, head, status)
        except Exception as exc:
            log(f"工具 {tool} 回执落账失败: {exc}", "WARNING", tag="思维")

    async def render(self) -> str:
        """渲染已执行操作清单；无记录返回空串，读取失败向上抛出以保留恢复依据。"""
        rows = await self._sqlite.load_reply_tool_journal(self._scope_key)
        if not rows:
            return ""
        lines = ["中断前本轮已执行的操作及派发记录："]
        statuses = [_recovery_status(row) for row in rows]
        priority = {"dispatched": 2, "unknown": 2, "accepted": 1, "incomplete": 1, "error": 1}
        # 保留最近的未确认操作，最终展示仍按执行序。
        selected = sorted(range(len(rows)), key=lambda i: (priority.get(statuses[i], 0), i), reverse=True)
        for i in sorted(selected[:_RENDER_MAX_ROWS]):
            row = rows[i]
            tool = row.get("tool_name", "")
            args = row.get("arguments", "") or ""
            args_brief = args[:_RENDER_ARG_CHARS] + ("…" if len(args) > _RENDER_ARG_CHARS else "")
            status = statuses[i]
            entry = f"{i + 1}. {tool}({args_brief})"
            if status == "dispatched":
                lines.append(f"{entry} → 已登记派发，结果未确认，继续前先核对实际状态")
            elif status == "accepted":
                head = (row.get("result_head") or "")[:_RENDER_RESULT_CHARS]
                label = head if head.startswith(("已受理", "部分失败")) else "已受理，最终状态待核对"
                lines.append(f"{entry} → accepted（{label}）")
            elif status == "ok":
                lines.append(entry)
            else:
                head = (row.get("result_head", "") or "")[:_RENDER_RESULT_CHARS]
                lines.append(f"{entry} → {status}: {head}")
        hidden = len(rows) - _RENDER_MAX_ROWS
        if hidden > 0:
            lines.append(f"…另有 {hidden} 个操作未列出")
        return "\n".join(lines)

    async def clear(self) -> None:
        """回复收束清除（fail-open）。"""
        if not self._scope_key:
            return
        try:
            await self._sqlite.clear_reply_tool_journal(self._scope_key)
        except Exception as exc:
            log(f"工具日志清除失败（已忽略）: {exc}", "DEBUG", tag="思维")


def build_reply_journal(mind: Any, scope_key: str) -> Optional[ReplyToolJournal]:
    """按 mind 的会话路由构建日志（存储缺失时返回 None，零成本退化）。"""
    if not scope_key:
        return None
    try:
        sqlite = mind.conversation_data.router.sqlite
    except Exception:
        return None
    if sqlite is None:
        return None
    return ReplyToolJournal(sqlite, scope_key)


async def clear_settled_reply(mind: Mind, scope: str) -> None:
    """终态记录成功后依次清理工具日志和检查点；清理失败保留恢复依据。"""
    try:
        sqlite = mind.conversation_data.router.sqlite
        await sqlite.clear_reply_tool_journal(scope)
        await sqlite.clear_reply_checkpoint(scope)
    except Exception as exc:
        log(f"回复检查点清理失败 [{scope}]: {exc}", "WARNING", tag="思维")
