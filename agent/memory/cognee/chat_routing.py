"""Cognee 抽取路由。根据宿主协议和输出模式选择 SDK 适配器，不探测网络或读取密钥。

模型看到什么：按所选模式提供 JSON 结构、工具签名或提示词约束。
token 影响：提示词 JSON 会携带抽取 schema，通常增加数百到数千 token。
缓存影响：只选择独立抽取请求的协议，不改变主对话前缀。
"""

from __future__ import annotations

import importlib.util
from dataclasses import dataclass

from agent.llm.config import API_TYPES, DEFAULT_BASE_URLS, LLMClientConfig
from agent.llm.protocol import ChatProtocol, is_native_responses_provider
from agent.llm.url_utils import join_endpoint, split_endpoint_suffix

from .errors import CogneeConfigError

COGNEE_CHAT_PROVIDERS = ("openai", "anthropic", "gemini", "ollama", "custom", "azure", "mistral", "bedrock")
# 通用 LiteLLM 协议可显式指定。增加新协议不得改变已有自动映射的接收方。
AUTO_CHAT_TYPES = frozenset(COGNEE_CHAT_PROVIDERS).intersection(API_TYPES)


@dataclass(frozen=True, slots=True)
class OutputMode:
    """模式声明所需的请求参数，供选项过滤、配置校验与传输共同使用。"""

    wire: str
    required_params: tuple[str, ...] = ()
    provider: str = ""
    dependency: str = ""

    @property
    def forced_tools(self) -> bool:
        return "tool_choice" in self.required_params

    def issue(self, api_type: str, allow_forced: bool) -> str:
        if self.provider and self.provider != api_type:
            return f"{self.wire} 仅适用于 {self.provider} 协议，当前为 {api_type}，请改用自动或通用 JSON 模式"
        if self.forced_tools and not allow_forced:
            return "当前模型不支持强制工具调用，请改用自动或 JSON 模式"
        if self.dependency and importlib.util.find_spec(self.dependency) is None:
            return f"{self.wire} 缺少 {self.dependency} 依赖，请改用自动或通用 JSON 模式"
        return ""


_TOOL_PARAMS = ("tools", "tool_choice")
_OUTPUT_MODES = {
    "": OutputMode(""),
    "json_mode": OutputMode("json_mode", ("response_format",)),
    "json_schema_mode": OutputMode("json_schema_mode", ("response_format",)),
    "markdown_json_mode": OutputMode("markdown_json_mode"),
    "tools": OutputMode("tool_call", _TOOL_PARAMS),
    "anthropic_tools": OutputMode("anthropic_tools", _TOOL_PARAMS, "anthropic", "anthropic"),
    "mistral_tools": OutputMode("mistral_tools", _TOOL_PARAMS, "mistral", "mistralai"),
}
COGNEE_INSTRUCTOR_MODES = tuple(_OUTPUT_MODES)


def allows_forced_tools(cfg: LLMClientConfig | None) -> bool:
    return cfg is None or (cfg.supports_tools and cfg.supports_forced_tool_choice)


def uses_responses(model: str) -> bool:
    """按最终路由识别 Responses，兼容端点指定和模型自带前缀。"""
    prefix, _, name = model.partition("/")
    return name.startswith("responses/") and is_native_responses_provider(prefix)


def available_modes(api_type: str, allow_forced: bool) -> list[str]:
    """只排除确定不兼容的模式。第三方网关的实际能力由固定样例验证。"""
    return [key for key, mode in _OUTPUT_MODES.items() if not mode.issue(api_type, allow_forced)]


@dataclass(frozen=True, slots=True)
class ChatRoute:
    """单次配置的传输身份。模型名、端点与结构化后端必须一起解析。"""

    provider: str
    model: str
    endpoint: str
    mode: OutputMode

    @property
    def protocol(self) -> ChatProtocol:
        """按最终请求路由确定思考协约的适用协议。"""
        return ChatProtocol.RESPONSES if uses_responses(self.model) else ChatProtocol.CHAT_COMPLETIONS


def _ollama_route(model: str, endpoint: str, mode: OutputMode) -> ChatRoute:
    # LiteLLM 走 /api/chat 或 /api/generate；Instructor 的 Ollama 适配器使用 /v1/chat/completions。
    base = endpoint or DEFAULT_BASE_URLS["ollama"]
    for suffix in ("/api/chat", "/api/generate", "/v1"):
        if base.endswith(suffix):
            base = base.removesuffix(suffix)
            break
    name = model.removeprefix("ollama_chat/").removeprefix("ollama/")
    if mode.wire:
        return ChatRoute("ollama", f"ollama/{name}", f"{base}/v1", mode)
    prefix = "ollama" if model.startswith("ollama/") else "ollama_chat"
    return ChatRoute("ollama", f"{prefix}/{name}", base, mode)


def resolve_route(
    *, api_type: str, model: str, endpoint: str, mode_id: str, cfg: LLMClientConfig | None = None,
) -> ChatRoute:
    """显式端点优先于模型协议。普通 Instructor 模式经 LiteLLM，专用模式使用原厂适配器。"""
    mode = _OUTPUT_MODES.get(mode_id)
    if mode is None:
        raise CogneeConfigError(f"不支持的结构化输出模式: '{mode_id}'")
    issue = mode.issue(api_type, allows_forced_tools(cfg))
    if issue:
        raise CogneeConfigError(issue)

    base, suffix = split_endpoint_suffix(endpoint)
    if api_type == "ollama":
        return _ollama_route(model, base, mode)

    # 宿主模型已由 LLMClientConfig 生成完整前缀。自定义来源支持裸模型名和 LiteLLM 全名。
    if cfg is None and (api_type != "custom" or "/" not in model):
        prefix = "openai" if api_type == "custom" else api_type
        if not model.startswith(f"{prefix}/"):
            model = f"{prefix}/{model}"
    prefix, _, name = model.partition("/")
    if not prefix or not name.strip("/"):
        raise CogneeConfigError("模型标识缺少协议或模型名称")
    protocol = suffix or (cfg.chat_protocol if cfg else "")
    if protocol == ChatProtocol.RESPONSES and is_native_responses_provider(prefix):
        model = f"{prefix}/responses/{name.removeprefix('responses/')}"

    provider = api_type if api_type in COGNEE_CHAT_PROVIDERS else "custom"
    if prefix == "anthropic":
        # LiteLLM 的 Anthropic 请求和原厂 SDK 都会追加 /v1/messages。
        base = base.removesuffix("/v1")
    elif prefix == "cohere_chat" and base.endswith(("/v1", "/v2")):
        # LiteLLM Cohere Chat 将 api_base 直接作为最终请求地址。
        base = join_endpoint(base, "/chat")
    if mode.provider == "anthropic":
        return ChatRoute("anthropic", model.removeprefix("anthropic/"), base, mode)
    if api_type == "anthropic" and (cfg or mode.wire):
        provider = "custom"
    if api_type == "mistral" and mode.wire and not mode.provider:
        provider = "custom"
    return ChatRoute(provider, model, base, mode)
