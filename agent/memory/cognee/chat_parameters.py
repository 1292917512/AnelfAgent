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
from agent.llm.reasoning import parse_thinking_spec, resolve_thinking_value, set_nested_field, to_litellm_effort

from .chat_routing import ChatRoute
from .config import CogneeChatModelConfig
from .errors import CogneeConfigError

_DEFAULT_MAX_TOKENS = 16384
_RESERVED = frozenset({
    "model", "messages", "input", "api_key", "api_base", "base_url", "endpoint", "api_version",
    "custom_llm_provider", "client", "http_client", "aws_bedrock_runtime_endpoint", "azure_endpoint",
    "response_model", "response_format", "tools", "tool_choice", "stream", "max_retries",
    "mock_response", "mock_tool_calls", "fallbacks", "context_window_fallback_dict", "model_list", "max_output_tokens",
})
_BODY_RESERVED = _RESERVED | {"max_tokens", "max_completion_tokens", "max_output_tokens", "timeout", "extra_headers"}


def _apply_reasoning(body: dict[str, Any], cfg: LLMClientConfig | None, effort: str) -> None:
    """独立档位优先。继承档位时保留模型已明确给出的思考参数。"""
    spec = parse_thinking_spec(cfg.thinking if cfg else None)
    inherited = cfg.reasoning_effort if cfg else ""
    if spec is None:
        if effort or inherited:
            body["reasoning_effort"] = to_litellm_effort(effort or inherited)
        return
    if not effort and spec.param.split(".", 1)[0] in body:
        return
    value = resolve_thinking_value(spec, effort or inherited or "medium")
    if value is None:
        if effort:
            raise CogneeConfigError(f"该模型的思考契约不支持 '{effort}'，请选择已声明的档位或自动继承")
        return
    set_nested_field(body, spec.param, value)
    if effort == "off" and isinstance(body.get("thinking"), dict):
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
    conflicts = _RESERVED.intersection(args) | _BODY_RESERVED.intersection(overrides)
    if conflicts:
        raise CogneeConfigError(f"抽取模型 extra_args 不能覆盖连接或结构化输出参数: {sorted(conflicts)}")

    defaults = {**cfg.extra_params, **cfg.extra_body} if cfg else {}
    body = {k: copy.deepcopy(v) for k, v in defaults.items() if k not in _BODY_RESERVED and k != "temperature"}
    _apply_reasoning(body, cfg, chat.reasoning_effort)
    body.update(overrides)
    if "thinking" in args:
        if "thinking" in overrides:
            raise CogneeConfigError("请只在 extra_args 或 extra_body 中配置一次 thinking")
        body.pop("thinking", None)
    if "reasoning_effort" in body:
        args.setdefault("reasoning_effort", body.pop("reasoning_effort"))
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
