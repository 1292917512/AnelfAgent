"""LLM 客户端配置：LLMClientConfig、API 类型常量与 litellm 前缀映射。"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional
from uuid import uuid4

from agent.llm.protocol import CHAT_PROTOCOLS, ChatProtocol, resolve_chat_protocol
from agent.llm.providers import DRIVERS
from agent.llm.providers.catalog import CATALOG
from agent.llm.providers.speed import BOOSTS, Speed
from agent.llm.reasoning import endpoint_key, normalize_effort, parse_thinking_spec, standard_thinking
from agent.llm.url_utils import infer_chat_protocol
from core.log import log
from core.network import ProxyMode

_DEFAULT_BASE_URL = "http://127.0.0.1:11434/v1"
_DEFAULT_API_KEY = ""
# 全局默认请求超时（秒）；模型配置仅在需要非默认值时才显式指定。
# 这是单次尝试的挂起护栏：chat_with_fallback 的候选预算按
# 客户端超时 × (重试次数+1) 派生，慢调用不再挤占重试与回退空间
DEFAULT_TIMEOUT = 60.0

API_TYPE_OPENAI = "openai"
API_TYPE_ANTHROPIC = "anthropic"
API_TYPE_OLLAMA = "ollama"
API_TYPE_GEMINI = "gemini"
API_TYPE_AZURE = "azure"
API_TYPE_DEEPSEEK = "deepseek"
API_TYPE_GROQ = "groq"
API_TYPE_BEDROCK = "bedrock"
API_TYPE_VERTEX_AI = "vertex_ai"
API_TYPE_MISTRAL = "mistral"
API_TYPE_COHERE = "cohere"
API_TYPE_HUGGINGFACE = "huggingface"
API_TYPE_CLOUDFLARE = "cloudflare"
API_TYPE_OPENROUTER = "openrouter"
API_TYPE_TOGETHER_AI = "together_ai"
API_TYPE_FIREWORKS_AI = "fireworks_ai"
API_TYPE_PERPLEXITY = "perplexity"
API_TYPE_CEREBRAS = "cerebras"
API_TYPE_XAI = "xai"
API_TYPE_SAMBANOVA = "sambanova"
API_TYPE_VOLCENGINE = "volcengine"
API_TYPE_DASHSCOPE = "dashscope"

API_TYPES = tuple(CATALOG)
_LITELLM_PREFIX_MAP = {key: entry.prefix or key for key, entry in CATALOG.items() if entry.exportable}

_RESERVED_REQUEST_PARAMS = frozenset({
    "model", "messages", "prompt", "input", "tools", "tool_choice",
    "stream", "api_key", "api_base", "http_client", "client", "extra_body",
    "extra_headers",
})

# 各 api_type 的默认接口地址（留空 base_url 时的兜底，供 UI 与远程拉取共用）
DEFAULT_BASE_URLS = {key: entry.endpoint for key, entry in CATALOG.items() if entry.endpoint and entry.exportable}


def litellm_provider(api_type: str) -> str:
    """模型标识和 Responses 桥接必须使用同一个适配器名称。"""
    return _LITELLM_PREFIX_MAP.get(api_type, API_TYPE_OPENAI)


def litellm_model_name(api_type: str, model: str, *, embedding: bool = False) -> str:
    """保持已有的协议前缀，探测和实际调用使用同一模型标识。"""
    prefix = litellm_provider(api_type)
    if prefix == "ollama_chat":
        prefix = "ollama" if embedding else "ollama_chat"
        if model.startswith(("ollama/", "ollama_chat/")):
            model = model.partition("/")[2]
    return model if model.startswith(f"{prefix}/") else f"{prefix}/{model}"


class ModelRevisionConflict(ValueError):
    """配置已被另一个编辑者修改，调用方必须核对当前版本。"""


class ModelType(str, Enum):
    """模型能力类型。一个客户端可拥有多个类型。"""

    CHAT = "chat"
    VISION = "vision"
    IMAGE_GEN = "image_gen"
    IMAGE_EDIT = "image_edit"
    VIDEO = "video"
    ASR = "asr"
    TTS = "tts"
    REALTIME = "realtime"
    MUSIC = "music"
    EMBEDDING = "embedding"
    RERANK = "rerank"

    @classmethod
    def selectable(cls) -> list[str]:
        """表单可指派的模型能力；对话的视觉路由由视觉开关控制。"""
        return [kind.value for kind in cls if kind != cls.VISION]


@dataclass
class ProviderConfig:
    """供应商级别配置。"""

    id: str
    name: str = ""
    base_url: str = ""
    api_key: str = ""
    api_type: str = "openai"
    proxy_mode: ProxyMode = "system"
    # 媒体协议适配器名（image/speech/video/music 共用注册表），空表示按 host 自动匹配。
    media_protocol: str = ""
    # 供应商详情中的展示顺序，缺省时沿用模型注册顺序。
    model_order: list[str] = field(default_factory=list)
    connection_id: str = ""
    account_enabled: bool = False
    provider_enabled: bool = True

    def __post_init__(self) -> None:
        if self.proxy_mode not in {"system", "direct", "proxy"}:
            raise ValueError("proxy_mode 须为 system、direct 或 proxy")
        if not self.id.strip():
            raise ValueError("供应商 id 不能为空")
        if spec := DRIVERS.get(self.api_type):
            if self.api_key or self.base_url not in ("", spec.endpoint):
                raise ValueError("账号供应商只允许使用官方端点与登录授权")
            self.base_url = spec.endpoint
            self.connection_id = self.connection_id or uuid4().hex
        if self.api_type not in API_TYPES:
            raise ValueError(f"不支持的 api_type: {self.api_type}")

    @property
    def active(self) -> bool:
        return self.account_enabled if self.api_type in DRIVERS else self.provider_enabled

    def to_dict(self, *, include_model_order: bool = False) -> Dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name or self.id,
            "base_url": self.base_url,
            "api_key": self.api_key,
            "api_type": self.api_type,
            "proxy_mode": self.proxy_mode,
            "media_protocol": self.media_protocol,
            **({"model_order": self.model_order.copy()} if include_model_order and self.model_order else {}),
            **({"account_enabled": self.account_enabled} if self.api_type in DRIVERS else {}),
            **({"provider_enabled": False} if self.api_type not in DRIVERS and not self.provider_enabled else {}),
        }

    def storage_fields(self) -> Dict[str, Any]:
        """连接标识只写入本地配置，工具和 WebUI 的摘要不需要它。"""
        fields = self.to_dict(include_model_order=True)
        if self.api_type in DRIVERS:
            fields["connection_id"] = self.connection_id
        return fields

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ProviderConfig":
        return cls(
            id=data["id"],
            name=data.get("name", data["id"]),
            base_url=data.get("base_url", ""),
            api_key=data.get("api_key", ""),
            api_type=data.get("api_type", "openai"),
            proxy_mode=data.get("proxy_mode", "system"),
            media_protocol=data.get("media_protocol", ""),
            connection_id=data.get("connection_id", ""),
            account_enabled=data.get("account_enabled") is True,
            provider_enabled=data.get("provider_enabled", True) is True,
            model_order=[mid for mid in data["model_order"] if isinstance(mid, str)]
            if isinstance(data.get("model_order"), list) else [],
        )


@dataclass
class LLMClientConfig:
    """LLM 客户端连接与生成参数。"""

    name: str = "default"
    base_url: str = _DEFAULT_BASE_URL
    api_key: str = _DEFAULT_API_KEY
    model: str = ""
    api_type: str = API_TYPE_OPENAI
    # None 表示不下发，由 provider/SDK 按模型默认决定
    temperature: Optional[float] = None
    top_p: Optional[float] = None
    # 输出预算上限；None 表示不主动限制，由 provider/SDK 按模型默认决定
    # （Anthropic 协议强制要求该参数，未配置时按模型能力自动推断）。
    max_tokens: Optional[int] = None
    frequency_penalty: float = 0.0
    presence_penalty: float = 0.0
    timeout: float = DEFAULT_TIMEOUT
    proxy_mode: ProxyMode = "system"
    supports_vision: bool = False
    # 视频理解能力（端点接受 video content block）；需在 supports_vision 之上单独声明，
    # 视频识别链按此过滤候选，避免把整段视频 base64 发给不吃视频的模型空烧
    supports_video: bool = False
    supports_tools: bool = True
    # 端点是否接受强制工具选择（tool_choice=required/any）；
    # thinking 服务端常开的端点（如 Kimi）应置 False，强制值将降级为 auto
    supports_forced_tool_choice: bool = True
    vision_format: str = "base64"
    model_types: List[str] = field(default_factory=lambda: ["chat"])
    provider_id: str = ""
    connection_id: str = ""
    account_enabled: bool = False
    provider_enabled: bool = True
    supports_reasoning: bool = False
    # 每模型专属思考等级（off/minimal/low/medium/high/xhigh/max）；
    # 空=不主动下发，由调用方（任务/心跳/会话参数）按次注入。非法值在 __post_init__ 归一为 ""
    reasoning_effort: str = ""
    reply_reasoning_auto: bool = False
    reply_reasoning_auto_rounds: int = 5
    reply_speed: Speed = "standard"
    speed_fallback: bool = False
    speed_modes: list[str] = field(default_factory=list)
    # 仅自动生成的协约绑定端点，手动声明的协约不依赖检测记录。
    thinking_endpoint: str = ""
    # 思考下发契约（供应商无关声明）：本模型如何把思考档位填进请求体。
    # {"param": "reasoning_effort"|"thinking.type", "map": {...档位映射},
    #  "on": "...开关型开启值", "off": "...关闭值"}；空 dict = 不覆盖模型的思考行为。
    # 语义见 agent.llm.reasoning.parse_thinking_spec
    thinking: Dict[str, Any] = field(default_factory=dict)
    context_window: int = 0
    # embedding 请求的目标维度（Matryoshka 可变维度模型生效）；0 = 模型默认维度
    embedding_dims: int = 0
    # embedding 单批文本数上限（供应商限制，如 text-embedding-v4 限 10）；0 = 不限制
    embedding_max_batch: int = 0
    # embedding 协议：空 = 按 base_url 自动推断（host 含 dashscope 原生域名的走原生
    # 多模态协议，其余走 OpenAI 兼容）；显式 "dashscope_native" / "openai" 强制指定
    embedding_protocol: str = ""
    # 节点本地缓存的连接池亲和：None = 按 api_type 默认（anthropic 开），
    # True/False 显式开/关（节点本地 prompt 缓存的网关需要小连接池维持 TCP 亲和）
    cache_affinity: Optional[bool] = None
    # OpenAI 兼容 Chat Completions 的可选 content 块扩展，仅对明确支持的模型启用。
    cache_system_prompt: bool = False
    # 图片 URL 格式："" = 按 api_type 默认（ollama 扁平）；"flat" / "nested" 显式指定
    # （扁平 = image_url 直接放字符串，嵌套 = {"url": ...} 对象，部分端点只认一种）
    image_url_format: str = ""
    request_params: Dict[str, Any] = field(default_factory=dict)
    extra_body: Dict[str, Any] = field(default_factory=dict)
    extra_params: Dict[str, Any] = field(default_factory=dict)
    # 自定义请求头（最后应用到 HTTP 请求，可覆盖鉴权头等任意头；
    # 对接需要特殊 header 的网关/中转站时使用）
    extra_headers: Dict[str, str] = field(default_factory=dict)
    chat_protocol: str = ChatProtocol.CHAT_COMPLETIONS.value
    # 供应商内置工具声明（如百炼 web_search/code_interpreter）：服务端执行、
    # 客户端不收到 tool_call；与本地同名 function 工具冲突时内置优先。
    # 每项为工具名字符串或 {"type": ..., ...} dict（web_search 可带 search_options）。
    # Chat Completions 使用连接目录声明的参数，原生 Responses 使用 tools 中的类型声明。
    builtin_tools: List[Any] = field(default_factory=list)
    # 连接的媒体协议默认值；模型可显式覆盖，空字符串指由该能力的适配器按端点匹配。
    media_protocol: str = ""
    # 启用开关：禁用后模型配置保留但不参与任何自动选择/回退/默认（模型激活）
    enabled: bool = True
    media_protocol_override: Optional[str] = None

    @property
    def effective_media_protocol(self) -> str:
        """用于媒体调用的协议。None 继承连接，显式空串选择自动识别。"""
        return self.media_protocol if self.media_protocol_override is None else self.media_protocol_override

    def __post_init__(self) -> None:
        if self.proxy_mode not in {"system", "direct", "proxy"}:
            raise ValueError("proxy_mode 须为 system、direct 或 proxy")
        if self.api_type not in API_TYPES:
            raise ValueError(f"不支持的 api_type: {self.api_type}")
        if self.media_protocol_override is not None and not isinstance(self.media_protocol_override, str):
            raise ValueError("media_protocol_override 须为协议名、空串或 null")
        if spec := DRIVERS.get(self.api_type):
            if self.api_key or self.extra_headers or self.model_types != ["chat"] or self.supports_video:
                raise ValueError("账号供应商仅支持授权对话模型，不能覆盖请求头或凭据")
            self.base_url, self.chat_protocol = spec.endpoint, spec.protocol
        if not isinstance(self.model_types, list) or not all(
            isinstance(item, str) and item in {mt.value for mt in ModelType}
            for item in self.model_types
        ):
            raise ValueError(f"无效的 model_types: {self.model_types!r}")
        if self.temperature is not None and not 0 <= self.temperature <= 2:
            raise ValueError("temperature 必须在 0~2 之间")
        if self.top_p is not None and not 0 <= self.top_p <= 1:
            raise ValueError("top_p 必须在 0~1 之间")
        if self.max_tokens is not None and self.max_tokens < 0:
            raise ValueError("max_tokens 不能小于 0")
        if type(self.reply_reasoning_auto_rounds) is not int or self.reply_reasoning_auto_rounds < 1:
            raise ValueError("自动思考轮数必须是正整数")
        if self.reply_speed not in ("standard", *BOOSTS) or type(self.speed_fallback) is not bool:
            raise ValueError("无效的回复速度设置")
        if (not isinstance(self.speed_modes, list) or any(mode not in BOOSTS for mode in self.speed_modes)
                or len(self.speed_modes) != len(set(self.speed_modes))):
            raise ValueError("速度档位必须是已知且不重复的列表")
        if self.context_window < 0:
            raise ValueError("context_window 不能小于 0")
        if self.embedding_dims < 0:
            raise ValueError("embedding_dims 不能小于 0")
        if self.embedding_max_batch < 0:
            raise ValueError("embedding_max_batch 不能小于 0")
        if self.timeout <= 0:
            raise ValueError("timeout 必须大于 0")
        if type(self.cache_system_prompt) is not bool:
            raise ValueError("cache_system_prompt 必须是布尔值")
        if self.vision_format not in {"base64", "url", "both"}:
            raise ValueError(f"无效的 vision_format: {self.vision_format}")
        protocol = (self.chat_protocol or ChatProtocol.CHAT_COMPLETIONS.value).strip().lower()
        if protocol not in CHAT_PROTOCOLS:
            raise ValueError(f"无效的 chat_protocol: {self.chat_protocol}")
        self.chat_protocol = protocol
        for name, value in (
            ("request_params", self.request_params),
            ("extra_body", self.extra_body),
            ("extra_params", self.extra_params),
        ):
            if not isinstance(value, dict):
                raise ValueError(f"{name} 必须是对象")
        if not isinstance(self.extra_headers, dict) or not all(
            isinstance(k, str) and isinstance(v, str)
            for k, v in self.extra_headers.items()
        ):
            raise ValueError("extra_headers 必须是字符串键值对对象")
        if not isinstance(self.builtin_tools, list) or not all(
            (isinstance(item, str) and item.strip())
            or (isinstance(item, dict) and isinstance(item.get("type"), str) and item["type"].strip())
            for item in self.builtin_tools
        ):
            raise ValueError("builtin_tools 每项必须是工具名字符串或含 type 的对象")
        normalized_effort = normalize_effort(self.reasoning_effort)
        if self.reasoning_effort and not normalized_effort:
            log(
                f"模型 [{self.name}] 配置了无效的 reasoning_effort="
                f"{self.reasoning_effort!r}，已重置为不下发",
                "WARNING", tag="模型",
            )
        self.reasoning_effort = normalized_effort
        if not isinstance(self.thinking, dict):
            raise ValueError("thinking 必须是对象")
        if self.thinking and parse_thinking_spec(self.thinking) is None:
            log(
                f"模型 [{self.name}] 的 thinking 契约无效（param 需为 "
                f"reasoning_effort / thinking.type / enable_thinking），已忽略并沿用模型默认行为",
                "WARNING", tag="模型",
            )
            self.thinking = {}
        if self.thinking_endpoint and not any(self.thinking_for(p) for p in self._thinking_protocols()):
            self.thinking = {}
            self.thinking_endpoint = ""
            self.reply_reasoning_auto = False
        # 契约声明了 adaptive 原生值时，向 litellm 声明该端点支持 adaptive——
        # 否则 litellm 会把 adaptive 翻译成 Anthropic legacy 的 budget_tokens
        # （配置驱动：读契约值触发，不看模型名）
        if self.thinking and self._thinking_uses_adaptive():
            self._declare_adaptive_thinking()
        collisions = _RESERVED_REQUEST_PARAMS.intersection(self.request_params)
        if collisions:
            raise ValueError(f"request_params 不允许覆盖保留参数: {sorted(collisions)}")

    @property
    def resolved_chat_protocol(self) -> ChatProtocol:
        """显式端点路径优先于配置推断。"""
        inferred = infer_chat_protocol(self.base_url)
        return ChatProtocol(inferred) if inferred else resolve_chat_protocol(self.chat_protocol, api_type=self.api_type)

    def _thinking_protocols(self) -> tuple[ChatProtocol, ...]:
        primary = self.resolved_chat_protocol
        if self.chat_protocol == ChatProtocol.AUTO and primary == ChatProtocol.RESPONSES:
            return primary, ChatProtocol.CHAT_COMPLETIONS
        return (primary,)

    def thinking_for(self, protocol: ChatProtocol) -> dict[str, Any]:
        """自动协约只适用于验证时的连接和实际出站协议。"""
        if self.thinking_endpoint and self.thinking_endpoint != endpoint_key(self, protocol):
            return {}
        return self.thinking

    def _thinking_uses_adaptive(self) -> bool:
        """思考契约的任一原生值是否声明了 adaptive。"""
        values = [self.thinking.get("on"), self.thinking.get("off")]
        mapping = self.thinking.get("map")
        if isinstance(mapping, dict):
            values.extend(mapping.values())
        return any(v == "adaptive" for v in values)

    def _declare_adaptive_thinking(self) -> None:
        """向 litellm 声明本模型端点支持 adaptive thinking（防其翻译为 budget_tokens）。"""
        try:
            import litellm

            litellm.register_model({self.model: {"supports_adaptive_thinking": True}})
        except Exception as exc:
            log(f"声明 adaptive thinking 失败（不影响主流程）: {exc}", "DEBUG", tag="模型")

    @property
    def litellm_model(self) -> str:
        """计算 litellm 聊天模型标识符（provider_prefix/model）。"""
        return litellm_model_name(self.api_type, self.model)

    @property
    def litellm_embed_model(self) -> str:
        """计算 litellm embedding 模型标识符（Ollama 使用 ollama/ 前缀）。"""
        return litellm_model_name(self.api_type, self.model, embedding=True)

    @property
    def use_flat_image_url(self) -> bool:
        """扁平 image_url 格式判定：显式配置优先，缺省按 api_type（ollama 扁平）。"""
        fmt = (self.image_url_format or "").strip().lower()
        if fmt:
            return fmt == "flat"
        return self.api_type == API_TYPE_OLLAMA

    @property
    def supports_base64_vision(self) -> bool:
        return self.vision_format in ("base64", "both")

    @property
    def supports_url_vision(self) -> bool:
        return self.vision_format in ("url", "both")

    @property
    def routing_types(self) -> tuple[str, ...]:
        """声明的能力与由视觉开关启用的对话视觉路由，保持配置顺序。"""
        types = list(self.model_types)
        if self.supports_vision and ModelType.CHAT.value in types:
            types.append(ModelType.VISION.value)
        return tuple(dict.fromkeys(types))

    def has_type(self, mt: ModelType) -> bool:
        return mt.value in self.model_types

    @property
    def active(self) -> bool:
        """供应商总开关与单个模型选择独立，暂停时保留模型的选择与排序。"""
        return self.enabled and self.connection_enabled

    @property
    def connection_enabled(self) -> bool:
        return self.account_enabled is True if self.api_type in DRIVERS else self.provider_enabled is True

    @property
    def can_be_default_chat(self) -> bool:
        return self.active and self.supports_tools and self.has_type(ModelType.CHAT)

    def normalized_builtin_tools(self) -> List[Dict[str, Any]]:
        """归一化内置工具声明：字符串转 {"type": name}，dict 浅拷贝返回。

        copy-on-write：返回的副本供 wire 层自由加工（如注入缓存断点），
        共享配置对象永不被改写。
        """
        result: List[Dict[str, Any]] = []
        for item in self.builtin_tools:
            if isinstance(item, str):
                result.append({"type": item.strip()})
            else:
                result.append({**item, "type": item["type"].strip()})
        return result

    def to_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {
            **self.speed_settings(),
            "name": self.name,
            "base_url": self.base_url,
            "api_key": self.api_key,
            "model": self.model,
            "api_type": self.api_type,
            "temperature": self.temperature,
            "top_p": self.top_p,
            "max_tokens": self.max_tokens,
            "frequency_penalty": self.frequency_penalty,
            "presence_penalty": self.presence_penalty,
            "timeout": self.timeout,
            "proxy_mode": self.proxy_mode,
            "supports_vision": self.supports_vision,
            "supports_video": self.supports_video,
            "supports_tools": self.supports_tools,
            "supports_forced_tool_choice": self.supports_forced_tool_choice,
            "vision_format": self.vision_format,
            "model_types": self.model_types,
            "provider_id": self.provider_id,
            "supports_reasoning": self.supports_reasoning,
            "context_window": self.context_window,
            "request_params": self.request_params,
            "cache_system_prompt": self.cache_system_prompt,
            "extra_body": self.extra_body,
            "chat_protocol": self.chat_protocol,
            "builtin_tools": self.builtin_tools,
            "media_protocol": self.media_protocol,
            "media_protocol_override": self.media_protocol_override,
            "enabled": self.enabled,
        }
        if self.thinking:
            d["thinking"] = self.thinking
        if self.extra_params:
            d["extra_params"] = self.extra_params
        if self.extra_headers:
            d["extra_headers"] = self.extra_headers
        return d

    def speed_settings(self) -> dict[str, Any]:
        return {
            **({"reply_speed": self.reply_speed} if self.reply_speed != "standard" else {}),
            **({"speed_fallback": True} if self.speed_fallback else {}),
            **({"speed_modes": list(self.speed_modes)} if self.speed_modes else {}),
        }

    def to_model_dict(self) -> Dict[str, Any]:
        """序列化为供应商-模型层级格式中的模型条目（不含供应商级字段）。"""
        d: Dict[str, Any] = {
            "id": self.name,
            "name": self.name,
            "model": self.model,
            "model_types": self.model_types,
            "supports_vision": self.supports_vision,
            "supports_video": self.supports_video,
            "supports_tools": self.supports_tools,
            "supports_forced_tool_choice": self.supports_forced_tool_choice,
            "vision_format": self.vision_format,
            "supports_reasoning": self.supports_reasoning,
            "context_window": self.context_window,
            "request_params": self.request_params,
            "extra_body": self.extra_body,
            "chat_protocol": self.chat_protocol,
        }
        if self.media_protocol_override is not None:
            d["media_protocol_override"] = self.media_protocol_override
        if self.builtin_tools:
            d["builtin_tools"] = self.builtin_tools
        # 采样/超时参数为可选覆盖项：仅在显式配置（非默认）时写入，避免配置文件冗余
        if self.temperature is not None:
            d["temperature"] = self.temperature
        if self.top_p is not None:
            d["top_p"] = self.top_p
        if self.max_tokens is not None:
            d["max_tokens"] = self.max_tokens
        if self.embedding_dims:
            d["embedding_dims"] = self.embedding_dims
        if self.embedding_max_batch:
            d["embedding_max_batch"] = self.embedding_max_batch
        if self.embedding_protocol:
            d["embedding_protocol"] = self.embedding_protocol
        if self.cache_affinity is not None:
            d["cache_affinity"] = self.cache_affinity
        if self.cache_system_prompt:
            d["cache_system_prompt"] = True
        if self.image_url_format:
            d["image_url_format"] = self.image_url_format
        if self.frequency_penalty:
            d["frequency_penalty"] = self.frequency_penalty
        if self.presence_penalty:
            d["presence_penalty"] = self.presence_penalty
        if self.timeout != DEFAULT_TIMEOUT:
            d["timeout"] = self.timeout
        if self.extra_params:
            d["extra_params"] = self.extra_params
        if self.extra_headers:
            d["extra_headers"] = self.extra_headers
        d.update(self.speed_settings())
        d["reply_reasoning_auto_rounds"] = self.reply_reasoning_auto_rounds
        if self.reply_reasoning_auto:
            d["reply_reasoning_auto"] = True
        if self.thinking_endpoint:
            d["thinking_endpoint"] = self.thinking_endpoint
        if self.reasoning_effort:
            d["reasoning_effort"] = self.reasoning_effort
        if self.thinking:
            d["thinking"] = self.thinking
        if not self.enabled:
            d["enabled"] = False
        return d

    @classmethod
    def from_provider(cls, provider: ProviderConfig, model_id: str, data: dict[str, Any]) -> "LLMClientConfig":
        """绑定供应商连接，兼容旧文件保存的生效协议值；所有入参走同一套模型校验。"""
        legacy = data.get("media_protocol")
        override = data.get("media_protocol_override", legacy if legacy != provider.media_protocol else None)
        return cls.from_dict({
            **data, **provider.to_dict(), "name": model_id, "provider_id": provider.id,
            "connection_id": provider.connection_id, "account_enabled": provider.account_enabled,
            "provider_enabled": provider.provider_enabled,
            "media_protocol_override": override,
        })

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "LLMClientConfig":
        filtered = {}
        for k, v in data.items():
            if k in cls.__dataclass_fields__:
                filtered[k] = v
        if "model_types" not in filtered:
            types = ["chat"]
            if data.get("supports_embedding"):
                types.append("embedding")
            filtered["model_types"] = types
        cfg = cls(**filtered)
        # 旧版逐档验证在读取时迁移，下次保存只写入协约。
        checks = data.get("reasoning_checks")
        if not cfg.thinking and isinstance(checks, dict):
            for protocol in cfg._thinking_protocols():
                key = endpoint_key(cfg, protocol)
                levels = checks.get(key)
                if isinstance(levels, list) and (spec := standard_thinking(tuple(levels))):
                    cfg.thinking, cfg.thinking_endpoint = spec, key
                    break
        return cfg
