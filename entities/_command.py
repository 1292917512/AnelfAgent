"""本机和远程命令的退出状态契约。传输故障、超时和取消由各执行器处理。

模型可见：真实退出码、显式预期的非零状态、诊断输出和核验提示。
Token 影响：仅非零退出或存在 stderr 时增加短证据，不复制完整输出。
缓存影响：命令结果进入工具反馈，运行状态不写入稳定前缀。
"""
from __future__ import annotations

from typing import Any

from core.tool_results import extract_error_text


def expected_codes(values: list[int] | None) -> tuple[int, ...]:
    """额外的程序退出码。负数信号和系统异常状态不能声明为正常退出。"""
    if values is None:
        return ()
    if not isinstance(values, list) or any(type(code) is not int or not 0 <= code <= 255 for code in values):
        raise ValueError("expected_exit_codes 需为 0 到 255 的整数数组，0 默认接受")
    return tuple(dict.fromkeys(code for code in values if code))


def exit_matches(code: int, expected: tuple[int, ...]) -> bool:
    """只判定进程退出状态是否符合调用者声明，不推断业务副作用。"""
    return code == 0 or code in expected


def exit_receipt(payload: dict[str, Any], code: int, expected: tuple[int, ...] = ()) -> dict[str, Any]:
    """已获得明确退出码后补充判定，保留各工具既有的退出码字段和诊断。"""
    receipt: dict[str, Any] = {"ok": exit_matches(code, expected)}
    if not receipt["ok"]:
        receipt["error"] = extract_error_text({**payload, "ok": False})
    else:
        if code:
            receipt["expected_exit"] = True
        if str(payload.get("stderr") or "").strip():
            receipt["hint"] = "退出码符合预期，但 stderr 有输出。复合命令请核对各步和实际产物。"
    receipt.update(payload)
    return receipt
