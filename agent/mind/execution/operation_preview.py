"""工作记录与会话摘要共用的有界结果预览。"""

from core.tags import etag_all
from core.tool_results import extract_error_text, parse_tool_result_json


def result_preview(call_sig: str, result: str) -> str:
    """生成操作摘要中的工具结果预览。

    send_message 的结果 JSON 含完整回复 content（已记录为 assistant），
    此处只保留发送状态，避免与 assistant 记录重复。
    """
    if call_sig.partition("(")[0] in {"get_execution_log", "get_conversation_diagnostics", "navigate_memory"}:
        return "已查阅"
    if call_sig.partition("(")[0] == "send_message":
        parsed = parse_tool_result_json(result)
        if isinstance(parsed, dict):
            error = extract_error_text(parsed)
            ok = parsed.get("success") is True and not error and parsed.get("outcome") != "unknown"
            tags = dict(etag_all(str(parsed.get("delivery", ""))))
            target = tags.get("delivery_scope") or parsed.get("target_id", "")
            status = "已发送" if ok else "未确认送达"
            detail = f"：{error[:160]}" if error else ""
            return status + (f" -> {target}" if target else "") + detail
        return "未确认送达"
    return result[:200]
