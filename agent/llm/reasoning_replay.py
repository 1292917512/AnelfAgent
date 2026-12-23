"""按实际出站端点与协议选择执行链中的原生推理载体。

Model Experience:
- 模型看到什么：同一端点可在工具结果前读取自己返回的推理，切换端点保留正文与工具配对。
- token 影响：按回传的原生推理长度增加输入，不复制展示摘要或额外生成提示词。
- 缓存影响：仅处理动态执行链及请求选项，稳定前缀不变。
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit

from agent.llm.config import API_TYPE_ANTHROPIC, API_TYPE_DASHSCOPE, API_TYPE_OPENAI, LLMClientConfig
from agent.llm.protocol import ChatProtocol
from agent.llm.reasoning import dispatched_effort, endpoint_key
from agent.llm.resilience.classifier import ErrorCategory, classify_llm_error

_CHAT_FIELDS = frozenset({"reasoning_content", "encrypted_content"})
_FIELDS = _CHAT_FIELDS | {"_reasoning_origin", "reasoning_details", "thinking_blocks", "responses_output"}
_INTERLEAVED_BETA = "interleaved-thinking-2025-05-14"
REPLAY_PARAMETERS = ("preserve_thinking", "reasoning_content", "encrypted_content", _INTERLEAVED_BETA)
_BRIDGE_ID = re.compile(r"rs_[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")


def detached_message(message: dict[str, Any]) -> dict[str, Any]:
    """独立任务继承调用和回执，不能复用父任务专属推理或未经脱敏的原生输出项。"""
    if "_reasoning_origin" not in message:
        return message
    return {key: value for key, value in message.items() if key not in _FIELDS}


def messages_for_replay(
    messages: list[dict], cfg: LLMClientConfig, protocol: ChatProtocol, *, allowed: frozenset[str] = frozenset(),
) -> list[dict]:
    """只有实际目标可读取私有载体。无来源的原生消息仍按协议适配。"""
    origin = ""
    drop = {"_reasoning_origin"}
    if protocol == ChatProtocol.CHAT_COMPLETIONS:
        drop.add("responses_output")
        drop.update(_CHAT_FIELDS - allowed)
    else:
        drop.update(_CHAT_FIELDS, ("reasoning_details", "thinking_blocks"))
    result = []
    for msg in messages:
        if _FIELDS.isdisjoint(msg):
            result.append(msg)
            continue
        source = msg.get("_reasoning_origin")
        if source and not origin:
            origin = endpoint_key(cfg, protocol)
        remove = _FIELDS if msg.get("role") != "assistant" or (source and source != origin) else drop
        result.append({k: v for k, v in msg.items() if k not in remove})
    return result


def _filtered_by_sdk(item: dict[str, Any]) -> bool:
    item_id = item.get("id")
    if not isinstance(item_id, str):
        return False
    if item.get("type") == "reasoning":
        return _BRIDGE_ID.fullmatch(item_id) is not None
    return item.get("type") == "function_call" and not item_id.startswith("fc")


def apply_responses_replay(cfg: LLMClientConfig, messages: list[dict], kwargs: dict[str, Any]) -> None:
    """原生网关的 rs_UUID 推理项和非 fc 前缀工具 ID 会被 LiteLLM 视作跨协议合成项。

    仅在原端点回放自己的输出时，用已完成协议转换的 input 覆盖过滤结果。
    借用 extra_body 的合并语义，线上请求始终只有一份 input。
    """
    if cfg.api_type != API_TYPE_OPENAI or not cfg.base_url or not isinstance(kwargs["input"], list):
        return
    origin = ""
    for msg in messages:
        if not msg.get("_reasoning_origin") or not msg.get("responses_output"):
            continue
        origin = origin or endpoint_key(cfg, ChatProtocol.RESPONSES)
        if msg["_reasoning_origin"] != origin:
            continue
        if any(isinstance(item, dict) and _filtered_by_sdk(item) for item in msg["responses_output"]):
            kwargs.setdefault("extra", {})["extra_body"] = {
                "input": kwargs["input"], **cfg.extra_params, **cfg.extra_body,
            }
            return


def _thinking_enabled(cfg: LLMClientConfig, kwargs: dict[str, Any]) -> bool:
    if not (kwargs.get("tools") and cfg.supports_tools and cfg.supports_reasoning):
        return False
    body = kwargs.get("extra_body") or {}
    thinking = body.get("thinking", kwargs.get("thinking"))
    if isinstance(thinking, dict) and (thinking.get("type") == "disabled" or thinking.get("clear_thinking") is True):
        return False
    if body.get("enable_thinking", kwargs.get("enable_thinking")) is False:
        return False
    if body.get("reasoning_effort", kwargs.get("reasoning_effort")) in ("off", "none"):
        return False
    if body.get("preserve_thinking", kwargs.get("preserve_thinking")) is False:
        return False
    spec = cfg.thinking_for(ChatProtocol.CHAT_COMPLETIONS)
    return dispatched_effort(kwargs, responses=False, thinking=spec) != "off"


def _needs_preserve_switch(cfg: LLMClientConfig) -> bool:
    """百炼不同模型的保留默认值不同，按接入协议识别，兼容自定义模型别名。"""
    if cfg.api_type == API_TYPE_DASHSCOPE:
        return True
    if cfg.api_type != API_TYPE_OPENAI:
        return False
    host = urlsplit(cfg.base_url).hostname or ""
    return host.endswith((".maas.aliyuncs.com", ".qianwenaiapi.com")) or (
        host.startswith("dashscope") and host.endswith(".aliyuncs.com")
    )


def add_anthropic_beta(headers: dict[str, str], value: str) -> None:
    """合并用户、缓存与思考功能的 Anthropic beta 标记，避免大小写不同产生重复头。"""
    combined = headers.get("anthropic-beta", "") + "," + value
    headers["anthropic-beta"] = ",".join(dict.fromkeys(v.strip() for v in combined.split(",") if v.strip()))


def apply_chat_replay(cfg: LLMClientConfig, kwargs: dict[str, Any], rejected: set[str]) -> None:
    """只补端点需要且用户未声明的开关，显式关闭、签名块及自定义参数优先。"""
    enabled = _thinking_enabled(cfg, kwargs)
    anthropic = cfg.api_type == API_TYPE_ANTHROPIC
    allowed = _CHAT_FIELDS - rejected if enabled and not anthropic else frozenset()
    body = kwargs.get("extra_body") or {}
    if body.get("thinking_display", kwargs.get("thinking_display")) == "summarized":
        allowed = allowed - {"reasoning_content"}
    kwargs["messages"] = messages_for_replay(
        kwargs["messages"], cfg, ChatProtocol.CHAT_COMPLETIONS, allowed=allowed,
    )
    if not enabled:
        return
    if anthropic:
        thinking = kwargs.get("thinking")
        if _INTERLEAVED_BETA not in rejected and isinstance(thinking, dict) and thinking.get("type") == "enabled":
            add_anthropic_beta(kwargs.setdefault("extra_headers", {}), _INTERLEAVED_BETA)
        return
    if not allowed or "preserve_thinking" in rejected or "preserve_thinking" in kwargs:
        return
    if any("encrypted_content" in m for m in kwargs["messages"]) or (
        any("reasoning_content" in m for m in kwargs["messages"]) and _needs_preserve_switch(cfg)
    ):
        kwargs.setdefault("extra_body", {}).setdefault("preserve_thinking", True)


def remove_rejected_replay(cfg: LLMClientConfig, kwargs: dict[str, Any], exc: Exception) -> str:
    """端点明确拒收时仅移除对应扩展，缺字段、内容策略和临时故障不降级。"""
    if getattr(exc, "status_code", None) not in (400, 422):
        return ""
    error = str(exc).lower()
    if classify_llm_error(exc).category == ErrorCategory.CONTENT_POLICY:
        return ""
    body = kwargs.get("extra_body") or {}
    automatic = "preserve_thinking" in body and not any(
        "preserve_thinking" in source for source in (cfg.extra_body, cfg.extra_params, cfg.request_params)
    )
    for field in REPLAY_PARAMETERS:
        if field not in error or not re.search(
            rf"(?:unknown|unrecognized|unsupported|unexpected|not supported|不支持)[^,;\n]{{0,55}}\b{field}\b"
            rf"|\b{field}\b[^,;\n]{{0,40}}(?:not (?:supported|allowed|permitted)|unsupported|extra_forbidden|不支持)",
            error,
        ):
            continue
        if field == _INTERLEAVED_BETA:
            headers = kwargs.get("extra_headers") or {}
            betas = headers.get("anthropic-beta", "").split(",")
            if field not in betas or any(field in v for v in (cfg.extra_headers or {}).values()):
                continue
            remaining = [v for v in betas if v != field]
            kwargs["extra_headers"] = {k: v for k, v in headers.items() if k != "anthropic-beta"}
            if remaining:
                kwargs["extra_headers"]["anthropic-beta"] = ",".join(remaining)
            return field
        if field == "preserve_thinking":
            if not automatic:
                continue
        else:
            if not any(field in m for m in kwargs.get("messages", [])):
                continue
            kwargs["messages"] = [
                {k: v for k, v in m.items() if k != field} if field in m else m for m in kwargs["messages"]
            ]
        if automatic:
            kwargs["extra_body"] = {k: v for k, v in body.items() if k != "preserve_thinking"}
        return field
    return ""
