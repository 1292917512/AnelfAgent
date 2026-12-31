"""LLMManager 模型配置到 Cognee LLM/Embedding 配置的解析桥接。

Cognee 的 LLM 适配层与主对话模型相互独立，默认使用 litellm_native；
显式选择 instructor_mode 时启用 Instructor。全部模型来源共用参数预算。

模型看到什么：Cognee 各阶段使用宿主解析的模型，抽取指令遵循所选模式。
token 影响：沿用抽取输出上限，不向环境中的备用模型重发请求。
缓存影响：只影响独立抽取请求，不修改主对话前缀。

自动映射继承模型的思考契约和记忆用途温度。自定义来源保留显式的请求参数。
显式 Instructor 模式按其适配器要求处理端点，不在默认 Native 路径强制工具调用。
"""

from __future__ import annotations

from functools import cache
from typing import TYPE_CHECKING, Any, Optional

from agent.llm.config import LLMClientConfig, ModelType
from agent.llm.providers.catalog import EXPORTABLE_TYPES
from agent.llm.providers.embedding import embedding_route
from agent.llm.providers.temperature import resolve_temperature
from agent.llm.reply_reasoning import effort_choices, model_effort
from agent.llm.url_utils import validate_remote_url

from .chat_parameters import build_chat_args
from .chat_routing import AUTO_CHAT_TYPES, allows_forced_tools, available_modes, resolve_route
from .config import (
    COGNEE_CHAT_PROVIDERS,
    MODEL_SOURCE_AUTO,
    MODEL_SOURCE_CUSTOM,
    MODEL_SOURCE_MODEL,
    CogneeChatModelConfig,
    CogneeEmbeddingModelConfig,
)
from .errors import CogneeConfigError as CogneeConfigError

if TYPE_CHECKING:
    from agent.llm.llm_manager import LLMManager

# cognee embedding 引擎的显式分支；其余 provider 统一走 LiteLLMEmbeddingEngine
_COGNEE_NATIVE_EMBED_PROVIDERS = frozenset({"openai", "ollama", "azure"})

# 嵌入输入上限帽（tokens），同时决定摄入切片粒度与嵌入截断点。cognee 未配置时
# 默认 4096——细切一半会与存量按 8191 粒度嵌入的数据产生混合粒度；取 8191
# 保持摄入粒度一致。上限更低的模型由 cognee 按 min(帽, 模型限) 自动下调
_EMBEDDING_INPUT_CAP_TOKENS = 8191


def _chat_catalog(manager: LLMManager) -> tuple[list[LLMClientConfig], LLMClientConfig | None]:
    """界面与实际调用共用自动映射顺序。先选 OpenAI 协议，再考虑默认模型及原优先级。"""
    configs: list[LLMClientConfig] = [
        client.config for client in manager.get_all_by_type(ModelType.CHAT)
        if client is not None and client.config.active and client.config.api_type in EXPORTABLE_TYPES
    ]
    default = manager.get_default() if configs else None
    auto = min(
        (cfg for cfg in configs if cfg.api_type in AUTO_CHAT_TYPES),
        key=lambda cfg: (cfg.api_type != "openai", default is None or cfg is not default.config),
        default=None,
    )
    return configs, auto


def chat_mode_options(manager: LLMManager) -> dict[str, Any]:
    """按来源提供可选模式，连接配置不进入选项。"""
    configs, auto = _chat_catalog(manager)
    # 单次配置查询内只检查一次相同能力，下一次查询重新读取模型声明和依赖。
    modes = cache(available_modes)
    by_model = {cfg.name: modes(cfg.api_type, allows_forced_tools(cfg)) for cfg in configs}

    def choices(cfg: LLMClientConfig) -> dict[str, Any]:
        if not cfg.supports_reasoning or not cfg.thinking:
            return {}
        try:
            route = resolve_route(api_type=cfg.api_type, model=cfg.litellm_model, endpoint=cfg.base_url, mode_id="", cfg=cfg)
        except CogneeConfigError:
            # 单个未完成配置的模型不能阻止用户切换到其他模型。
            return {}
        return effort_choices(cfg, route.protocol).fields()

    return {
        "auto_model": auto.name if auto else "",
        "reasoning": {cfg.name: choices(cfg) for cfg in configs},
        "auto": by_model[auto.name] if auto is not None else [""],
        "model": by_model,
        "custom": {provider: modes(provider, True) for provider in COGNEE_CHAT_PROVIDERS},
    }


def _select_chat(chat: CogneeChatModelConfig, manager: LLMManager) -> LLMClientConfig | None:
    if chat.source == MODEL_SOURCE_CUSTOM:
        if chat.provider not in COGNEE_CHAT_PROVIDERS:
            raise CogneeConfigError(f"cognee 不支持的 provider: '{chat.provider}'")
        if not chat.model:
            raise CogneeConfigError("自定义模型必须填写模型标识（如 openai/gpt-4o-mini）")
        return None
    if chat.source == MODEL_SOURCE_MODEL:
        client = _find_client(manager, chat.model_id, "chat")
        if client is None or not client.config.active:
            raise CogneeConfigError(f"指定的 chat 模型 '{chat.model_id}' 不存在或已停用，请在模型管理中确认")
        if client.config.api_type not in EXPORTABLE_TYPES:
            raise CogneeConfigError(f"模型 '{chat.model_id}' 的协议 {client.config.api_type} 不受 cognee 支持")
        cfg: LLMClientConfig = client.config
        return cfg
    if chat.source != MODEL_SOURCE_AUTO:
        raise CogneeConfigError("未知的 Cognee 抽取模型来源，请重新选择")
    _, auto = _chat_catalog(manager)
    if auto is None:
        raise CogneeConfigError("没有可用的 cognee 兼容 chat 模型，请在模型管理中启用模型或自定义配置")
    return auto


def resolve_chat_llm_config(chat_cfg: CogneeChatModelConfig, manager: LLMManager) -> dict[str, Any]:
    """把一次选模解析为完整的 SDK 配置。切换时显式清除前一个模式和 API 版本。"""
    cfg = _select_chat(chat_cfg, manager)
    route = resolve_route(
        api_type=cfg.api_type if cfg else chat_cfg.provider,
        model=cfg.litellm_model if cfg else chat_cfg.model,
        endpoint=cfg.base_url if cfg else chat_cfg.endpoint,
        mode_id=chat_cfg.instructor_mode,
        cfg=cfg,
    )
    args = build_chat_args(chat_cfg, cfg, route)
    if cfg is not None:
        client = manager.get_client(cfg.name)
        if client is None or client.config is not cfg:
            raise CogneeConfigError("抽取模型已变更，请重新加载模型配置")
        caps = client.temperature_capability
        effort = model_effort(cfg, route.protocol, chat_cfg.reasoning_effort)
        explicit = args.get("extra_body", {}).pop("temperature", args.pop("temperature", None))
        temperature = (caps.resolve(explicit, thinking=effort != "off") if explicit is not None else
                       resolve_temperature(cfg, caps, effort=effort, purpose=manager.router.policy.rule("memory").temperature))
        if temperature is not None:
            args["temperature"] = temperature
    key = cfg.api_key if cfg else chat_cfg.api_key
    if route.endpoint:
        try:
            validate_remote_url(route.endpoint, bool(key or args.get("extra_headers")))
        except ValueError as exc:
            raise CogneeConfigError(str(exc)) from exc
    # Cognee 的两种 Ollama 客户端都要求非空凭据，本地 Ollama 可使用约定的占位值。
    if route.provider == "ollama" and not key:
        key = "ollama"
    return {
        "llm_provider": route.provider,
        "llm_model": route.model,
        "llm_endpoint": route.endpoint,
        "llm_api_key": key or None,
        "llm_api_version": None if cfg else chat_cfg.api_version or None,
        # SDK 会按阶段读取环境覆盖，遇到拒绝时还可自行切换备用模型。
        # 每次应用都清空这些入口，所有阶段只使用宿主解析的同一条路由。
        **{f"llm_{stage}_{key}": value
           for stage in ("extraction", "summarization", "query")
           for key, value in (("model", ""), ("provider", ""), ("endpoint", ""),
                              ("api_key", None), ("api_version", None))},
        "fallback_model": "",
        "fallback_endpoint": "",
        "fallback_api_key": "",
        "structured_output_framework": "instructor" if route.mode.wire else "litellm_native",
        "llm_instructor_mode": route.mode.wire,
        "llm_max_completion_tokens": args["max_tokens"],
        "llm_args": args,
    }


# ==================================================================
# Embedding 解析
# ==================================================================


def resolve_embedding_llm_config(
    emb_cfg: CogneeEmbeddingModelConfig,
    manager: LLMManager,
) -> Optional[dict[str, Any]]:
    """解析 cognee set_embedding_config payload；无可用 embedding 时返回 None。"""
    if emb_cfg.source == MODEL_SOURCE_CUSTOM:
        if not emb_cfg.model:
            raise CogneeConfigError("自定义 Embedding 必须填写模型标识")
        payload: dict[str, Any] = {
            "embedding_provider": emb_cfg.provider or "openai",
            "embedding_model": emb_cfg.model,
            "embedding_api_key": emb_cfg.api_key or None,
            "embedding_endpoint": emb_cfg.endpoint,
            "embedding_max_completion_tokens": _EMBEDDING_INPUT_CAP_TOKENS,
        }
        if emb_cfg.dimensions > 0:
            payload["embedding_dimensions"] = emb_cfg.dimensions
        return payload

    if emb_cfg.source == MODEL_SOURCE_MODEL:
        client = _find_client(manager, emb_cfg.model_id, "embedding")
        if client is None or not client.config.active or client.config.api_type not in EXPORTABLE_TYPES:
            raise CogneeConfigError(
                f"指定的 embedding 模型 '{emb_cfg.model_id}' 不存在，请在模型管理中确认"
            )
        return _embed_payload_from_client(client, emb_cfg.dimensions)

    if emb_cfg.source != MODEL_SOURCE_AUTO:
        raise CogneeConfigError("未知的 Cognee 向量模型来源，请重新选择")
    client = manager.get_embedding_client()
    if client is None:
        return None
    return _embed_payload_from_client(client, emb_cfg.dimensions)


def _embed_payload_from_client(client: Any, dimensions: int = 0) -> dict[str, Any]:
    cfg = client.config
    provider = _embed_provider_name(cfg.api_type)
    if provider not in _COGNEE_NATIVE_EMBED_PROVIDERS:
        provider = "openai"
    payload: dict[str, Any] = {
        "embedding_provider": provider,
        "embedding_model": cfg.litellm_embed_model,
        "embedding_api_key": cfg.api_key or None,
        "embedding_endpoint": embedding_route(cfg).compatible_endpoint,
        "embedding_max_completion_tokens": _EMBEDDING_INPUT_CAP_TOKENS,
    }
    dims = dimensions or getattr(cfg, "embedding_dims", 0) or getattr(client, "dimensions", 0)
    if isinstance(dims, int) and dims > 0:
        payload["embedding_dimensions"] = dims
    # cognee 默认批量 100，部分供应商单批上限更低（如 text-embedding-v4 限 10），
    # 透传客户端配置的单批上限避免批量超限 400
    max_batch = getattr(cfg, "embedding_max_batch", 0) or 0
    if max_batch > 0:
        payload["embedding_batch_size"] = max_batch
    return payload


def _embed_provider_name(api_type: str) -> str:
    aliases = {
        "openai_compatible": "openai",
        "azure_openai": "azure",
    }
    value = (api_type or "openai").strip().lower()
    return aliases.get(value, value)


# ==================================================================
# 内部辅助
# ==================================================================


def _find_client(manager: LLMManager, model_id: str, model_type: str) -> Optional[Any]:
    """按 id 在 LLMManager 中查找指定类型的客户端。"""
    if not model_id:
        return None
    client = manager.get_client(model_id)
    if client is None:
        return None
    if model_type and model_type not in (client.config.model_types or []):
        return None
    return client


def summarize_resolved(payload: Optional[dict[str, Any]], *, kind: str) -> dict[str, Any]:
    """生成脱敏的已解析配置摘要，供状态接口展示。"""
    if not payload:
        return {}
    prefix = "llm" if kind == "chat" else "embedding"
    return {
        "provider": payload.get(f"{prefix}_provider", ""),
        "model": payload.get(f"{prefix}_model", ""),
        "endpoint": payload.get(f"{prefix}_endpoint", ""),
        "instructor_mode": payload.get("llm_instructor_mode", "") if kind == "chat" else "",
        "api_key_set": bool(payload.get(f"{prefix}_api_key")),
        **({"request_timeout_seconds": payload.get("llm_args", {}).get("timeout")} if kind == "chat" else {}),
    }
