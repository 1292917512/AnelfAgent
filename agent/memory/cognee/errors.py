"""统一异常摘要，不依赖 SDK 类型或业务协调器。"""

from __future__ import annotations

from pydantic import ValidationError


class CogneeConfigError(ValueError):
    """宿主模型配置不完整，或与指定的 Cognee 适配器不兼容。"""


def safe_output_error(exc: Exception) -> Exception:
    """在流水线记录错误前去掉生成历史和校验输入，保留供应商异常的类型。"""
    attempts = getattr(exc, "failed_attempts", None)
    if isinstance(attempts, list) and attempts:
        last = getattr(attempts[-1], "exception", None)
        if isinstance(last, Exception):
            exc = last
    if isinstance(exc, ValidationError):
        issues = exc.errors(include_input=False, include_context=False, include_url=False)
        fields = [".".join(map(str, issue["loc"])) or issue["type"] for issue in issues[:5]]
        return ValueError(f"结构校验失败，请检查字段 {', '.join(fields)} 或输出模式")
    cause = type(exc).__name__
    if cause == "IncompleteOutputException":
        return ValueError("模型输出被截断，请提高输出上限或降低思考预算")
    if cause in {"InstructorRetryException", "ValidationError", "ResponseParsingError"}:
        return ValueError("模型未返回符合要求的结构化结果，请检查输出模式和输出上限")
    return exc


def error_details(exc: BaseException) -> tuple[str, str]:
    """分别保留重试分类和错误正文，跨进程传输时不重复拼接异常类型。"""
    name = type(exc).__name__
    cause = getattr(exc, "error_class", None)
    if cause and hasattr(exc, "error_message"):
        message = getattr(exc, "error_message", None) or "底层未提供错误详情"
        dataset = getattr(exc, "dataset_name", None)
        return cause, message + (f"（数据集: {dataset}）" if dataset else "")
    return cause or name, str(exc).strip().removeprefix(f"{name}: ")


def error_text(exc: BaseException) -> str:
    """生成可见的错误描述，空消息保留异常类型。"""
    name = type(exc).__name__
    cause, message = error_details(exc)
    if cause != name and hasattr(exc, "error_message"):
        name = f"{name}: {cause}"
    return f"{name}: {message}" if message else name
