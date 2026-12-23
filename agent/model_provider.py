"""把模型接口适配为能力提供者，组件路由不持有模型池或协议客户端。

模型可见：工具回执保留现有模型字段，附本地配置 ID 与已脱敏的失败明细。
Token：按需查询配置或发生回退时才返回候选清单或诊断。
缓存：仅影响动态工具结果，不改动稳定前缀。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from agent.capabilities import (
    CapabilityNotSupported,
    CapabilityRouter,
    ProviderChainError,
    ProviderPolicy,
    ProviderUnavailable,
)
from agent.llm.config import ModelType
from agent.llm.fallback import fallback_enabled
from agent.llm.llm_client import LLMNotConfiguredError
from agent.llm.media_client import MediaClient
from agent.llm.model_api import ModelAPI, ModelCallError, ModelResult, get_model_api
from agent.llm.model_execution import execute_media


def media_receipt(result: ModelResult[Any], **payload: Any) -> dict[str, Any]:
    """生成类工具沿用上游 model 名，model_id 表示项目内配置 ID。"""
    return {**result.details, **payload, "model": result.model, "model_id": result.model_id}


class ModelsProvider(ABC):
    """使用同一模型接口完成能力发现和调用，类型映射由各领域声明一次。"""

    name = "models"
    model_types: Mapping[str, ModelType]

    def __init__(self, models: ModelAPI | None = None) -> None:
        self.models = models if models is not None else get_model_api()
        self.capabilities = frozenset(self.model_types)

    def router(
        self, *, config_key: str, log_tag: str,
        provider_policy: Callable[[str, str], ProviderPolicy] | None = None,
    ) -> CapabilityRouter:
        """建立领域路由，模型与组件间的失败切换共用该模型类型的总开关。"""
        router = CapabilityRouter(
            config_key=config_key, log_tag=log_tag, default_chain=[self.name],
            allow_fallback=lambda cap: cap in self.model_types and fallback_enabled(self.model_types[cap]),
            provider_policy=provider_policy,
        )
        router.register(self)
        return router

    def is_configured(self, capability: str) -> bool:
        kind = self.model_types.get(capability)
        return kind is not None and bool(self.models.list_models(kind))

    def status_details(self, capability: str) -> dict[str, Any]:
        """只公开类型、配置 ID 和失败切换状态。"""
        kind = self.model_types.get(capability)
        if kind is None:
            return {}
        return {"model_type": kind.value, "model_ids": self.models.list_models(kind),
                "fallback": fallback_enabled(kind)}

    async def run(self, capability: str, **kwargs: Any) -> dict[str, Any]:
        if capability not in self.capabilities:
            raise CapabilityNotSupported(f"models 提供者不支持能力 '{capability}'")
        try:
            return await self._invoke(capability, **kwargs)
        except LLMNotConfiguredError as exc:
            raise ProviderUnavailable(str(exc)) from exc
        except ModelCallError as exc:
            raise ProviderChainError(str(exc), exc.errors) from exc

    @abstractmethod
    async def _invoke(self, capability: str, **kwargs: Any) -> dict[str, Any]:
        """将领域参数及返回值映射到模型接口。"""

    async def _manage(
        self, capability: str, invoke: Callable[[str, MediaClient], Awaitable[dict[str, Any]]],
    ) -> dict[str, Any]:
        """音色管理和歌词创作复用模型执行器，不另建候选链。"""
        result = await execute_media(self.models.manager, self.model_types[capability], invoke)
        return {"model": result.model, **result.details, **result.value, "model_id": result.model_id}
