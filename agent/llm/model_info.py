"""Token 计数和 LiteLLM 模型元数据。

模型可见：已配置的 Responses 思考档位透传到请求，不为未启用的客户端添加参数。
Token 影响：输入不增加文本，输出思考量取决于服务端对请求档位的实现。
缓存影响：仅同步模型能力，不修改提示词前缀或缓存键。
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any, Dict, Optional

import litellm

from agent.llm.config import LLMClientConfig, ModelType
from core.log import debug


def model_types_for_mode(mode: str) -> list[str]:
    """把 LiteLLM 元数据的接口模式映射到可执行的模型能力。"""
    aliases = {
        "completion": ModelType.CHAT, "responses": ModelType.CHAT,
        "audio_transcription": ModelType.ASR, "audio_speech": ModelType.TTS,
        "image_generation": ModelType.IMAGE_GEN,
    }
    if mode in aliases:
        return [aliases[mode].value]
    return [kind.value for kind in ModelType if kind.value == mode]


def count_tokens(model: str, messages: list[dict]) -> int:
    """计算消息列表的 token 数（基于模型的 tokenizer）。

    tokenizer 不可用时返回字符数/4 的兜底估计并记录 DEBUG 日志，
    避免静默返回 0 导致上游误判上下文为空。
    """
    try:
        return litellm.token_counter(model=model, messages=messages)
    except Exception as exc:
        total = 0
        for msg in messages:
            content = msg.get("content")
            if isinstance(content, str):
                total += len(content)
            elif isinstance(content, list):
                total += sum(
                    len(part["text"])
                    for part in content
                    if isinstance(part, dict) and isinstance(part.get("text"), str)
                )
        debug(
            f"token_counter 失败 ({type(exc).__name__}: {exc})，"
            f"使用字符数/4 兜底估计 ({total} 字符)",
            tag="模型",
        )
        return total // 4

def count_text_tokens(model: str, text: str) -> int:
    """计算纯文本的 token 数（失败时字符数/4 兜底估计）。"""
    try:
        return litellm.token_counter(model=model, text=text)
    except Exception as exc:
        debug(
            f"token_counter 失败 ({type(exc).__name__}: {exc})，"
            f"使用字符数/4 兜底估计 ({len(text)} 字符)",
            tag="模型",
        )
        return len(text) // 4

def get_max_tokens(model: str) -> Optional[int]:
    """查询模型的最大上下文 token 数。"""
    try:
        return litellm.get_max_tokens(model)
    except Exception:
        return None

def get_model_info(model: str) -> Dict[str, Any]:
    """查询模型完整信息（上下文窗口 / 输出上限 / 能力 / 价格）。"""
    try:
        return dict(litellm.get_model_info(model))
    except Exception:
        return {}

def get_model_cost(model: str) -> Optional[Dict[str, Any]]:
    """查询模型的价格信息（input_cost_per_token / output_cost_per_token 等）。"""
    # litellm 的 get_model_info 内部有小写索引，此处对齐同样的归一语义
    return litellm.model_cost.get(model) or litellm.model_cost.get(model.lower())


def _custom_entry(cfg: LLMClientConfig, *, reasoning: bool) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "input_cost_per_token": 0,
        "output_cost_per_token": 0,
        "cache_creation_input_token_cost": 0,
        "cache_read_input_token_cost": 0,
        "litellm_provider": cfg.litellm_model.partition("/")[0],
        "mode": cfg.model_types[0] if cfg.model_types else "chat",
        "supports_function_calling": cfg.supports_tools,
        "supports_vision": cfg.supports_vision,
        "supports_reasoning": reasoning,
    }
    if cfg.context_window:
        entry["max_tokens"] = cfg.context_window
        entry["max_input_tokens"] = cfg.context_window
    if cfg.max_tokens:
        entry.setdefault("max_tokens", cfg.max_tokens)
        entry["max_output_tokens"] = cfg.max_tokens
    return entry


class CustomModelCatalog:
    """只刷新本管理器注册的模型，避免覆盖内置模型的能力或价格。"""

    def __init__(self) -> None:
        self._owned: set[str] = set()

    def sync(self, configs: Iterable[LLMClientConfig]) -> int:
        """同名路由共享能力上限，各客户端仍按自己的协约决定是否发送档位。"""
        models: dict[str, LLMClientConfig] = {}
        reasoning: set[str] = set()
        for cfg in configs:
            key = cfg.litellm_model
            models[key] = cfg
            if cfg.supports_reasoning:
                reasoning.add(key)

        changes: dict[str, dict[str, Any]] = {}
        for key, cfg in models.items():
            enabled = key in reasoning
            existing = get_model_cost(key)
            if existing is not None:
                if key in self._owned and existing.get("supports_reasoning") != enabled:
                    changes[key] = {"supports_reasoning": enabled}
            elif get_model_cost(key.partition("/")[2]) is None:
                changes[key] = _custom_entry(cfg, reasoning=enabled)
        if changes:
            litellm.register_model(changes)
            self._owned.update(changes)
        return len(changes)
