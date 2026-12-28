"""提取供应商结构化参数拒绝。校验失败时保留原异常，不用报错正文推断重发权限。"""

from __future__ import annotations


def rejected_parameter(exc: Exception) -> tuple[str, str]:
    status = getattr(exc, "status", None) or getattr(exc, "status_code", None)
    if status not in (400, 422):
        return "", ""
    body = getattr(exc, "body", None)
    if not isinstance(body, dict):
        response = getattr(exc, "response", None)
        try:
            body = response.json() if response is not None else {}
        except (ValueError, AttributeError, RuntimeError):
            return "", ""
    error = body.get("error", body) if isinstance(body, dict) else {}
    if not isinstance(error, dict):
        return "", ""
    param = error.get("param") or getattr(exc, "param", None)
    code = error.get("code") or getattr(exc, "code", None)
    return (param, code) if isinstance(param, str) and isinstance(code, str) else ("", "")
