"""
LLMClient — 统一 LLM 客户端（基于 litellm）。

通过 litellm 统一调用 100+ LLM API，自动处理协议转换：
- openai:    OpenAI 兼容 API（含 MiniMax、硅基流动等）
- anthropic: Anthropic API（含 Claude）
- ollama:    Ollama 本地模型

支持深度思考/推理内容提取（reasoning_content）。

Model Experience：辅助识图仅接收图片与分析要求，模型协约支持关闭时默认关闭额外推理，可独立配置或按次覆盖。
Token：减少简单识图的推理消耗，URL 结构纠错只重发给明确拒绝该写法的聊天端点。
缓存：辅助识图参数不修改主对话消息或稳定前缀。
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import aclosing, asynccontextmanager, contextmanager
from functools import partial
from typing import Any, AsyncGenerator, Dict, List, Optional, Set, TypeVar
from uuid import uuid4

import httpx
import litellm

from agent.llm import chat_tool_calls as _tc
from agent.llm import model_info as _mi
from agent.llm import probe as _probe
from agent.llm import response_parsing as _rp
from agent.llm.admission import RequestScheduler
from agent.llm.builtin_recovery import BuiltinRun
from agent.llm.builtin_tools import BuiltinPlan, plan_tools
from agent.llm.changes import models_changed
from agent.llm.config import (
    _RESERVED_REQUEST_PARAMS,
    API_TYPE_ANTHROPIC,
    API_TYPE_AZURE,
    API_TYPE_BEDROCK,
    API_TYPE_CEREBRAS,
    API_TYPE_CLOUDFLARE,
    API_TYPE_COHERE,
    API_TYPE_DASHSCOPE,
    API_TYPE_DEEPSEEK,
    API_TYPE_FIREWORKS_AI,
    API_TYPE_GEMINI,
    API_TYPE_GROQ,
    API_TYPE_HUGGINGFACE,
    API_TYPE_MISTRAL,
    API_TYPE_OLLAMA,
    API_TYPE_OPENAI,
    API_TYPE_OPENROUTER,
    API_TYPE_PERPLEXITY,
    API_TYPE_SAMBANOVA,
    API_TYPE_TOGETHER_AI,
    API_TYPE_VERTEX_AI,
    API_TYPE_VOLCENGINE,
    API_TYPE_XAI,
    API_TYPES,
    DEFAULT_TIMEOUT,
    LLMClientConfig,
    ModelType,
)
from agent.llm.embeddings import InvalidEmbedding, ordered_embeddings
from agent.llm.image_recovery import repair_chat_image_urls
from agent.llm.network import ModelHTTPClient, ModelHTTPHandler, model_network, model_request, network_stream
from agent.llm.protocol import ChatProtocol, is_native_responses_provider
from agent.llm.providers import DRIVERS, ProviderError, get_driver
from agent.llm.providers.catalog import CATALOG
from agent.llm.providers.embedding import embedding_route
from agent.llm.providers.rejections import rejected_parameter
from agent.llm.providers.speed import SPEED_FIELDS, SpeedRun
from agent.llm.providers.speed import capabilities as speed_capabilities
from agent.llm.providers.temperature import TEMPERATURE_FIELDS, TemperatureCapability, resolve_temperature
from agent.llm.providers.temperature import capability as temperature_capability
from agent.llm.reasoning import (
    REASONING_FIELDS,
    effort_field,
    endpoint_key,
    normalize_effort,
    parse_thinking_spec,
    resolve_thinking_value,
    set_nested_field,
    to_litellm_effort,
)
from agent.llm.reasoning_replay import (
    REPLAY_PARAMETERS,
    add_anthropic_beta,
    apply_chat_replay,
    apply_responses_replay,
    messages_for_replay,
    remove_rejected_replay,
)
from agent.llm.reply_reasoning import EffortChoices, ReplyPreference, effort_choices, model_effort
from agent.llm.request_observation import RequestObservation
from agent.llm.resilience.classifier import ErrorCategory, classify_llm_error
from agent.llm.types import (
    ChatResult,
    ChatStreamDelta,
    ImageContent,
    ModelWindow,
    TextCompletionResult,
    VideoContent,
)
from agent.llm.url_utils import join_endpoint
from core.entity import BaseEntity, EntityType
from core.log import debug, info, log

_EmbeddingInput = TypeVar("_EmbeddingInput", str, dict[str, str])

litellm.suppress_debug_info = True
litellm.drop_params = True
litellm.local_model_cost_map = True


__all__ = [
    "API_TYPE_ANTHROPIC",
    "API_TYPE_AZURE",
    "API_TYPE_BEDROCK",
    "API_TYPE_CEREBRAS",
    "API_TYPE_CLOUDFLARE",
    "API_TYPE_COHERE",
    "API_TYPE_DASHSCOPE",
    "API_TYPE_DEEPSEEK",
    "API_TYPE_FIREWORKS_AI",
    "API_TYPE_GEMINI",
    "API_TYPE_GROQ",
    "API_TYPE_HUGGINGFACE",
    "API_TYPE_MISTRAL",
    "API_TYPE_OLLAMA",
    "API_TYPE_OPENAI",
    "API_TYPE_OPENROUTER",
    "API_TYPE_PERPLEXITY",
    "API_TYPE_SAMBANOVA",
    "API_TYPE_TOGETHER_AI",
    "API_TYPE_VERTEX_AI",
    "API_TYPE_VOLCENGINE",
    "API_TYPE_XAI",
    "API_TYPES",
    "DEFAULT_TIMEOUT",
    "LLMClient",
    "LLMClientConfig",
    "LLMNotConfiguredError",
    "ModelType",
]


class LLMNotConfiguredError(RuntimeError):
    """未配置可调用模型时抛出的明确异常。"""


def _cache_affinity_pool_size() -> int:
    """缓存亲和连接池大小（配置 anthropic_cache_pool_size，默认 4）。"""
    from core.config import get_config_int
    return get_config_int("anthropic_cache_pool_size", 4)


def _clean_message_surrogates(msg: dict) -> dict:
    """清洗消息中的孤代理字符（仅文本部分；图片等多模态部件不动）。

    零拷贝：未检出孤代理时原样返回原 dict 引用；
    检出时浅拷贝消息与 content 列表，绝不污染调用方的对话历史。
    """
    from core.sanitizer import clean_surrogates, has_surrogates

    content = msg.get("content")
    if isinstance(content, str):
        if has_surrogates(content):
            return {**msg, "content": clean_surrogates(content)}
        return msg
    if isinstance(content, list):
        dirty_idx = [
            i for i, part in enumerate(content)
            if isinstance(part, dict)
            and isinstance(part.get("text"), str)
            and has_surrogates(part["text"])
        ]
        if not dirty_idx:
            return msg
        new_content = list(content)
        for i in dirty_idx:
            part = new_content[i]
            new_content[i] = {**part, "text": clean_surrogates(part["text"])}
        return {**msg, "content": new_content}
    return msg


def _responses_tool_choice(tool_choice: Any) -> Any:
    """Chat Completions 格式的 tool_choice 转 Responses 格式（其余原样透传）。"""
    if isinstance(tool_choice, dict) and tool_choice.get("type") == "function":
        func = tool_choice.get("function")
        name = func.get("name") if isinstance(func, dict) else None
        if name:
            return {"type": "function", "name": name}
    return tool_choice


class LLMClient(BaseEntity):
    """统一 LLM 客户端（基于 litellm）。

    实现 ChatModel 协议，可直接注入到 Mind。
    litellm 自动处理 OpenAI / Anthropic / Ollama 等协议差异。
    深度思考内容通过 ChatResult.reasoning_content 返回。
    """

    _entity_type = EntityType.MODEL
    _entity_description = "LLM 客户端 (litellm 统一接口)"
    _entity_version = "4.0.0"
    _entity_tags: List[str] = []

    def __init__(self, config: Optional[LLMClientConfig] = None, *, requests: RequestScheduler | None = None,
                 **kwargs: Any) -> None:
        self.config = config or LLMClientConfig()
        self.requests = requests or RequestScheduler()
        self.config_revision = uuid4().hex
        self.speed_scope = uuid4().hex
        self.temperature_scope = uuid4().hex
        self._entity_tags = [
            "AI Services", "LLM", f"model:{self.config.model}",
        ]
        self._http_client: Optional[ModelHTTPClient] = None
        # 缓存亲和小连接池（懒创建，随 close 关闭；见 ModelHTTPHandler）
        self._http_handler: Optional[ModelHTTPHandler] = None
        # 从端点 400 报错中学习到的 max_tokens 实际上限（本次运行内有效）
        self._learned_output_cap: Optional[int] = None
        # 从端点 400 报错中学习到的「不支持强制 tool_choice」（本次运行内有效）
        self._learned_no_forced_tool_choice: bool = False
        self._learned_no_system_cache = False
        # 从端点 400 报错中学习到的「本端点不接受的参数」集合（本次运行内有效）
        self._learned_dropped_params: Set[str] = set()
        # chat_completions 不支持的内置工具类型已告警标记（每客户端只告警一次）
        self._builtin_chat_warned: bool = False
        # auto 协议下学到「端点未实现 /responses」（404），本次运行内回退
        # chat_completions；显式 chat_protocol=responses 不触发（绝对 native）
        self._responses_native_blocked: bool = False
        super().__init__()
        info(
            f"LLMClient [{self.config.name}] 已创建: "
            f"model={self.config.litellm_model}, "
            f"base_url={self.config.base_url}"
            f", network={self.config.proxy_mode}",
            tag="模型",
        )

    @property
    def model(self) -> str:
        return self.config.model

    @property
    def _litellm_api_base(self) -> str:
        """Chat 与 Responses 共享实际适配器要求的基础地址。"""
        return CATALOG[self.config.api_type].chat.api_base(self.config.base_url)

    def _apply_extra_headers(self, kwargs: Dict[str, Any]) -> None:
        """注入自定义请求头（用户配置最后合并，可覆盖鉴权头等任意头）。

        1h 缓存 TTL 时自动携带 Anthropic extended-cache-ttl beta 头
        （官方端点缺此头会 400；见 llm/prompt_cache）。
        """
        from agent.llm.prompt_cache import anthropic_ttl_beta_headers
        headers = anthropic_ttl_beta_headers(self.config.api_type)
        for name, value in (self.config.extra_headers or {}).items():
            if self.config.api_type == API_TYPE_ANTHROPIC and name.lower() == "anthropic-beta":
                add_anthropic_beta(headers, value)
            else:
                headers[name] = value
        if headers:
            kwargs["extra_headers"] = headers

    # ------------------------------------------------------------------
    # litellm 调用参数构建
    # ------------------------------------------------------------------

    def _gen_params(self, options: Optional[dict] = None, *, effort: str | None = None) -> Dict[str, Any]:
        """合并默认生成参数与调用时覆盖。

        Anthropic 不允许 temperature 和 top_p 同时存在，只传 temperature。
        其余不支持的参数由 litellm.drop_params=True 自动处理。
        """
        params: Dict[str, Any] = {}
        if self.config.top_p is not None and self.config.api_type != API_TYPE_ANTHROPIC:
            params["top_p"] = self.config.top_p
        if self.config.max_tokens and self.config.max_tokens > 0:
            params["max_tokens"] = self.config.max_tokens
        elif self.config.api_type == API_TYPE_ANTHROPIC:
            # Anthropic 协议强制要求 max_tokens：未显式配置时按模型能力推断
            params["max_tokens"] = self._infer_anthropic_max_tokens()
        if self.config.frequency_penalty:
            params["frequency_penalty"] = self.config.frequency_penalty
        if self.config.presence_penalty:
            params["presence_penalty"] = self.config.presence_penalty
        if options:
            params.update(options)
            params.pop("_reply_speed", None)
        pref = params.pop("_reply_temperature", None)
        caps = self.temperature_capability
        requested = params.pop("temperature", None)
        if isinstance(pref, ReplyPreference) and self.accepts_temperature(pref):
            requested = pref.temperature
        value = resolve_temperature(
            self.config, caps, effort=effort, requested=requested, purpose=params.pop("_purpose_temperature", None),
        )
        if value is not None:
            params["temperature"] = value
        if self.config.api_type == API_TYPE_ANTHROPIC:
            params.pop("top_p", None)
        self._drop_learned_params(params)
        return params

    _ANTHROPIC_DEFAULT_MAX_TOKENS = 65536

    @property
    def model_window(self) -> ModelWindow:
        """每次以同一份端点配置和协议元数据确定窗口。"""
        return _mi.resolve_model_window(self.config, self.get_model_info(self.config.litellm_model))

    @property
    def input_window(self) -> int:
        """当前路由的输入窗口。零代表未知，输出上限不参与推断。"""
        return self.model_window.limit

    def _describe_output_budget(self) -> int:
        """图片/视频描述的输出预算：模型级显式配置 > 全局配置项 > 激进默认。

        Responses 的 max_output_tokens 与 Anthropic 的 max_tokens 都把思考
        token 计入预算，小预算会被推理独占烧光（正文为空），故默认值按
        推理模型最坏余量取；预算只封顶不定价，端点上限更低时经报错
        自适应钳制。
        """
        if self.config.max_tokens and self.config.max_tokens > 0:
            return self.config.max_tokens
        from core.config import get_config_int
        return get_config_int("describe_output_budget", 16384)

    def _infer_anthropic_max_tokens(self) -> int:
        """推断 Anthropic 输出预算。

        优先级：端点报错学习到的实际上限 > litellm 模型信息 max_output_tokens
        > 激进默认值。不能用 litellm 的 max_tokens 键——它是上下文窗口
        （自定义模型注册时即按 context_window 写入），当作输出预算会超出
        端点限制导致 400。模型需要特定上限时在配置显式设 max_tokens。
        """
        if self._learned_output_cap:
            return self._learned_output_cap
        try:
            info = self.get_model_info(self.config.litellm_model)
            cap = info.get("max_output_tokens")
            if cap:
                return int(cap)
        except Exception:
            pass
        if not getattr(self, "_fallback_budget_logged", False):
            self._fallback_budget_logged = True
            debug(
                f"LLMClient [{self.config.name}] 未配置 max_tokens 且查不到模型输出上限，"
                f"使用默认值 {self._ANTHROPIC_DEFAULT_MAX_TOKENS}"
                "（超限时会按端点报错自动钳制，也可在模型配置中显式指定）",
                tag="模型",
            )
        return self._ANTHROPIC_DEFAULT_MAX_TOKENS

    # 端点报错中输出上限的两种常见表述：
    #   "Range of max_tokens should be [1, 131072]"      (阿里云/千问系)
    #   "does not support max tokens > 524288"           (MiniMax 系)
    # Responses 端点的对应字段名为 max_output_tokens，一并识别
    _MAX_TOKENS_RANGE_RE = re.compile(r"\[\s*1\s*,\s*(\d+)\s*\]")
    _MAX_TOKENS_GT_RE = re.compile(
        r"max(?:imum)?[ _](?:output[ _])?tokens?\s*>\s*(\d+)", re.IGNORECASE,
    )

    @classmethod
    def _parse_output_cap_from_error(cls, exc: Exception) -> Optional[int]:
        """从 400 报错文本中解析端点的输出上限，解析不到返回 None。"""
        if getattr(exc, "status_code", None) != 400 and not isinstance(
            exc, litellm.BadRequestError
        ):
            return None
        lowered = str(exc).lower()
        if not any(
            s in lowered
            for s in ("max_tokens", "max tokens", "max_output_tokens", "max output tokens")
        ):
            return None
        m = cls._MAX_TOKENS_RANGE_RE.search(lowered) or cls._MAX_TOKENS_GT_RE.search(lowered)
        if not m:
            return None
        cap = int(m.group(1))
        return cap if cap > 0 else None

    # ------------------------------------------------------------------
    # 端点参数自适应学习
    # ------------------------------------------------------------------

    # (参数名, 错误模式正则)：命中即把参数从 kwargs 移除并缓存学习结果
    _DROP_PARAM_RULES: tuple = (
        ("prompt_cache_key",
         r"(?:unknown|unsupported|unrecognized|unexpected|not supported|not permitted)[^\n]{0,64}\bprompt_cache_key\b"
         r"|\bprompt_cache_key\b[^\n]{0,64}(?:not supported|unsupported|not allowed|not permitted|extra_forbidden)"),
        ("temperature",
         r"invalid\s+temperature|\btemperature\b[^a-z]{0,16}(?:(?:is |does )?not\s+support|only[^a-z]{0,24}allowed|unsupported)"
         r"|(?:unsupported (?:parameter|value)|does not support)[^a-z]{0,12}temperature\b"),
        ("top_p",
         r"invalid\s+top_p|top_p[^a-z]{0,16}(?:not\s+support|unsupported)"),
    )

    def _learn_param_rejection(self, exc: Exception, kwargs: Dict[str, Any]) -> bool:
        """从端点 400 报错学习「本端点不接受某参数」，命中即把参数从 kwargs 移除并缓存。"""
        if getattr(exc, "status_code", None) not in (400, 422) and not isinstance(exc, litellm.BadRequestError):
            return False
        msg = str(exc).lower()
        rejected, code = rejected_parameter(exc)
        for param, pattern in self._DROP_PARAM_RULES:
            target = kwargs
            if param == "prompt_cache_key" and param not in target:
                target = kwargs.get("extra") or {}
            unsupported = rejected == param == "temperature" and code in {"unsupported_parameter", "unsupported_value"}
            if not isinstance(target, dict) or target.get(param) is None or not (unsupported or re.search(pattern, msg)):
                continue
            target.pop(param)
            self._learned_dropped_params.add(param)
            if param == "temperature":
                self.temperature_scope = uuid4().hex
                models_changed()
            info(
                f"LLMClient [{self.config.name}] 端点拒绝参数 {param}"
                "，已移除并重试，本次运行内缓存",
                tag="模型",
            )
            return True
        return False

    def _drop_learned_params(self, kwargs: Dict[str, Any]) -> None:
        """构造请求末尾的预防性过滤：已学习被拒参数不再下发。"""
        if not self._learned_dropped_params:
            return
        for param in self._learned_dropped_params:
            kwargs.pop(param, None)

    def _learn_output_cap(self, exc: Exception, kwargs: Dict[str, Any], key: str) -> bool:
        """从端点 400 报错学习输出上限并钳制 kwargs[key]，命中返回 True 以重试。

        chat_completions 通道 key 为 max_tokens，Responses 通道为
        max_output_tokens；学习结果本次运行内缓存（_learned_output_cap），
        两通道构建请求时均预防性钳制。
        """
        new_cap = self._parse_output_cap_from_error(exc)
        current = kwargs.get(key)
        if new_cap is None or not current or current <= new_cap:
            return False
        self._learned_output_cap = new_cap
        kwargs[key] = new_cap
        info(
            f"LLMClient [{self.config.name}] 端点限制 {key} ≤ {new_cap}"
            f"（原请求 {current}），已钳制并重试，本次运行内缓存",
            tag="模型",
        )
        return True

    async def _start_completion(self, kwargs: Dict[str, Any], request_observer: RequestObservation | None = None) -> Any:
        """发起 litellm.acompletion：端点报错自适应学习后重试。

        端点明确拒绝缓存标记时恢复原消息。另可学习强制 tool_choice、
        max_tokens 上限和采样参数限制。
        学习结果本次运行内缓存，同模型后续请求直接规避，实现新模型零配置
        自适应。每类修复各自收敛，循环不会无限重试。
        """
        kwargs.setdefault("max_retries", 0)
        repaired_images = False
        while True:
            request = kwargs
            if (kwargs.get("messages") and self.config.cache_system_prompt and not self._learned_no_system_cache
                    and self.config.api_type == API_TYPE_OPENAI and self.config.has_type(ModelType.CHAT)):
                from agent.llm.prompt_cache import cache_system_prefix
                cached = cache_system_prefix(kwargs["messages"])
                if cached is not kwargs["messages"]:
                    request = {**kwargs, "messages": cached}
            cache_applied = request is not kwargs
            try:
                if request_observer is not None:
                    if request_observer.speed:
                        request = dict(request)
                        request_observer.speed.apply(request)
                    await request_observer.record(
                        request, ChatProtocol.CHAT_COMPLETIONS, self.config.api_type,
                        thinking=self.config.thinking_for(ChatProtocol.CHAT_COMPLETIONS),
                    )
                async with model_request(self._get_http_client(), CATALOG[self.config.api_type].chat, request):
                    response = await litellm.acompletion(**request)
                if request_observer and request_observer.speed and not request.get("stream"):
                    request_observer.speed.observe(response)
                return response
            except Exception as exc:
                if (cache_applied and getattr(exc, "status_code", None) in (400, 422)
                        and "cache_control" in str(exc).lower()):
                    self._learned_no_system_cache = True
                    info(f"LLMClient [{self.config.name}] 端点拒绝 cache_control，已恢复原消息并重试", tag="模型")
                    continue
                if rejected := remove_rejected_replay(self.config, kwargs, exc):
                    self._learned_dropped_params.add(rejected)
                    info(f"LLMClient [{self.config.name}] 端点拒绝 {rejected}，已移除该扩展并重试", tag="模型")
                    continue
                if self._learn_tool_choice_rejection(exc, kwargs):
                    kwargs["tool_choice"] = "auto"
                    continue
                if self._learn_output_cap(exc, kwargs, "max_tokens"):
                    continue
                if self._learn_param_rejection(exc, kwargs):
                    continue
                if not repaired_images and (alternate := repair_chat_image_urls(exc, kwargs.get("messages", []))):
                    repaired_images = True
                    kwargs = {**kwargs, "messages": alternate}
                    continue
                raise

    def _learn_tool_choice_rejection(self, exc: Exception, kwargs: Dict[str, Any]) -> bool:
        """从端点 400 报错学习「不支持强制 tool_choice」，命中即降级为 auto 并缓存。"""
        tool_choice = kwargs.get("tool_choice")
        if tool_choice is None or tool_choice in ("auto", "none"):
            return False
        if getattr(exc, "status_code", None) != 400 and not isinstance(
            exc, litellm.BadRequestError
        ):
            return False
        msg = str(exc).lower()
        if "tool_choice" not in msg:
            return False
        # 命中形态：not support / incompatible with / not allowed / invalid
        if not re.search(
            r"not\s+support|incompatible|not\s+allow|invalid\s+tool_choice|tool_choice[^a-z]{0,16}invalid",
            msg,
        ):
            return False
        self._learned_no_forced_tool_choice = True
        info(
            f"LLMClient [{self.config.name}] 端点拒绝强制 tool_choice"
            f"（请求值 {tool_choice!r}），已降级为 auto 并重试，本次运行内缓存",
            tag="模型",
        )
        return True

    def _get_http_client(self) -> ModelHTTPClient:
        """返回复用连接池、实时读取全局路由的模型客户端。"""
        if self._http_client is None or self._http_client.is_closed:
            self._http_client = ModelHTTPClient(
                lambda: self.config.proxy_mode, self.config.timeout,
                _cache_affinity_pool_size() if self.config.cache_affinity else 100,
            )
        self._http_client.timeout = httpx.Timeout(self.config.timeout)
        return self._http_client

    def _get_http_handler(self) -> ModelHTTPHandler:
        affinity = self.config.cache_affinity
        if affinity is None:
            affinity = self.config.api_type == API_TYPE_ANTHROPIC
        if self._http_handler is None:
            self._http_handler = ModelHTTPHandler(
                lambda: self.config.proxy_mode,
                _cache_affinity_pool_size() if affinity else 100,
                self.config.timeout,
            )
        return self._http_handler

    def _request_cache_key(self, observer: RequestObservation | None) -> str:
        """重试沿用同一逻辑请求的键，各候选只依据自己的协议能力决定是否发送。"""
        if not CATALOG[self.config.api_type].prompt_cache_key or "prompt_cache_key" in self._learned_dropped_params:
            return ""
        if observer is not None:
            return observer.cache_key
        from agent.llm.prompt_cache import session_cache_key
        return session_cache_key()

    def _build_kwargs(
            self,
            messages: list[dict],
            options: Optional[dict] = None,
            tools: Optional[list[dict]] = None,
            tool_choice: Optional[Any] = None,
            *,
            stream: bool = False,
            observer: RequestObservation | None = None,
    ) -> Dict[str, Any]:
        """构建 litellm 调用参数。"""
        self._ensure_configured()
        params = dict(options or {})
        effort = self._resolve_effort(params)
        params = self._gen_params(params, effort=effort)
        adapted = self._adapt_messages(messages)

        kwargs: Dict[str, Any] = {
            "model": self.config.litellm_model,
            "messages": adapted,
            "timeout": self.config.timeout,
            **params,
        }
        # 已学习到的端点输出上限：钳制一切来源（配置/会话覆盖）的 max_tokens
        if self._learned_output_cap and kwargs.get("max_tokens"):
            kwargs["max_tokens"] = min(kwargs["max_tokens"], self._learned_output_cap)
        api_base = self._litellm_api_base
        if api_base:
            kwargs["api_base"] = api_base
        if self.config.api_key:
            kwargs["api_key"] = self.config.api_key
        if tools:
            merged_tools, builtin_patch = self._merge_builtin_tools(
                tools, tool_choice if tool_choice is not None else params.get("tool_choice"),
                observer.builtin if observer else None, params,
            )
            if merged_tools:
                kwargs["tools"] = self._apply_tools_cache_breakpoint(merged_tools, adapted)
            elif builtin_patch:
                # 仅剩由协议开关承载的内置工具，空函数数组及对应的 auto 会被部分端点拒绝。
                kwargs.pop("tool_choice", None)
                tool_choice = None
            if builtin_patch:
                # 内置工具转译产物（enable_search 等）先行播种，
                # 后续思考方言适配与用户 extra_body 依次覆盖，用户配置最高优先
                kwargs["extra_body"] = {**builtin_patch, **(kwargs.get("extra_body") or {})}
        if tool_choice is not None:
            kwargs["tool_choice"] = self._resolve_tool_choice(tool_choice)
        if stream:
            kwargs["stream"] = True

        if CATALOG[self.config.api_type].chat.client == "handler":
            kwargs["client"] = self._get_http_handler()

        if cache_key := self._request_cache_key(observer):
            kwargs["prompt_cache_key"] = cache_key

        if self.config.supports_reasoning and (effort or self.config.thinking):
            # 有 effort 或声明了 thinking 契约都应用：effort 为空时开关型契约
            # 用 on 值（恒开模型），有档位契约无档可填则跳过
            self._apply_thinking_payload(effort, kwargs)

        # 用户扩展参数最后合并：
        # body 完全构造（含思考方言适配）之后，用户 JSON 浅合并覆盖，
        # 同名字段以用户配置为准——保证高级用户永远有最高优先级逃生舱。
        extra = dict(self.config.extra_params)
        extra.update(self.config.extra_body)
        extra.pop("temperature", None)
        if self.config.supports_reasoning and self.config.api_type != API_TYPE_ANTHROPIC:
            # reasoning_split 为自动默认值，用户显式配置优先
            extra = {"reasoning_split": True, **extra}
        if extra:
            existing = dict(kwargs.get("extra_body") or {})
            existing.update(extra)
            kwargs["extra_body"] = existing
        self._merge_request_params(kwargs, _RESERVED_REQUEST_PARAMS, sampling=True)
        self._apply_extra_headers(kwargs)
        apply_chat_replay(self.config, kwargs, self._learned_dropped_params)

        return kwargs

    def _apply_thinking_payload(self, effort: Optional[str], kwargs: Dict[str, Any]) -> None:
        """按模型 thinking 协约把已确认的档位填进请求。

        核心零模型特判：契约（字段路径 + 档位映射 + 关闭值）由模型配置声明，
        这里只做"读契约填值"。effort 为空时：开关型契约用 on 值（恒开模型
        默认开启思考），有档位契约无档可填则跳过。下发载体按 api_type 区分
        （litellm 行为差异）：openai 兼容通道 extra_body 由 SDK 展开进请求体
        顶层；anthropic 兼容通道直发 body 不展开 extra_body、未收录模型顶层
        字段又被能力表卡住，故填顶层字段 + allowed_openai_params 白名单放行。
        """
        spec = parse_thinking_spec(self.config.thinking_for(ChatProtocol.CHAT_COMPLETIONS))
        if spec is None:
            return
        value = resolve_thinking_value(spec, effort or "")
        if value is None:
            return
        dotted = spec.param
        if self.config.api_type == API_TYPE_ANTHROPIC:
            set_nested_field(kwargs, dotted, value)
            # 白名单放行用字段根名（litellm 按 kwarg 名匹配，不认点号路径）
            root = dotted.split(".", 1)[0]
            allowed = list(kwargs.get("allowed_openai_params") or [])
            if root not in allowed:
                kwargs["allowed_openai_params"] = allowed + [root]
        else:
            extra = dict(kwargs.get("extra_body") or {})
            set_nested_field(extra, dotted, value)
            kwargs["extra_body"] = extra

    def _resolve_effort(
        self, params: Dict[str, Any], protocol: ChatProtocol = ChatProtocol.CHAT_COMPLETIONS,
    ) -> Optional[str]:
        """解析本次调用的规范思考等级，并弹出 params 中的 reasoning_effort。

        优先级：调用方 options > 每模型专属配置（config.reasoning_effort）；
        按次等级由上层（任务/心跳/会话参数）注入 options，不在此处理。
        模型不支持思考（supports_reasoning=False）时静默忽略。
        返回 None 表示本次不下发 effort；调用方显式传入非法值抛 ValueError。
        """
        raw = params.pop("reasoning_effort", None)
        pref = params.pop("_reply_effort", None)
        # 模型故障转移或协议切换后，必须按实际出站目标重新校验。
        if (isinstance(pref, ReplyPreference) and pref.model_id == self.config.name
                and pref.effort in effort_choices(self.config, protocol).levels):
            raw = pref.effort
        effort = normalize_effort(raw)
        if raw is not None and not effort and str(raw).strip():
            raise ValueError(f"无效的 reasoning_effort: {raw}")
        return model_effort(self.config, protocol, effort)

    def _ensure_configured(self) -> None:
        if not self.config.model.strip():
            raise LLMNotConfiguredError("尚未配置可用的 LLM 模型")
        _mi.ensure_request_metadata(self.config.litellm_model)

    def _resolve_tool_choice(self, tool_choice: Any) -> Any:
        """端点不接受强制工具选择时，将强制值降级为 auto。

        强制值包括字符串 required 与指定工具的 object 形式
        （OpenAI {"type": "function"} / Anthropic {"type": "any"|"tool"}）。
        auto / none 与 thinking 模式兼容，原样保留。
        显式配置 supports_forced_tool_choice=false 是用户已知的预期行为，
        静默降级；仅 _learned_no_forced_tool_choice（端点 400 报错学习、
        配置预判失败）触发的降级记录 WARNING（每客户端首次）：
        强制约束意外失效是内心独白类问题的重要排查线索，不应无迹可寻。
        """
        if self.config.supports_forced_tool_choice and not self._learned_no_forced_tool_choice:
            return tool_choice
        resolved = tool_choice
        if isinstance(tool_choice, str):
            resolved = tool_choice if tool_choice in ("auto", "none") else "auto"
        elif isinstance(tool_choice, dict):
            resolved = tool_choice if tool_choice.get("type") in ("auto", "none") else "auto"
        if (
            resolved != tool_choice
            and self.config.supports_forced_tool_choice
            and not getattr(self, "_tool_choice_downgrade_warned", False)
        ):
            self._tool_choice_downgrade_warned = True
            log(
                f"端点不支持强制工具选择，tool_choice 已降级为 auto "
                f"(请求值: {tool_choice!r}, model={self.config.model})",
                "WARNING", tag="LLM",
            )
        return resolved

    def get_runtime_issues(self) -> List[str]:
        """运行时学习到的端点限制（会话内自适应生效，重启失效）。

        供 list_models/get_current_model 展示，AI 发现后可通过
        update_model_config 将修复固化为持久配置，避免重启后重踩。
        """
        issues: List[str] = []
        for field in REPLAY_PARAMETERS:
            if field in self._learned_dropped_params:
                issues.append(f"端点拒绝 {field}，已停用该推理回传扩展")
        if self._learned_no_system_cache:
            issues.append("端点拒绝 cache_control，已停用系统提示词显式缓存（可关闭 cache_system_prompt）")
        if self._learned_no_forced_tool_choice:
            issues.append(
                "端点拒绝强制 tool_choice（已降级为 auto，"
                "可用 update_model_config 将 supports_forced_tool_choice 固化为 false）"
            )
        if self._learned_output_cap:
            issues.append(
                f"端点限制 max_tokens ≤ {self._learned_output_cap}（已钳制，"
                f"可用 update_model_config 将 max_tokens 固化为 {self._learned_output_cap}）"
            )
        return issues

    def _merge_request_params(
        self,
        kwargs: Dict[str, Any],
        reserved: "set[str] | frozenset[str]",
        *,
        sampling: bool = False,
    ) -> None:
        collisions = reserved.intersection(self.config.request_params)
        if collisions:
            raise ValueError(f"request_params 不允许覆盖保留参数: {sorted(collisions)}")
        kwargs.update({key: value for key, value in self.config.request_params.items()
                       if not sampling or key != "temperature"})

    def _adapt_messages(self, messages: list[dict]) -> list[dict]:
        """合并头部连续 system 消息为一条，非头部 system 转 user。

        任一头部 system 携带 cache_control（Anthropic Prompt Caching 断点）时，
        合并输出 content block 列表并逐块保留断点；否则维持字符串/块合并原行为。
        出口清洗：字符串内容过孤代理清理（lone surrogate 会让部分
        提供商直接 400，整轮作废）。仅在检出时浅拷贝，零污染原列表。
        """
        head_systems: list[dict] = []
        rest_start = 0
        for i, msg in enumerate(messages):
            if msg.get("role") == "system":
                head_systems.append(msg)
                rest_start = i + 1
            else:
                break

        adapted: list[dict] = []
        if head_systems:
            contents = [m.get("content", "") for m in head_systems]
            has_breakpoint = any(m.get("cache_control") for m in head_systems)
            if not has_breakpoint and all(isinstance(item, str) for item in contents):
                merged: Any = "\n\n".join(item for item in contents if item)
            else:
                merged_parts: list[dict[str, Any]] = []
                for msg, item in zip(head_systems, contents, strict=False):
                    cache_control = msg.get("cache_control")
                    if isinstance(item, str):
                        if item:
                            part: dict[str, Any] = {"type": "text", "text": item}
                            if cache_control:
                                part["cache_control"] = cache_control
                            merged_parts.append(part)
                    elif isinstance(item, list):
                        parts = [p for p in item if isinstance(p, dict)]
                        if cache_control and parts:
                            # 断点作用于该消息的最后一个块（覆盖其全部前缀）
                            parts[-1] = {**parts[-1], "cache_control": cache_control}
                        merged_parts.extend(parts)
                merged = merged_parts
            adapted.append({"role": "system", "content": merged})

        for msg in messages[rest_start:]:
            if msg.get("role") == "system":
                adapted.append({**msg, "role": "user"})
            else:
                adapted.append(msg)

        return [_clean_message_surrogates(m) for m in adapted]

    def _builtin_plan(
        self, protocol: ChatProtocol, choice: Any, run: BuiltinRun | None, overrides: dict | None = None,
    ) -> BuiltinPlan:
        plan = plan_tools(self.config, protocol, choice, disabled=bool(run and run.local_only), overrides=overrides)
        if run:
            run.select(plan)
        if plan.skipped and not self._builtin_chat_warned:
            self._builtin_chat_warned = True
            log(f"模型 [{self.config.name}] 的 {protocol.value} 通道跳过不支持的内置工具，保留本地函数",
                "WARNING", tag="模型")
        return plan

    def _merge_builtin_tools(
        self, tools: list[dict], choice: Any = None, run: BuiltinRun | None = None, overrides: dict | None = None,
    ) -> tuple[list[dict], Dict[str, Any]]:
        plan = self._builtin_plan(ChatProtocol.CHAT_COMPLETIONS, choice, run, overrides)
        return plan.merge(tools, responses=False), plan.patch

    def _merge_responses_builtin_tools(self, tools: list[dict], plan: BuiltinPlan | None = None) -> list[dict]:
        declarations = plan or BuiltinPlan(self.config.normalized_builtin_tools())
        return declarations.merge(tools, responses=True)

    def _apply_tools_cache_breakpoint(
            self,
            tools: list[dict],
            adapted: list[dict],
    ) -> list[dict]:
        """wire tools 数组末尾注入缓存断点（自限额：消息侧断点未满才补位）。

        仅 Anthropic 线生效。断点预算每请求 4 个（见 llm/prompt_cache）：
        工具链轮次消息侧已满 4 个时跳过——stable 层末断点的前缀本就覆盖
        tools 数组；首轮（无工具链断点）补位后，人设/目录文本变更时
        工具数组前缀仍可命中缓存。断点 marker 复用消息侧已有断点
        （含自适应 TTL 决策），保证同一请求内 tools 与 messages TTL 一致。
        """
        if self.config.api_type != API_TYPE_ANTHROPIC:
            return tools
        from agent.llm.prompt_cache import (
            MAX_BREAKPOINTS,
            apply_tools_breakpoint,
            count_breakpoints,
            first_cache_marker,
            is_tools_breakpoint_enabled,
        )
        if not is_tools_breakpoint_enabled():
            return tools
        if count_breakpoints(adapted) >= MAX_BREAKPOINTS:
            return tools
        result = apply_tools_breakpoint(
            tools, api_type=self.config.api_type, marker=first_cache_marker(adapted),
        )
        return result if result is not None else tools

    # ------------------------------------------------------------------
    # ChatModel 协议：chat
    # ------------------------------------------------------------------

    @property
    def resolved_chat_protocol(self) -> ChatProtocol:
        """解析当前模型实际使用的对话协议。

        base_url 显式携带端点路径时（.../responses、.../chat/completions），
        URL 是端点形态的事实真相，优先于配置推断。
        """
        return self.config.resolved_chat_protocol

    @property
    def active_chat_protocol(self) -> ChatProtocol:
        return ChatProtocol.CHAT_COMPLETIONS if self._responses_native_blocked else self.resolved_chat_protocol

    @property
    def reply_efforts(self) -> EffortChoices:
        return effort_choices(self.config, self.active_chat_protocol)

    def speed_capabilities(self) -> dict[str, Any]:
        """会话用随机标识隔离连接，避免向页面发送凭据指纹。"""
        features = speed_capabilities(self.config)
        result = features.fields(self.config)
        if features.levels:
            result["speed_scope"] = self.speed_scope
        return result

    @property
    def temperature_capability(self) -> TemperatureCapability:
        return temperature_capability(self.config, rejected="temperature" in self._learned_dropped_params)

    def accepts_temperature(self, pref: ReplyPreference) -> bool:
        """会话温度只属于原连接和原模型，端点拒绝后连同旧页面偏好一起失效。"""
        return (pref.temperature is not None and pref.model_id == self.config.name
                and (not pref.temperature_scope or pref.temperature_scope == self.temperature_scope)
                and self.temperature_capability.accepts(pref.temperature))

    def reply_capabilities(self) -> dict[str, Any]:
        """页面和管理工具共用当前连接的实际可选值。"""
        return {"config_revision": self.config_revision, **self.reply_efforts.fields(),
                **self.speed_capabilities(), **self.temperature_capability.fields(),
                "temperature_scope": self.temperature_scope}

    def responses_client(self) -> Any:
        """构建绑定当前配置的 ResponsesClient。"""
        from agent.llm.responses.client import ResponsesClient

        if self.config.api_type in DRIVERS:
            raise ProviderError("账号供应商仅提供应用内对话，不能转发通用 API 请求")
        self._ensure_configured()
        http_client = self._get_http_client()
        request_params = dict(self.config.request_params)
        body = {**self.config.extra_params, **self.config.extra_body}
        if self.temperature_capability.state != "manual":
            request_params.pop("temperature", None)
            body.pop("temperature", None)
        return ResponsesClient(
            model=self.config.litellm_model,
            api_type=self.config.api_type,
            api_base=self._litellm_api_base,
            api_key=self.config.api_key,
            timeout=self.config.timeout,
            request_params=request_params,
            extra_body=body,
            extra_headers=self.config.extra_headers or None,
            http_client=http_client,
            http_handler=self._get_http_handler() if CATALOG[self.config.api_type].responses.client == "handler" else None,
        )

    async def responses_create(self, **kwargs: Any) -> Any:
        """创建 Responses 调用。"""
        client = self.responses_client()
        return await client.create(**kwargs)

    async def responses_stream(self, **kwargs: Any) -> AsyncGenerator[Any, None]:
        """流式 Responses 调用。"""
        client = self.responses_client()
        async with aclosing(client.stream(**kwargs)) as stream:
            async for event in stream:
                yield event

    async def responses_get(self, response_id: str) -> Any:
        client = self.responses_client()
        return await client.get(response_id)

    async def responses_delete(self, response_id: str) -> Dict[str, Any]:
        client = self.responses_client()
        return await client.delete(response_id)

    async def responses_cancel(self, response_id: str) -> Any:
        client = self.responses_client()
        return await client.cancel(response_id)

    async def responses_compact(self, **kwargs: Any) -> Any:
        client = self.responses_client()
        return await client.compact(**kwargs)

    def _build_responses_kwargs(
            self,
            messages: list[dict],
            options: Optional[dict],
            tools: Optional[list[dict]],
            tool_choice: Optional[Any],
            *,
            observer: RequestObservation | None = None,
    ) -> Dict[str, Any]:
        """构建 Responses create/stream 共享的调用参数（含思考等级映射）。"""
        from agent.llm.responses.client import convert_chat_tools, messages_to_responses_input

        adapted = messages_for_replay(self._adapt_messages(messages), self.config, ChatProtocol.RESPONSES)
        instructions, input_payload = messages_to_responses_input(adapted)
        params = dict(options or {})
        effort = self._resolve_effort(params, ChatProtocol.RESPONSES)
        params = self._gen_params(params, effort=effort)
        # 已学习到的端点输出上限：与 chat_completions 路径一致地钳制
        max_output_tokens = params.get("max_tokens")
        if max_output_tokens and self._learned_output_cap:
            max_output_tokens = min(max_output_tokens, self._learned_output_cap)
        if tools:
            plan = self._builtin_plan(ChatProtocol.RESPONSES, tool_choice, observer.builtin if observer else None)
            tools = self._merge_responses_builtin_tools(tools, plan)
        create_kwargs: Dict[str, Any] = {
            "input": input_payload,
            "instructions": instructions,
            "tools": convert_chat_tools(tools),
            # 与 chat_completions 路径一致：端点不接受强制 tool_choice 时降级；
            # chat 格式 {"type":"function","function":{...}} 需转 Responses 的
            # {"type":"function","name":...}
            "tool_choice": _responses_tool_choice(self._resolve_tool_choice(tool_choice)),
            **({"temperature": params["temperature"]} if "temperature" in params else {}),
            "top_p": params.get("top_p"),
            "max_output_tokens": max_output_tokens,
        }
        self._drop_learned_params(create_kwargs)
        if effort:
            create_kwargs["extra"] = {"reasoning": {"effort": to_litellm_effort(effort)}}
        apply_responses_replay(self.config, messages, create_kwargs)
        if cache_key := self._request_cache_key(observer):
            # create() 为显式 kwargs 签名，缓存键经 extra 通道并入 litellm 调用
            create_kwargs["extra"] = {
                **(create_kwargs.get("extra") or {}),
                "prompt_cache_key": cache_key,
            }
        debug(
            f"LLM chat(via responses): {self.config.litellm_model}, msgs={len(adapted)}",
            tag="模型",
        )
        return create_kwargs

    def _should_fallback_from_responses(self, exc: Exception) -> bool:
        """auto 协议下端点未实现 /responses（404）时回退 chat_completions。

        仅 chat_protocol=auto 且走 native 通道时回退：显式 responses 是
        「绝对走官方接口」的声明，404 原样上抛；bridge 通道（anthropic 等）
        的 404 来自 chat_completions 端点本身，回退无意义。
        命中后记客户端级标记，本进程内后续调用直接走 chat_completions。
        """
        if self.config.chat_protocol != ChatProtocol.AUTO.value:
            return False
        if not is_native_responses_provider(self.config.api_type):
            return False
        if classify_llm_error(exc).category is not ErrorCategory.NOT_FOUND:
            return False
        self._responses_native_blocked = True
        log(
            f"模型 [{self.config.name}] 端点未实现 /responses（404），"
            f"本进程内回退 chat_completions（chat_protocol=auto）",
            "WARNING", tag="模型",
        )
        return True

    async def _start_responses_create(self, create_kwargs: Dict[str, Any]) -> Any:
        """发起 Responses create：端点报错自适应学习后重试（与 _start_completion 同纪律）。"""
        while True:
            try:
                return await self.responses_create(**create_kwargs)
            except Exception as exc:
                if self._learn_tool_choice_rejection(exc, create_kwargs):
                    create_kwargs["tool_choice"] = "auto"
                    continue
                if self._learn_output_cap(exc, create_kwargs, "max_output_tokens"):
                    continue
                if self._learn_param_rejection(exc, create_kwargs):
                    continue
                raise

    async def _chat_via_responses(
            self,
            messages: list[dict],
            *,
            options: Optional[dict] = None,
            tools: Optional[list[dict]] = None,
            tool_choice: Optional[Any] = None,
            request_observer: RequestObservation | None = None,
    ) -> ChatResult:
        origin = endpoint_key(self.config, ChatProtocol.RESPONSES)
        create_kwargs = self._build_responses_kwargs(
            messages, options, tools, tool_choice, observer=request_observer,
        )
        if request_observer is not None:
            create_kwargs["request_observer"] = request_observer
        result = await self._start_responses_create(create_kwargs)
        if request_observer and request_observer.builtin:
            request_observer.builtin.observe_output(result.output)
            if request_observer.builtin.observed:
                request_observer.block_replay()
        parsed = result.checked_chat_result()
        parsed.reasoning_origin = origin
        return parsed

    async def _chat_stream_via_responses(
            self,
            messages: list[dict],
            *,
            options: Optional[dict] = None,
            tools: Optional[list[dict]] = None,
            tool_choice: Optional[Any] = None,
            request_observer: RequestObservation | None = None,
    ) -> AsyncGenerator[ChatStreamDelta, None]:
        """Responses 协议的流式聊天：事件流转 ChatStreamDelta。

        文本/思考增量即时下发；工具调用与 usage 随终态事件
        （response.completed）一并输出，与 chat_completions 流式契约一致
        （工具调用仅在完整后下发，避免残缺 JSON arguments）。
        例外是 output_item.done 的完整 function_call item：作为
        early_tool_calls 即时下发，供执行层在流继续生成时提前分发
        （最终批次仍含全量，执行层按 id 对账）。
        """
        from agent.llm.responses.client import _tool_call_from_item, parse_responses_payload
        from agent.llm.responses.stream import ResponseStreamText

        origin = endpoint_key(self.config, ChatProtocol.RESPONSES)
        stream_kwargs = self._build_responses_kwargs(
            messages, options, tools, tool_choice, observer=request_observer,
        )
        if request_observer is not None:
            stream_kwargs["request_observer"] = request_observer
        # 端点报错自适应（tool_choice 降级 / max_output_tokens 钳制 / 参数移除）：
        # 仅在未产出任何增量时允许换参重试，防重复下发
        emitted = False
        while True:
            next_item: int | None = 0
            stream_text = ResponseStreamText(request_observer)
            try:
                async with aclosing(self.responses_stream(**stream_kwargs)) as events:
                    async for event in events:
                        delta = stream_text.delta(event.type, event.data)
                        if delta is not None:
                            emitted = True
                            yield delta
                        elif event.type == "response.output_item.done":
                            # 缺号、乱序或残缺的调用终止提前执行，最后由完整批次对账。
                            if next_item is None or event.data.get("output_index") != next_item:
                                next_item = None
                                continue
                            next_item += 1
                            item = event.data.get("item")
                            if not isinstance(item, dict) or not item.get("type"):
                                next_item = None
                                continue
                            call = _tool_call_from_item(item)
                            if call is not None and (item.get("call_id") or item.get("id")):
                                emitted = True
                                yield ChatStreamDelta(early_tool_calls=[call])
                            elif item["type"] in ("function_call", "custom_tool_call"):
                                next_item = None
                        elif event.type in ("response.completed", "response.incomplete", "response.cancelled"):
                            yield stream_text.finish(event.type, event.data.get("response") or event.data, origin)
                            return
                        elif event.type in ("response.failed", "response.error", "error"):
                            result = parse_responses_payload(event.data.get("response") or event.data)
                            raise RuntimeError(f"Responses 流式调用失败: {result.error or event.data}")
                raise RuntimeError("Responses 流在缺少终态事件时结束")
            except Exception as exc:
                if stream_text.replay_blocked:
                    raise ProviderError("已收到工具活动或拒答，停止重发未完成的请求", category="protocol") from exc
                if emitted:
                    raise
                if self._learn_tool_choice_rejection(exc, stream_kwargs):
                    stream_kwargs["tool_choice"] = "auto"
                    continue
                if self._learn_output_cap(exc, stream_kwargs, "max_output_tokens"):
                    continue
                if self._learn_param_rejection(exc, stream_kwargs):
                    continue
                raise

    @contextmanager
    def _bind_request(
        self, options: dict | None, observer: RequestObservation | None, tools: list[dict] | None, choice: Any,
    ) -> Iterator[tuple[SpeedRun | None, BuiltinRun | None, RequestObservation | None]]:
        speed = SpeedRun.bind(self.config, options)
        managed = bool(self.config.builtin_tools and tools and choice in (None, "auto"))
        if (speed or managed) and observer is None:
            observer = RequestObservation(capture_fields=False)
        builtin = BuiltinRun(self.config_revision, observer.builtin_disabled) if managed and observer else None
        if observer:
            observer.speed = speed
            observer.builtin = builtin
            if observer.route_trace:
                observer.route_trace.speed = speed
        try:
            yield speed, builtin, observer
        finally:
            if observer:
                observer.speed_report = speed.fields() if speed else {}
                observer.speed = None
                if builtin:
                    if observer.route_trace:
                        observer.route_trace.builtin = builtin.diagnostics()
                    observer.intermediate_usage.extend(builtin.consumed)

    def _check_recovery(self, builtin: BuiltinRun | None, speed: SpeedRun | None) -> None:
        if builtin and builtin.local_only:
            if not self.config.active or builtin.revision != self.config_revision:
                raise ProviderError("请求期间连接或模型配置已变更，已停止内置工具降级", code="changed")
            if speed:
                speed.actual = ""
                speed.started = False

    @asynccontextmanager
    async def _chat_slot(self) -> AsyncIterator[None]:
        """排队期间切换模型时，旧工作不得占用旧名额向新端点发送原请求。"""
        revision = self.config_revision
        async with self.requests.for_config(self.config, "chat").slot():
            if revision != self.config_revision:
                raise ProviderError("请求排队期间连接或模型配置已变更", code="changed")
            yield

    async def chat(
            self,
            messages: list[dict],
            *,
            options: Optional[dict] = None,
            tools: Optional[list[dict]] = None,
            tool_choice: Optional[Any] = None,
            request_observer: RequestObservation | None = None,
    ) -> ChatResult:
        """非流式聊天补全（通过 litellm 统一路由）。"""
        if not self.config.active:
            raise ProviderError("模型已停用", code="disabled", fallback=True)
        if self.config.api_type in DRIVERS:
            from agent.llm.stream_aggregate import aggregate_with_idle_timeout

            stream = self.chat_stream(messages, options=options, tools=tools, tool_choice=tool_choice,
                                      request_observer=request_observer)
            return await aggregate_with_idle_timeout(stream, idle_timeout=self.config.timeout, model=self.config.model)
        with self._bind_request(options, request_observer, tools, tool_choice) as (speed, builtin, observer):
            while True:
                self._check_recovery(builtin, speed)
                try:
                    async with self._chat_slot():
                        result = await self._chat_once(messages, options, tools, tool_choice, observer)
                    if builtin:
                        builtin.preserve_receipt(result, messages)
                    retry = builtin.recover(result, messages) if builtin else None
                    if retry is None:
                        return result
                    messages = retry
                except Exception as exc:
                    if builtin and observer and not observer.replay_blocked and builtin.rejected(exc):
                        continue
                    if not speed or not speed.retry(exc, self.config):
                        raise

    async def _chat_once(
        self, messages: list[dict], options: dict | None, tools: list[dict] | None,
        tool_choice: Any, request_observer: RequestObservation | None,
    ) -> ChatResult:
        if self.active_chat_protocol == ChatProtocol.RESPONSES:
            try:
                return await self._chat_via_responses(
                    messages,
                    options=options,
                    tools=tools,
                    tool_choice=tool_choice,
                    request_observer=request_observer,
                )
            except Exception as exc:
                if not self._should_fallback_from_responses(exc):
                    raise
        origin = endpoint_key(self.config, ChatProtocol.CHAT_COMPLETIONS)
        kwargs = self._build_kwargs(messages, options, tools, tool_choice,
                                    observer=request_observer)
        debug(
            f"LLM chat: {self.config.litellm_model}, msgs={len(kwargs['messages'])}",
            tag="模型",
        )
        capture = _rp.ChatUsageCapture()
        if CATALOG[self.config.api_type].chat.client == "sdk":
            kwargs.setdefault("logger_fn", capture.observe)
        resp = await self._start_completion(kwargs, request_observer)
        if request_observer and request_observer.builtin and (choices := getattr(resp, "choices", None)):
            request_observer.observe_chat_message(getattr(choices[0], "message", None))
        parsed = self._parse_response(resp)
        if capture.observed:
            parsed.usage = capture.usage
        parsed.reasoning_origin = origin
        return parsed

    # ------------------------------------------------------------------
    # ChatModel 协议：chat_stream
    # ------------------------------------------------------------------

    async def chat_stream(
            self,
            messages: list[dict],
            *,
            options: Optional[dict] = None,
            tools: Optional[list[dict]] = None,
            tool_choice: Optional[Any] = None,
            request_observer: RequestObservation | None = None,
    ) -> AsyncGenerator[ChatStreamDelta, None]:
        """流式聊天补全（通过 litellm 统一路由）。

        支持流式 tool_calls 累积：各 chunk 的 tool_call 片段会被合并，
        正常终态随最终 delta 输出整批调用。长度截断时丢弃工具缓冲并保留
        截断原因。工具分片缺少终态时让调用方按断流恢复。
        usage 仅在最终 chunk（finish chunk 或无 choices 的 usage-only chunk）输出。
        chat_protocol=responses 时分发到 Responses 流式实现。
        """
        with self._bind_request(options, request_observer, tools, tool_choice) as (speed, builtin, observer):
            while True:
                self._check_recovery(builtin, speed)
                try:
                    async with (
                        self._chat_slot(),
                        aclosing(self._chat_stream_once(messages, options, tools, tool_choice, observer)) as stream,
                    ):
                        async for delta in stream:
                            if builtin:
                                builtin.preserve_receipt(delta, messages)
                                if builtin.defer(delta):
                                    continue
                            if builtin and observer and delta.has_output:
                                observer.block_replay()
                            if speed:
                                speed.started = True
                            yield delta
                    if builtin and (retry := builtin.finish_stream(messages)) is not None:
                        messages = retry
                        yield ChatStreamDelta()
                        continue
                    return
                except Exception as exc:
                    if builtin and observer and not observer.replay_blocked and builtin.rejected(exc):
                        yield ChatStreamDelta()
                        continue
                    if not speed or not speed.retry(exc, self.config):
                        raise

    async def _chat_stream_once(
        self, messages: list[dict], options: dict | None, tools: list[dict] | None,
        tool_choice: Any, request_observer: RequestObservation | None,
    ) -> AsyncGenerator[ChatStreamDelta, None]:
        if not self.config.active:
            raise ProviderError("模型已停用", code="disabled", fallback=True)
        if self.config.api_type in DRIVERS:
            driver = get_driver(self.config)
            async with aclosing(driver.stream(self, messages, options=options, tools=tools,
                                              tool_choice=tool_choice, request_observer=request_observer)) as account_stream:
                async for delta in account_stream:
                    yield delta
            return
        if self.active_chat_protocol == ChatProtocol.RESPONSES:
            yielded_any = False
            try:
                async with aclosing(self._chat_stream_via_responses(
                    messages,
                    options=options,
                    tools=tools,
                    tool_choice=tool_choice,
                    request_observer=request_observer,
                )) as responses:
                    async for delta in responses:
                        yielded_any = True
                        yield delta
                return
            except Exception as exc:
                # 已产出增量则禁止回退（重来会重复下发内容）
                if yielded_any or not self._should_fallback_from_responses(exc):
                    raise
        origin = endpoint_key(self.config, ChatProtocol.CHAT_COMPLETIONS)
        kwargs = self._build_kwargs(messages, options, tools, tool_choice, stream=True,
                                    observer=request_observer)
        kwargs["stream_options"] = {"include_usage": True}
        stream: Any = None
        tc_bufs: _tc.ToolBuffers = {}
        try:
            stream = await self._start_completion(kwargs, request_observer)
            sink = _rp.install_usage_tap(stream)
            parsed = self._iter_stream(stream, tc_bufs, sink, request_observer)
            async for delta in network_stream(self._get_http_client(), parsed):
                if delta.finish_reason or delta.reasoning_content or delta.encrypted_content:
                    delta.reasoning_origin = origin
                yield delta
        finally:
            if stream is not None:
                close_fn = getattr(stream, "aclose", None)
                if close_fn:
                    await close_fn()

    # ------------------------------------------------------------------
    # 流式/响应解析（实现位于 agent.llm.response_parsing，此处做访问绑定）
    # ------------------------------------------------------------------

    _iter_stream = staticmethod(_rp._iter_stream)
    _normalize_tc_index = staticmethod(_tc.normalize_tc_index)
    _complete_tool_buffers = staticmethod(_tc.complete_tool_buffers)
    _parse_response = staticmethod(_rp._parse_response)
    _extract_usage = staticmethod(_rp._extract_usage)
    _usage_from_object = staticmethod(_rp._usage_from_object)
    _extract_reasoning = staticmethod(_rp._extract_reasoning)
    _parse_tool_calls = staticmethod(_tc.parse_tool_calls)

    # ------------------------------------------------------------------
    # 多模态消息处理
    # ------------------------------------------------------------------

    async def describe_images(
            self,
            images: list[ImageContent],
            prompt: str = "请简要描述这些图片的内容。",
            *,
            options: Optional[dict] = None,
    ) -> str:
        """识别 SDK 已准备的图片；首响应与流式空闲分别限时，只接受完整描述。"""
        import time

        from agent.llm.image_utils import build_multimodal_content
        from core.config import get_config, get_config_float

        content = build_multimodal_content(
            prompt, images, flat_url=self.config.use_flat_image_url,
        )
        messages: list[dict] = [{"role": "user", "content": content}]
        describe_options: dict[str, Any] = {"max_tokens": self._describe_output_budget()}
        effort = normalize_effort(get_config("describe_image_reasoning_effort", "off"))
        if effort:
            describe_options["reasoning_effort"] = effort
        describe_options.update(options or {})
        first_timeout = get_config_float("describe_image_first_response_timeout", 30.0)
        from agent.llm.stream_aggregate import aggregate_with_idle_timeout
        started = time.monotonic()
        stream_gen = self.chat_stream(messages, options=describe_options)
        result = await aggregate_with_idle_timeout(
            stream_gen, idle_timeout=self.config.timeout or 120.0,
            model=self.config.model, label=self.config.name,
            first_response_timeout=first_timeout if first_timeout > 0 else None,
        )
        if result.finish_reason not in ("stop", "end_turn"):
            raise RuntimeError(
                f"视觉模型描述未完整结束（finish_reason={result.finish_reason or '缺失'}），"
                "不采用部分结果；请检查输出预算或模型端点"
            )
        text = (result.content or "").strip()
        if not text:
            # 空结果视为调用失败，让上层回退到下一个视觉模型
            raise RuntimeError("视觉模型返回空结果")
        log(f"图片识别完成 [{self.config.name}]: 首响应 {result.ttft_ms or 0:.0f}ms, "
            f"总耗时 {(time.monotonic() - started) * 1000:.0f}ms", "DEBUG", tag="视觉")
        return text

    async def describe_video(
            self,
            video: VideoContent,
            prompt: str = "请简要描述这个视频的内容。",
    ) -> str:
        """视频理解：描述视频内容。

        直发 HTTP，不经过对话协议层与 litellm——两侧转换层都不认识 video block：
        litellm 的 Anthropic 转换层在校验阶段拒绝；Responses 转换层无 video 映射，
        不识别部件透传后被端点静默忽略（表现为模型声称"没收到视频"）。直发保证
        载荷逐字节到达端点，端点不支持即以 HTTP 错误显式暴露（供候选链回退）。
        anthropic 端点用原生 video block（/v1/messages）；其余端点用 OpenAI
        兼容 video_url block（/chat/completions）。
        """
        self._ensure_configured()
        if self.config.api_type == API_TYPE_ANTHROPIC:
            url = join_endpoint(self.config.base_url, "/v1/messages")
            headers = {"anthropic-version": "2023-06-01"}
            if self.config.api_key:
                headers["x-api-key"] = self.config.api_key
            payload: Dict[str, Any] = {
                "model": self.config.model,
                "max_tokens": self._describe_output_budget(),
                "messages": [{"role": "user", "content": [
                    video.to_anthropic_block(),
                    {"type": "text", "text": prompt},
                ]}],
            }
        else:
            url = join_endpoint(self.config.base_url, "/chat/completions")
            headers = {}
            if self.config.api_key:
                headers["Authorization"] = f"Bearer {self.config.api_key}"
            payload = {
                "model": self.config.model,
                "max_tokens": self._describe_output_budget(),
                "messages": [{"role": "user", "content": [
                    {"type": "text", "text": prompt},
                    video.to_openai_block(),
                ]}],
            }
        headers["Content-Type"] = "application/json"
        headers.update(self.config.extra_headers)
        resp = await self._direct_http().post(url, json=payload, headers=headers)
        if resp.status_code != 200:
            raise RuntimeError(f"视频识别请求失败 (HTTP {resp.status_code}): {resp.text[:200]}")
        text = self._parse_video_describe_text(resp.json())
        if not text:
            # 空结果视为调用失败，让上层回退到下一个视觉模型
            raise RuntimeError("视觉模型返回空结果")
        return text

    def _parse_video_describe_text(self, data: Dict[str, Any]) -> str:
        """按协议形态从视频识别响应中提取文本。"""
        if self.config.api_type == API_TYPE_ANTHROPIC:
            if data.get("stop_reason") in ("max_tokens", "refusal"):
                raise RuntimeError(f"视频识别未完整结束（stop_reason={data['stop_reason']}）")
            return "".join(
                block.get("text", "")
                for block in data.get("content", [])
                if isinstance(block, dict) and block.get("type") == "text"
            ).strip()
        choices = data.get("choices") or []
        if not choices:
            return ""
        if choices[0].get("finish_reason") in ("length", "content_filter"):
            raise RuntimeError(f"视频识别未完整结束（finish_reason={choices[0]['finish_reason']}）")
        content = (choices[0].get("message") or {}).get("content")
        if isinstance(content, str):
            return content.strip()
        if isinstance(content, list):
            return "".join(
                part.get("text", "")
                for part in content
                if isinstance(part, dict) and part.get("type") == "text"
            ).strip()
        return ""

    def _direct_http(self) -> httpx.AsyncClient:
        """绕过 litellm 的直连请求共享连接池（原生向量 / 视频识别复用）。"""
        return self._get_http_client()

    # ------------------------------------------------------------------
    # Embedding
    # ------------------------------------------------------------------

    @property
    def supports_multimodal_embedding(self) -> bool:
        """当前模型和端点是否同时支持图文嵌入。"""
        return self.config.supports_vision and embedding_route(self.config).native is not None

    @property
    def embedding_cooldown(self) -> float:
        return self.requests.for_config(self.config, "embedding").remaining

    async def embed(self, texts: list[str]) -> list[list[float]]:
        """按模型协议嵌入文本，按原输入顺序返回。"""
        native = embedding_route(self.config).native
        if not native:
            return await self._embed_batches(texts, self._embed_sdk)
        if self.config.supports_vision:
            return await self.embed_multimodal([{"text": text} for text in texts])
        return await self._embed_batches(texts, partial(native, self._direct_http(), self.config, False))

    async def embed_multimodal(self, contents: list[dict[str, str]]) -> list[list[float]]:
        """每个 text/image 输入项返回一个向量，融合方式由调用方决定。"""
        native = embedding_route(self.config).native
        if not native:
            raise RuntimeError("当前端点不支持多模态向量")
        return await self._embed_batches(contents, partial(native, self._direct_http(), self.config, True))

    async def _embed_batches(
        self,
        inputs: list[_EmbeddingInput],
        request: Callable[[list[_EmbeddingInput]], Awaitable[object]],
    ) -> list[list[float]]:
        """同一调用的所有分批必须来自同一模型配置、同一维度。"""
        self._ensure_configured()
        if not inputs:
            return []
        revision = self.config_revision
        size = self.config.embedding_max_batch or len(inputs)
        dimensions = self.config.embedding_dims
        results: list[list[float]] = []
        for offset in range(0, len(inputs), size):
            batch = inputs[offset:offset + size]
            async with self.requests.for_config(self.config, "embedding").slot():
                if revision != self.config_revision:
                    raise InvalidEmbedding("向量请求排队期间模型配置已变更")
                rows = await request(batch)
            if revision != self.config_revision:
                raise InvalidEmbedding("向量请求期间模型配置已变更")
            results.extend(ordered_embeddings(rows, len(batch), dimensions))
            dimensions = len(results[0])
        return results

    async def _embed_sdk(self, texts: list[str]) -> object:
        kwargs: Dict[str, Any] = {
            "model": self.config.litellm_embed_model,
            "input": texts,
            "timeout": self.config.timeout,
            "encoding_format": "float",
        }
        if self.config.embedding_dims > 0:
            kwargs["dimensions"] = self.config.embedding_dims
        endpoint = CATALOG[self.config.api_type].embedding
        if api_base := endpoint.api_base(self.config.base_url):
            kwargs["api_base"] = api_base
        if self.config.api_key:
            kwargs["api_key"] = self.config.api_key
        self._merge_request_params(
            kwargs,
            {"model", "input", "api_key", "api_base", "http_client", "extra_body"},
        )
        body = dict(self.config.extra_params)
        body.update(self.config.extra_body)
        if body:
            kwargs["extra_body"] = body
        self._apply_extra_headers(kwargs)
        if endpoint.client == "handler":
            kwargs["client"] = self._get_http_handler()
        kwargs["max_retries"] = 0
        async with model_request(self._get_http_client(), endpoint, kwargs):
            resp = await litellm.aembedding(**kwargs)
        return resp.data

    # ------------------------------------------------------------------
    # Text Completion（/completions 端点）
    # ------------------------------------------------------------------

    async def text_completion(
            self,
            prompt: str,
            *,
            options: Optional[dict] = None,
    ) -> TextCompletionResult:
        """文本补全（通过 litellm.atext_completion）。"""
        self._ensure_configured()
        params = self._gen_params(options)
        kwargs: Dict[str, Any] = {
            "model": self.config.litellm_model,
            "prompt": prompt,
            "timeout": self.config.timeout,
            **params,
        }
        if self._litellm_api_base:
            kwargs["api_base"] = self._litellm_api_base
        if self.config.api_key:
            kwargs["api_key"] = self.config.api_key

        self._merge_request_params(
            kwargs,
            {"model", "prompt", "api_key", "api_base", "http_client", "extra_body"}, sampling=True,
        )
        body = dict(self.config.extra_params)
        body.update(self.config.extra_body)
        body.pop("temperature", None)
        if body:
            kwargs["extra_body"] = body
        self._apply_extra_headers(kwargs)
        with model_network(self._get_http_client()):
            resp = await litellm.atext_completion(**kwargs)
        choices = getattr(resp, "choices", None) or []
        choice = choices[0] if choices else None
        usage = self._extract_usage(resp)
        raw_dict: Optional[dict] = resp.model_dump() if hasattr(resp, "model_dump") else None

        return TextCompletionResult(
            text=getattr(choice, "text", None) or "",
            finish_reason=getattr(choice, "finish_reason", None) or ("error" if choice is None else ""),
            usage=usage,
            raw=raw_dict,
        )

    # ------------------------------------------------------------------
    # Token 计数与模型信息（实现位于 agent.llm.model_info，此处做访问绑定）
    # ------------------------------------------------------------------

    count_tokens = staticmethod(_mi.count_tokens)
    count_text_tokens = staticmethod(_mi.count_text_tokens)
    get_max_tokens = staticmethod(_mi.get_max_tokens)
    get_model_info = staticmethod(_mi.get_model_info)
    get_model_cost = staticmethod(_mi.get_model_cost)

    # ------------------------------------------------------------------
    # 能力探测（实现位于 agent.llm.probe，此处做访问绑定）
    # ------------------------------------------------------------------

    _BASE64_ONLY_TYPES = _probe._BASE64_ONLY_TYPES
    _URL_VISION_KNOWN_TYPES = _probe._URL_VISION_KNOWN_TYPES
    _make_test_png = staticmethod(_probe._make_test_png)
    probe_capabilities = staticmethod(_probe.probe_capabilities)
    _probe_tools = staticmethod(_probe._probe_tools)
    _probe_vision = staticmethod(_probe._probe_vision)

    # ------------------------------------------------------------------
    # 客户端生命周期
    # ------------------------------------------------------------------

    async def close(self) -> None:
        """关闭按客户端持有的代理连接池与多模态向量客户端。"""
        client = self._http_client
        self._http_client = None
        if client is not None and not client.is_closed:
            await client.aclose()
        affinity_handler = self._http_handler
        self._http_handler = None
        if affinity_handler is not None:
            # litellm>=1.96 的 client 属性在已关闭时会惰性重建，单次取用后关闭
            pool = affinity_handler.client
            if not pool.is_closed:
                await pool.aclose()

    def update_config(self, **kwargs: Any) -> None:
        original = {
            k: getattr(self.config, k)
            for k in kwargs
            if hasattr(self.config, k)
        }
        try:
            for k, v in kwargs.items():
                if hasattr(self.config, k):
                    setattr(self.config, k, v)
            self.config.__post_init__()
        except Exception:
            for k, v in original.items():
                setattr(self.config, k, v)
            raise
        changed = {k for k, v in original.items() if getattr(self.config, k) != v}
        if changed:
            self.config_revision = uuid4().hex
        target_changed = changed & {
            "api_type", "api_key", "base_url", "connection_id", "provider_id", "chat_protocol",
            "model", "model_types", "enabled", "provider_enabled", "account_enabled",
            "extra_headers", "request_params", "extra_params", "extra_body",
        }
        if target_changed or "speed_modes" in changed:
            self.speed_scope = uuid4().hex
        if target_changed or "temperature_mode" in changed:
            self.temperature_scope = uuid4().hex
        if original.keys() <= REASONING_FIELDS | SPEED_FIELDS | TEMPERATURE_FIELDS:
            return
        # 端点学习状态随配置重置：换模型/换端点后旧限制（max_tokens 上限、
        # 强制 tool_choice 不支持、参数拒收、Responses 回退）不应继续钳制新配置
        self._learned_output_cap = None
        self._learned_no_forced_tool_choice = False
        self._learned_no_system_cache = False
        self._learned_dropped_params.clear()
        self._responses_native_blocked = False
        info(f"LLMClient [{self.config.name}] 配置已更新", tag="模型")

    def __repr__(self) -> str:
        return (
            f"LLMClient(name={self.config.name!r}, "
            f"model={self.config.litellm_model!r}, "
            f"base_url={self.config.base_url!r})"
        )


# ------------------------------------------------------------------
# 配置注册
# ------------------------------------------------------------------

from core.config import ConfigValueType, register_configs_safe  # noqa: E402

register_configs_safe({
    "model/describe": {
        "describe_image_reasoning_effort": {
            "description": "辅助图片识别的思考等级：默认关闭额外推理以减少等待；复杂分析可提高，空值跟随模型配置。不影响主对话原生识图，模型不支持的档位按其思考契约处理",
            "default": "off",
            **effort_field(model_type="vision"),
        },
        "describe_image_first_response_timeout": {
            "description": "辅助图片识别等待首个思考或正文增量的上限，超时尝试下一视觉候选；开始输出后沿用模型空闲超时。0 表示只使用模型超时",
            "default": 30.0,
            "value_type": ConfigValueType.FLOAT,
            "min": 0,
            "max": 300,
            "unit": "秒",
        },
        "describe_output_budget": {
            "description": (
                "图片/视频描述的输出预算上限。思考 token 计入该预算"
                "（Responses/Anthropic 协议），过小会被推理独占烧光导致描述为空；"
                "模型级显式 max_tokens 配置优先于此值"
            ),
            "default": 16384,
            "value_type": ConfigValueType.INTEGER,
            "min": 1024,
            "max": 131072,
            "unit": "tokens",
        },
    },
})
