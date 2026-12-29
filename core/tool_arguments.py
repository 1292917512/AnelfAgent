"""工具 JSON 参数解析及执行前的格式错误反馈。

模型可见：错误位置、未执行状态和参数修正建议。
Token 影响：正常调用无增量，格式错误时返回几十个 token。
缓存影响：只进入工具回执，不改稳定前缀。
"""

from __future__ import annotations

import difflib
import json
import re
from typing import Any

from core.tool_errors import ErrorCause, tool_error

_CTRL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def parse_tool_arguments(raw: str, *, repair: bool = False) -> dict[str, Any]:
    """返回对象参数。审批按原始 JSON 检查，执行入口保留已有的格式容错。"""
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        if not repair:
            raise
        value = json.loads(_repair_json_arguments(raw))
    if not isinstance(value, dict):
        raise ValueError("工具参数必须是 JSON 对象")
    return value


def argument_error(message: str, **context: Any) -> str:
    """参数校验在工具启动前完成，调用者可据此区分未派发与执行结果未知。"""
    return tool_error(message, cause=ErrorCause.PARAM, code="TOOL_ARGUMENTS_INVALID",
                      retryable=False, outcome="not_started", **context)


def unknown_arguments(name: str, unknown: list[str], declared: set[str], provided: dict[str, Any]) -> str:
    """只建议尚未传入的声明参数，不猜测或改写实参。"""
    available = sorted(declared - provided.keys() - {"_timeout"})
    suggestions = {}
    for key in unknown[:5]:
        matches = difflib.get_close_matches(key, available, n=1, cutoff=0.65)
        if matches:
            suggestions[key] = matches[0]
    hint = "工具尚未执行，请按 valid_params 修正参数名。"
    if "timeout" in unknown:
        hint += "如需指定本次工具调用的超时，请使用 _timeout（秒）。"
    return argument_error(f"参数错误: 工具 {name} 不接受参数 {unknown}",
                          valid_params=sorted(declared), suggested_params=suggestions or None, hint=hint)


def invalid_arguments(error: ValueError | TypeError, **context: Any) -> str:
    """只回传位置与处理建议，参数内容由调用方按入口决定是否预览。"""
    if isinstance(error, json.JSONDecodeError):
        message = f"工具参数 JSON 格式错误（第 {error.lineno} 行，第 {error.colno} 列）"
    else:
        message = "工具参数必须是 JSON 对象"
    return argument_error(
        message,
        hint="工具尚未执行。修正后重新提交一个 JSON 对象，省略无值的可选字段，无参数时传 {}。",
        **context,
    )


def _repair_json_arguments(arguments: str) -> str:
    """仅在解码失败后清理控制字符、字符串外的单行注释和尾逗号。"""
    out: list[str] = []
    i, n = 0, len(arguments)
    in_string = False
    while i < n:
        ch = arguments[i]
        if in_string:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(arguments[i + 1])
                i += 1
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
            out.append(ch)
        elif ch == "/" and arguments[i + 1:i + 2] == "/":
            # 字符串外的 // 注释：跳过至行尾
            while i < n and arguments[i] not in "\r\n":
                i += 1
            continue
        else:
            if ch in "}]":
                j = len(out) - 1
                while j >= 0 and out[j] in " \t\r\n":
                    j -= 1
                if j >= 0 and out[j] == ",":
                    del out[j]
            out.append(ch)
        i += 1

    return _CTRL_CHAR_RE.sub("", "".join(out))
