"""统一合并抽取参数，不允许附加参数改变目标模型、请求地址或输出协议。

模型看到什么：继承已配置的思考参数、请求扩展和独立输出上限。
token 影响：思考与正文共享输出预算，不扩充输入。
缓存影响：参数仅用于 Cognee 抽取，不影响主对话前缀。
"""

from __future__ import annotations

import copy
import math
from typing import Any
from urllib.parse import urlsplit

from agent.llm.config import DEFAULT_TIMEOUT, LLMClientConfig
from agent.llm.protocol import ChatProtocol
from agent.llm.reasoning import parse_thinking_spec, resolve_thinking_value, set_nested_field
from agent.llm.reply_reasoning import model_effort

from .chat_routing import ChatRoute, uses_responses
from .config import CogneeChatModelConfig
from .errors import CogneeConfigError

_DEFAULT_MAX_TOKENS = 16384
_RESERVED = frozenset({
    "model", "messages", "input", "api_key", "api_base", "base_url", "endpoint", "api_version",
    "custom_llm_provider", "client", "http_client", "aws_bedrock_runtime_endpoint", "azure_endpoint",
    "response_model", "response_format", "tools", "tool_choice", "stream", "max_retries",
    "mock_response", "mock_tool_calls", "fallbacks", "context_window_fallback_dict", "model_list", "max_output_tokens",
    "fallback_model", "fallback_api_key", "fallback_endpoint", "num_retries", "hooks",
})
_BODY_RESERVED = _RESERVED | {
    "max_tokens", "max_completion_tokens", "timeout", "extra_headers",
    "allowed_openai_params", "additional_drop_params", "drop_params",
}


def _param_names(args: dict[str, Any], key: str) -> list[str]:
    names = args.get(key, [])
    if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
        raise CogneeConfigError(f"{key} 必须是字符串数组")
    return names


def _apply_output(args: dict[str, Any], body: dict[str, Any], route: ChatRoute) -> None:
    """保留显式模式要求的参数，避免 LiteLLM 静默过滤或扩展请求体覆盖格式。"""
    required = list(route.mode.required_params)
    if uses_responses(route.model):
        # LiteLLM 合并顶层 verbosity 与 response_format，但 extra_body.text 会替换整个 text。
        for source in (args, body):
            text = source.pop("text", {})
            if not isinstance(text, dict) or text.keys() - {"verbosity"}:
                raise CogneeConfigError("Responses 抽取请求的 text 仅支持设置 verbosity")
            if "verbosity" in text:
                source.setdefault("verbosity", text["verbosity"])
        if "verbosity" in body:
            args.setdefault("verbosity", body.pop("verbosity"))
        if "verbosity" in args:
            required.append("verbosity")
    # 这两个 Instructor 适配器直连原厂 SDK，不接受 LiteLLM 的传输参数。
    if not required or route.provider in {"anthropic", "ollama"}:
        return
    from litellm import get_supported_openai_params

    supported = get_supported_openai_params(model=route.model) or ()
    # 部分协议在参数映射后再次过滤强制选择。用户和模型均明确启用时保留该选择。
    passthrough = [key for key in required if key not in supported or key == "tool_choice"]
    if passthrough:
        allowed = _param_names(args, "allowed_openai_params")
        args["allowed_openai_params"] = list(dict.fromkeys([*allowed, *passthrough]))


def _apply_reasoning(
    body: dict[str, Any], cfg: LLMClientConfig | None, effort: str, route: ChatRoute,
) -> None:
    """按抽取实际使用的协议核对档位。未绑定模型的自定义来源只使用原有请求参数。"""
    if cfg is None or not cfg.supports_reasoning:
        return
    protocol = route.protocol
    spec = parse_thinking_spec(cfg.thinking_for(protocol))
    if spec is None:
        return
    selected = model_effort(cfg, protocol, effort)
    if (not effort or selected != effort) and spec.param.split(".", 1)[0] in body:
        return
    if protocol == ChatProtocol.RESPONSES and not selected:
        return
    value = resolve_thinking_value(spec, selected or "")
    if value is None:
        return
    set_nested_field(body, spec.param, value)
    if selected == "off" and isinstance(body.get("thinking"), dict):
        body["thinking"].pop("budget_tokens", None)


def _apply_budget(args: dict[str, Any], configured: int, thinking: object) -> None:
    """模型元数据和请求体使用相同预算，避免不同适配器读取不同的上限。"""
    budget = args.pop("max_completion_tokens", args.get("max_tokens", _DEFAULT_MAX_TOKENS))
    budget = configured or budget
    if isinstance(budget, bool) or not isinstance(budget, int) or budget <= 0:
        raise CogneeConfigError("模型输出上限必须为正整数")
    args["max_tokens"] = budget
    if isinstance(thinking, dict) and "budget_tokens" in thinking:
        tokens = thinking["budget_tokens"]
        if isinstance(tokens, bool) or not isinstance(tokens, int) or tokens < 0:
            raise CogneeConfigError("思考预算必须为非负整数")
        if tokens >= budget:
            raise CogneeConfigError("思考预算必须小于模型输出上限，请提高输出上限或降低思考等级")


def build_chat_args(chat: CogneeChatModelConfig, cfg: LLMClientConfig | None, route: ChatRoute) -> dict[str, Any]:
    """模型扩展按字段合并，草稿仅覆盖指明的键，不修改任一来源。"""
    args = copy.deepcopy(chat.extra_args)
    overrides = args.pop("extra_body", {})
    headers = args.pop("extra_headers", {})
    if not isinstance(overrides, dict):
        raise CogneeConfigError("抽取模型 extra_args.extra_body 必须是对象")
    if not isinstance(headers, dict) or not all(isinstance(v, str) for v in headers.values()):
        raise CogneeConfigError("抽取模型 extra_headers 必须是字符串键值对")
    conflicts = set(args).intersection(_RESERVED) | set(overrides).intersection(_BODY_RESERVED)
    for params in (args, overrides):
        if isinstance(params.get("text"), dict) and "format" in params["text"]:
            conflicts.add("text.format")
    drops = _param_names(args, "additional_drop_params")
    conflicts.update(key for key in drops if key.partition(".")[0] in _RESERVED)
    if conflicts:
        raise CogneeConfigError(f"抽取模型 extra_args 不能覆盖连接或结构化输出参数: {sorted(conflicts)}")

    defaults = {**cfg.extra_params, **cfg.extra_body} if cfg else {}
    body = {k: copy.deepcopy(v) for k, v in defaults.items() if k not in _BODY_RESERVED and k != "temperature"}
    if isinstance(body.get("text"), dict):
        body["text"].pop("format", None)
        if not body["text"]:
            del body["text"]
    _apply_reasoning(body, cfg, chat.reasoning_effort, route)
    body.update(overrides)
    if "thinking" in args:
        if "thinking" in overrides:
            raise CogneeConfigError("请只在 extra_args 或 extra_body 中配置一次 thinking")
        body.pop("thinking", None)
    if "reasoning_effort" in body:
        args.setdefault("reasoning_effort", body.pop("reasoning_effort"))
    _apply_output(args, body, route)
    if body:
        args["extra_body"] = body
    if cfg and cfg.extra_headers:
        headers = {**cfg.extra_headers, **headers}
    if headers:
        args["extra_headers"] = headers
    timeout = args.setdefault("timeout", cfg.timeout if cfg else DEFAULT_TIMEOUT)
    if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout) or timeout <= 0):
        raise CogneeConfigError("抽取模型 timeout 必须是大于 0 的有限秒数")
    thinking = args.get("thinking", body.get("thinking"))
    _apply_budget(args, chat.max_completion_tokens, thinking)
    if (route.mode.forced_tools and isinstance(thinking, dict) and thinking.get("type") == "enabled"
            and (route.provider == "anthropic" or route.model.startswith("anthropic/"))
            and urlsplit(route.endpoint).hostname in {None, "api.anthropic.com"}):
        raise CogneeConfigError("Anthropic 手动扩展思考与强制工具调用不兼容，请关闭思考或使用 JSON 模式")

    # Cognee 的 Mistral 和 Bedrock Instructor 适配器只从调用参数接收自定义端点。
    if route.mode.wire and route.endpoint:
        if route.provider == "mistral":
            args["api_base"] = route.endpoint
        elif route.provider == "bedrock":
            args["aws_bedrock_runtime_endpoint"] = route.endpoint
    return args
