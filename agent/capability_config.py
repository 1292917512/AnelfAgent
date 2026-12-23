"""视觉与声音路由的配置契约，供配置中心、工具和执行期共用。

模型可见：配置工具返回实际生效顺序，对错误链给出可操作的参数或配置错误。
Token：仅配置操作返回顺序和错误，不增加常规调用开销。
缓存：不修改稳定前缀。
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field

from core.config import ConfigManager
from core.tool_errors import ErrorCause, error_from_exception, tool_error

if TYPE_CHECKING:
    from agent.capabilities import CapabilityRouter


class ProviderPolicy(BaseModel):
    """单个提供者的尝试时限及失败后是否继续优先级链。"""

    model_config = ConfigDict(frozen=True, strict=True, extra="forbid", allow_inf_nan=False)
    timeout: float | None = Field(default=None, gt=0)
    fallback: bool = True


def provider_policies(value: object) -> dict[str, dict[str, Any]]:
    """校验所有提供者的识别策略，保留暂时离线的组件配置。"""
    if not isinstance(value, dict):
        raise ValueError("识别策略必须是按提供者名称索引的 JSON 对象")
    policies = {}
    for name, raw in value.items():
        if not isinstance(name, str) or not name.strip() or name != name.strip() or name == "auto":
            raise ValueError("提供者名称无效")
        try:
            options = ProviderPolicy.model_validate(raw).model_dump(exclude_unset=True)
        except ValueError:
            raise ValueError("识别策略只接受有限正数 timeout 和布尔值 fallback") from None
        if options:
            policies[name] = options
    return policies


def provider_chain(value: object) -> list[str]:
    """规范化顺序。空列表恢复自动，错误值不可隐式扩大调用范围。"""
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item.strip() or item.strip() == "auto" for item in value
    ):
        raise ValueError("提供者顺序必须是有效名称的 JSON 数组，恢复自动请使用 []")
    return list(dict.fromkeys(item.strip() for item in value))


def provider_priorities(value: object, capabilities: tuple[str, ...]) -> dict[str, list[str]]:
    """仅保存明确指定的链，离线组件的名称仍可保留。"""
    if not isinstance(value, dict) or any(cap not in capabilities for cap in value):
        raise ValueError(f"提供者优先级必须是按能力索引的对象，可选 {' / '.join(capabilities)}")
    return {cap: chain for cap, raw in value.items() if (chain := provider_chain(raw))}


def save_tool_config(config_key: str, updated: object, **receipt: Any) -> str:
    """写入成功后才返回成功回执，环境覆盖和存储错误不向工具调用者抛异常。"""
    from agent.config import save_config_value

    try:
        save_config_value(config_key, updated)
    except ValueError as exc:
        return tool_error(str(exc), cause=ErrorCause.CONFIG, retryable=False)
    except Exception as exc:
        return error_from_exception(exc, action="保存能力配置")
    return json.dumps({"success": True, **receipt}, ensure_ascii=False)


def set_provider_priority(router: CapabilityRouter, capabilities: tuple[str, ...], key: str, value: str) -> str:
    """AI 配置工具只能指定已注册且声明了所选能力的提供者。"""
    cap = key.partition(".")[2].strip()
    if cap not in capabilities:
        return tool_error(f"未知能力名: {cap}", cause=ErrorCause.PARAM, retryable=False,
                          hint=f"可选: {' / '.join(capabilities)}")
    try:
        raw = json.loads(value)
    except json.JSONDecodeError:
        raw = value.split(",") if value.strip() else []
    try:
        chain = provider_chain(raw)
    except ValueError as exc:
        return tool_error(str(exc), cause=ErrorCause.PARAM, retryable=False)
    allowed = router.default_chain(cap)
    if any(name not in allowed for name in chain):
        return tool_error(f"提供者未注册或不支持 {cap}", cause=ErrorCause.PARAM, retryable=False,
                          hint=f"可选: {' / '.join(allowed)}")
    current = ConfigManager.get(router.config_key, {})
    if not isinstance(current, dict):
        return tool_error("当前优先级配置须为 JSON 对象", cause=ErrorCause.CONFIG, retryable=False)
    updated = current.copy()
    if chain:
        updated[cap] = chain
    else:
        updated.pop(cap, None)
    return save_tool_config(router.config_key, updated, key=key, chain=chain or allowed)
