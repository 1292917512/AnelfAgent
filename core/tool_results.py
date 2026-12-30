"""工具结果的 JSON 解析与错误判定，供执行器、追踪与思维守卫共用。

模型可见：错误摘要保留输出证据；敏感结果可在权限放行后返回明文；展示回执只供内部使用。
Token 影响：回执不增加文本；敏感结果增加原文长度，观测与续跑记录使用短占位。
缓存影响：仅工具反馈与动态态势使用，不触碰稳定前缀。
"""
from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any, Literal, Optional, Self

from core.sanitizer import sanitize_text, truncate_middle

THREAT_WARNING_PREFIX = "[安全警告] "
GUARDRAIL_WARNING_SUFFIX = "\n\n[工具守卫警告: "

# 失败分支提取错误文本的键优先级
_ERROR_TEXT_KEYS = ("error", "message", "stderr", "detail")

# 单条错误摘要的最大长度（日志可读性截断）
_FALLBACK_BRIEF_MAX = 150

_SENSITIVE_RESULT_PLACEHOLDER = json.dumps({
    "notice": "敏感工具结果仅在原任务中临时可见，记录中已隐藏；需要时请重新调用工具。",
}, ensure_ascii=False)


ResultFitter = Callable[[str, int], str | None]


class PresentedToolResult(str):
    """携带一次性展示回执的内部字符串，回执不参与序列化或模型输入。"""

    _on_presented: Callable[[str], None] | None

    fitter: ResultFitter | None

    def __new__(
        cls, text: str, on_presented: Callable[[str], None], *, fitter: ResultFitter | None = None,
    ) -> Self:
        """可选排版器只裁剪已脱敏的可见正文，返回 None 时宿主按通用规则处理。"""
        result = super().__new__(cls, text)
        result._on_presented = on_presented
        result.fitter = fitter
        return result

    def acknowledge(self, visible: str) -> None:
        """以执行宿主实际交付给接收方的文本提交一次展示事实。"""
        callback, self._on_presented = self._on_presented, None
        if callback is not None:
            callback(visible)


def redact_tool_result(output: str, *, sensitive_result: bool = False) -> str:
    """按执行宿主提供的可见性生成结果副本，不查询注册表或依赖工具实现。"""
    if sensitive_result and not extract_error_text(output):
        return _SENSITIVE_RESULT_PLACEHOLDER
    return sanitize_text(str(output))


def redact_tool_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """复制任务快照并隐藏敏感工具结果，保持调用配对及当前任务原文不变。"""
    snapshot: list[dict[str, Any]] = []
    for message in messages:
        copied = dict(message)
        sensitive_result = copied.pop("_sensitive_result", False) is True
        if sensitive_result and isinstance(message.get("content"), list):
            copied["content"] = _SENSITIVE_RESULT_PLACEHOLDER
        elif message.get("role") == "tool" and isinstance(content := message.get("content"), str):
            copied["content"] = redact_tool_result(content, sensitive_result=sensitive_result)
        if calls := message.get("tool_calls"):
            copied["tool_calls"] = [
                {**call, "function": {**call.get("function", {}),
                    "arguments": sanitize_text(call.get("function", {}).get("arguments", "") or "")}}
                for call in calls
            ]
        snapshot.append(copied)
    return snapshot


def parse_tool_result_json(text: str) -> Optional[Any]:
    """解析完整的工具 JSON 回执，允许结果管线附加的安全提示与守卫提示。"""
    text = text.lstrip()
    if text.startswith(THREAT_WARNING_PREFIX):
        text = text.partition("\n")[2]
    payload = text.partition(GUARDRAIL_WARNING_SUFFIX)[0]
    try:
        return json.loads(payload)
    except (json.JSONDecodeError, TypeError):
        return None


ToolResultStatus = Literal["ok", "error", "accepted", "unknown", "incomplete", "deferred"]


def pending_task_ids(payload: Any) -> tuple[str, ...] | None:
    """识别异步受理回执。空元组表示工具尚未提供可核验的任务句柄。"""
    if not isinstance(payload, dict) or payload.get("outcome") in ("unknown", "incomplete", "deferred"):
        return None
    # 外部平台回执由相应通道跟踪，不能把消息编号当成本地任务编号。
    if _tracked_submission(payload):
        return None
    if payload.get("mode") == "background" and "delegation_ids" in payload:
        ids = payload.get("delegation_ids")
    elif (payload.get("status") == "accepted" or payload.get("background") is True) and not extract_error_text(payload):
        ids = payload.get("pending_ids", [payload.get("task_id")])
    else:
        return None
    if payload.get("untracked") or not isinstance(ids, list) or not all(isinstance(key, str) and key.strip() for key in ids):
        return ()
    return tuple(dict.fromkeys(ids))


def _tracked_submission(payload: dict) -> bool:
    return payload.get("outcome") == "pending" and payload.get("tracking") is True and not payload.get("error")


def tool_result_status(payload: Any) -> ToolResultStatus:
    """根据已解析回执区分调用失败、仍需核实和已完成。部分派发时保留在途事实。"""
    if not isinstance(payload, dict):
        return "ok"
    if payload.get("outcome") == "unknown":
        return "unknown"
    if payload.get("outcome") == "incomplete":
        return "incomplete"
    if payload.get("outcome") == "deferred":
        return "deferred"
    if _tracked_submission(payload):
        return "accepted"
    pending = pending_task_ids(payload)
    if pending:
        return "accepted"
    if extract_error_text(payload):
        return "error"
    if pending is not None:
        return "accepted"
    if payload.get("mode") == "completed" and payload.get("completion_ready") is False:
        return "incomplete"
    return "ok"


def error_brief(text: str, limit: int = _FALLBACK_BRIEF_MAX) -> str:
    """单行诊断兼顾开头的操作和末尾的异常原因。"""
    return truncate_middle(" ".join(text.split()), limit, head_ratio=0.5, marker="…")


def extract_error_text(payload: Any) -> str:
    """从工具结果 payload（dict 或 JSON 字符串）中提取错误文本，无错误返回空串。

    回退链（仅失败分支内）：error/message/stderr/detail → stdout 与退出码
    → notes → 仅退出码。通用提示不能遮盖程序输出的具体诊断。
    避免把"搜索无匹配"这类否定结果渲染成无信息的"未知错误"。
    """
    if isinstance(payload, str):
        payload = parse_tool_result_json(payload)
    if not isinstance(payload, dict):
        return ""
    if _tracked_submission(payload):
        return ""
    if payload.get("success") is False or payload.get("ok") is False:
        rc = payload.get("returncode")
        if rc is None:
            rc = payload.get("exit_code")
        for key in _ERROR_TEXT_KEYS:
            value = payload.get(key)
            if value and str(value).strip():
                if key == "stderr" and rc is not None:
                    return error_brief(f"命令退出码 {rc}；stderr: {value}")
                return str(value)
        stdout = payload.get("stdout")
        if isinstance(stdout, str) and stdout.strip():
            prefix = f"命令退出码 {rc}；" if rc is not None else ""
            return error_brief(f"{prefix}stdout: {stdout}")
        notes = payload.get("notes")
        if isinstance(notes, list) and notes:
            text = "；".join(str(n) for n in notes if n)
            if text:
                # 说明按优先级排列，先保留排在前面的完整建议。
                return text[:_FALLBACK_BRIEF_MAX] + ("…" if len(text) > _FALLBACK_BRIEF_MAX else "")
        if rc is not None:
            return f"命令退出码 {rc}（无错误输出）"
        return "工具返回失败但未提供错误详情"
    if payload.get("error"):
        return str(payload["error"])
    return ""
