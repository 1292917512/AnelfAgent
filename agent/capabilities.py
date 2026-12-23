"""能力提供者路由框架 — 各领域能力（视觉生成/声音合成等）的统一分发骨架。

分层约定：
- 核心层定义 ``CapabilityProvider`` 协议与 ``CapabilityRouter`` 路由；
- 内部模型利用：各领域内置名为 ``models`` 的提供者，桥接模型配置
  （llm_clients.json）中对应类型的模型优先级链；
- 第三方组件：频道经 agent.channel、实体经 entities._sdk 把同一协议的提供者挂进路由，
  未显式配置优先级链时自动加入链尾（即插即用）；

解析语义：
- 工具参数 provider=auto（默认）按优先级选择可用提供者，失败切换遵循对应能力的模型策略；
- 显式指定 provider 不做隐式回退，不可用即报明原因；
- 优先级链经配置键（JSON 字典 {能力: [provider 名]}）调整，留空/缺失时
  为默认链 + 已注册组件（注册顺序）。

Model Experience：能力状态区分自动链与显式配置，失败结果保留提供者与能力归属。
仅按需工具结果增加少量诊断字段，不注入提示词，不改变缓存前缀。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any, Dict, List, NamedTuple, Optional, Protocol, Tuple, runtime_checkable

from agent.capability_config import ProviderPolicy, provider_chain
from agent.llm.adapter_base import MediaOutcomeUnknown
from core.config import ConfigManager
from core.log import log
from core.registration import belongs_to, record_mapping
from core.sanitizer import sanitize_text
from core.tool_errors import ErrorCause


class ProviderUnavailable(Exception):
    """提供者未配置/不可用，路由器跳过并尝试下一提供者。"""


class CapabilityNotSupported(Exception):
    """提供者不支持该能力/操作，路由器跳过并尝试下一提供者。"""


class ProviderChainError(RuntimeError):
    """模型链全部失败，携带逐模型错误明细（路由器聚合归因用）。"""

    def __init__(self, message: str, model_errors: Dict[str, str]) -> None:
        super().__init__(message)
        self.model_errors = model_errors


@runtime_checkable
class CapabilityProvider(Protocol):
    """能力提供者协议：声明能力集合，按能力执行调用。"""

    name: str
    capabilities: frozenset[str]

    def is_configured(self, capability: str) -> bool:
        """该能力所需的凭据/模型是否就绪。未就绪时路由器跳过本提供者。"""
        ...

    def status_details(self, capability: str) -> Dict[str, Any]:
        """能力状态的附加诊断信息（供面板展示与排障），默认无。"""
        ...

    async def run(self, capability: str, **kwargs: Any) -> Dict[str, Any]:
        """执行能力调用，成功返回产物 dict；不可用/不支持抛对应异常。"""
        ...


def error_payload(
    message: str,
    *,
    cause: "ErrorCause | None" = None,
    hint: str = "",
    retryable: "bool | None" = None,
    **context: Any,
) -> Dict[str, Any]:
    """构造与 core.tool_errors.tool_error 同构的错误 dict（路由内部 dict 流使用）。"""
    payload: Dict[str, Any] = {"success": False, "error": message}
    if cause is not None:
        payload["cause"] = cause.value
    if hint:
        payload["hint"] = hint
    if retryable is not None:
        payload["retryable"] = retryable
    for key, value in context.items():
        if value is not None:
            payload[key] = value
    return payload


def classify_provider_errors(errors: Dict[str, str]) -> Tuple[ErrorCause, bool, str]:
    """根据各提供者/模型错误详情推断整体归因，让 AI 拿到可决策的 cause/hint。"""
    detail = " ".join(errors.values()).lower()
    if any(k in detail for k in ("http 401", "http 403", "(1004)", "[1004]", "(2049)", "[2049]",
                                 "invalid api key", "unauthorized")):
        return (ErrorCause.CONFIG, False, "API Key 无效或无权限，请检查对应提供者的密钥配置")
    if any(k in detail for k in ("http 402", "(1008)", "[1008]", "余额", "insufficient")):
        return (ErrorCause.CONFIG, False, "账户余额不足，请充值后重试")
    if any(k in detail for k in ("http 422", "(1026)", "[1026]", "(1027)", "[1027]", "敏感")):
        return (ErrorCause.PARAM, False, "内容触发平台敏感审核，请调整提示词/素材后重试")
    if any(k in detail for k in ("无法下载", "已过期", "expired")):
        return (ErrorCause.NOT_FOUND, False, "媒体链接已过期，无法恢复")
    if "http 429" in detail:
        return (ErrorCause.NETWORK, True, "触发平台限流，可稍后重试")
    if "timeout" in detail or "超时" in detail:
        return (ErrorCause.TIMEOUT, True, "可稍后重试")
    return (ErrorCause.NETWORK, True, "可稍后重试，或在配置中调整该能力的提供者优先级")


class _Registration(NamedTuple):
    owner: str
    provider: CapabilityProvider


class CapabilityRouter:
    """能力路由器：提供者注册表 + 配置化优先级链 + 失败降级分发。

    Args:
        config_key: 优先级链配置键（JSON 字典 {能力名: [提供者名]}）；
            某能力未配置/为空时取默认链并自动追加已注册组件。
        default_chain: 各能力兜底链（通常为 ["models"]，内部模型利用）。
        log_tag: 日志标签。
        allow_fallback: 该能力的调用失败后是否允许尝试另一提供者。
    """

    def __init__(
        self, *, config_key: str, default_chain: List[str], log_tag: str,
        allow_fallback: Callable[[str], bool],
        provider_policy: Callable[[str, str], ProviderPolicy] | None = None,
    ) -> None:
        self._providers: dict[str, _Registration] = {}
        self.config_key = config_key
        self._default_chain = list(default_chain)
        self._log_tag = log_tag
        self._allow_fallback = allow_fallback
        self._provider_policy = provider_policy

    # ------------------------------------------------------------------
    # 注册表
    # ------------------------------------------------------------------

    def register(self, provider: CapabilityProvider, *, owner: str = "") -> None:
        """同一组件重载可替换自身。SDK 声明按调用模块归属，允许复用共享实现类。"""
        name = getattr(provider, "name", "")
        if not isinstance(name, str) or not name or name.strip() != name or name == "auto":
            raise ValueError("能力提供者名称无效")
        caps = getattr(provider, "capabilities", None)
        if not caps or isinstance(caps, str) or any(not isinstance(cap, str) or not cap for cap in caps):
            raise ValueError(f"能力提供者 {name} 未声明 capabilities")
        existing = self._providers.get(name)
        if owner and (name in self._default_chain or (existing and existing.owner != owner)):
            raise ValueError(f"能力提供者名称已占用: {name}")
        owner = owner or type(provider).__module__
        record_mapping(self._providers, name, owner=owner)
        self._providers[name] = _Registration(owner, provider)
        log(f"能力提供者已注册: {name} ({sorted(caps)})", "DEBUG", tag=self._log_tag)

    def unregister(self, name: str, *, owner: str = "") -> None:
        existing = self._providers.get(name)
        if existing and (not owner or existing.owner == owner):
            self._providers.pop(name)

    def unregister_by_module(self, module: str) -> None:
        """移除指定模块注册的提供者，其他组件继续服务。"""
        for name, registration in list(self._providers.items()):
            if belongs_to(registration.owner, module):
                self.unregister(name, owner=registration.owner)

    def get(self, name: str) -> Optional[CapabilityProvider]:
        entry = self._providers.get(name)
        return entry.provider if entry else None

    def names(self) -> List[str]:
        return list(self._providers)

    # ------------------------------------------------------------------
    # 优先级链
    # ------------------------------------------------------------------

    def chain(self, capability: str) -> List[str]:
        """指定能力的生效优先级链。

        配置显式给出非空链时严格按配置（可用于排除组件）；否则为默认链
        + 声明了该能力且未列入的已注册提供者（组件自动入链，即插即用）。
        """
        return self._override(capability) or self.default_chain(capability)

    def _override(self, capability: str) -> list[str]:
        configured = ConfigManager.get(self.config_key, {})
        if configured is None:
            return []
        if not isinstance(configured, dict):
            raise ValueError(f"{self.config_key} 必须是按能力索引的 JSON 对象")
        return provider_chain(configured.get(capability, []))

    def availability(self, capability: str) -> dict[str, Any]:
        """面向 AI 的能力矩阵行，省略详细配置并保留不可用原因。"""
        try:
            chain = self.chain(capability)
        except ValueError as exc:
            return {"chain": [], "available": False, "providers": [], "config_error": str(exc)}
        providers = []
        for name in chain:
            info: dict[str, Any] = {"name": name, "configured": False}
            impl = self.get(name)
            if impl is None or capability not in impl.capabilities:
                info["note"] = "提供者未注册" if impl is None else "不支持该能力"
            else:
                try:
                    info["configured"] = impl.is_configured(capability)
                except Exception:
                    info["note"] = "可用性检查失败"
            providers.append(info)
        return {"chain": chain, "available": any(p["configured"] for p in providers), "providers": providers}

    def default_chain(self, capability: str) -> List[str]:
        """返回自动模式下的提供者顺序，不读取显式覆盖。"""
        base = list(self._default_chain)
        for name, entry in self._providers.items():
            if name not in base and capability in entry.provider.capabilities:
                base.append(name)
        return base

    def status(self, capabilities: List[str]) -> Dict[str, Any]:
        """各提供者的能力配置状态 + 各能力生效链（面板展示与排障）。"""
        overrides: dict[str, list[str]] = {}
        config_errors: dict[str, str] = {}
        defaults = {cap: self.default_chain(cap) for cap in capabilities}
        for cap in capabilities:
            try:
                if chain := self._override(cap):
                    overrides[cap] = chain
            except ValueError as exc:
                config_errors[cap] = str(exc)
        providers: List[Dict[str, Any]] = []
        for name, registration in self._providers.items():
            provider = registration.provider
            caps: Dict[str, bool] = {}
            details: Dict[str, Any] = {}
            for cap in sorted(provider.capabilities):
                try:
                    caps[cap] = provider.is_configured(cap)
                except Exception:
                    caps[cap] = False
                try:
                    detail = provider.status_details(cap)
                except Exception:
                    detail = {}
                if detail:
                    details[cap] = detail
            providers.append({
                "name": name,
                "capabilities": sorted(provider.capabilities),
                "configured": caps,
                "details": details,
            })
        return {
            "providers": providers,
            "priority_key": self.config_key,
            "chains": {cap: [] if cap in config_errors else overrides.get(cap, defaults[cap]) for cap in capabilities},
            "overrides": overrides,
            "defaults": defaults,
            **({"config_errors": config_errors} if config_errors else {}),
        }

    # ------------------------------------------------------------------
    # 分发
    # ------------------------------------------------------------------

    async def run(
        self,
        capability: str,
        label: str,
        provider: str = "auto",
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """按优先级链执行能力调用，返回结果 dict（成功含 success=True，失败含 error）。"""
        explicit = bool(provider and provider != "auto")
        if explicit:
            impl = self.get(provider)
            if impl is None:
                return error_payload(
                    f"未知提供者: {provider}",
                    cause=ErrorCause.PARAM, retryable=False,
                    hint=f"可选: auto / {' / '.join(self._providers)}",
                )
            if capability not in impl.capabilities:
                supporters = [n for n, entry in self._providers.items() if capability in entry.provider.capabilities]
                return error_payload(
                    f"提供者 '{provider}' 不支持能力 '{capability}'",
                    cause=ErrorCause.PARAM, retryable=False,
                    hint=f"该能力可用提供者: {' / '.join(supporters) or '无'}；"
                         f"或改用 provider=auto 按优先级链自动路由",
                )
            chain = [provider]
        else:
            try:
                chain = self.chain(capability)
            except ValueError as exc:
                return error_payload(f"{capability} 的优先级配置无效：{exc}",
                                     cause=ErrorCause.CONFIG, retryable=False)

        chain_fallback = not explicit and self._allow_fallback(capability)
        errors: Dict[str, str] = {}
        provider_model_errors: dict[str, dict[str, str]] = {}
        skipped: Dict[str, str] = {}

        for name in chain:
            impl = self.get(name)
            if impl is None:
                skipped[name] = "提供者未注册"
                continue
            if capability not in impl.capabilities:
                skipped[name] = "不支持该能力"
                continue
            try:
                if not impl.is_configured(capability):
                    skipped[name] = "凭据/模型未配置"
                    continue
            except Exception:
                skipped[name] = "可用性检查失败"
                continue
            try:
                policy = self._provider_policy(capability, name) if self._provider_policy else ProviderPolicy()
            except ValueError as exc:
                return error_payload(f"{name} 的路由配置无效：{sanitize_text(str(exc))[:200]}",
                                     cause=ErrorCause.CONFIG, retryable=False, provider=name)
            allow_fallback = chain_fallback and policy.fallback
            try:
                async with asyncio.timeout(policy.timeout):
                    result = await impl.run(capability, **kwargs)
                if result.get("outcome") == "unknown":
                    return {**result, "success": False, "retryable": False, "provider": name, "capability": capability,
                            "error": sanitize_text(str(result.get("error") or "远端结果未知，请先核查原任务"))[:200]}
                if result.get("error") or result.get("success") is False:
                    detail = sanitize_text(str(result.get("error") or "提供者返回失败，但未说明原因"))[:200]
                    errors[name] = detail
                    if not allow_fallback:
                        return {**result, "success": False, "error": detail,
                                "provider": name, "capability": capability}
                    continue
                result["provider"] = name
                result["success"] = True
                if errors:
                    # 主链路失败后降级成功：附带失败原因，便于 AI 感知主链路健康状况
                    result["fallback_from"] = list(errors)
                    result["primary_error"] = "; ".join(
                        f"{k}: {v}" for k, v in errors.items()
                    )[:200]
                    if provider_model_errors:
                        result["provider_model_errors"] = provider_model_errors
                return result
            except MediaOutcomeUnknown as exc:
                return error_payload(
                    sanitize_text(str(exc)), cause=ErrorCause.NETWORK, retryable=False,
                    outcome="unknown", provider=name, capability=capability,
                    hint="请求可能已生成并计费，请先核查服务端结果，勿自动重新生成", **exc.references,
                )
            except (CapabilityNotSupported, ProviderUnavailable) as exc:
                skipped[name] = sanitize_text(str(exc))[:200]
                continue
            except NotImplementedError as exc:
                skipped[name] = f"协议不支持: {exc}"[:200]
                continue
            except Exception as exc:
                detail = sanitize_text(str(exc).strip() or type(exc).__name__)
                errors[name] = detail[:200]
                if isinstance(exc, ProviderChainError):
                    provider_model_errors[name] = {key: sanitize_text(value)[:200] for key, value in exc.model_errors.items()}
                log(f"{label} 提供者 '{name}' 调用失败: {detail}",
                    "WARNING", tag=self._log_tag)
                if not allow_fallback:
                    break

        if not errors and skipped:
            return error_payload(
                f"{label}不可用：优先级链 {chain} 上的提供者均未配置或不支持该能力",
                cause=ErrorCause.CONFIG, retryable=False,
                hint="请调整该能力的提供者优先级配置，或补齐对应凭据/模型配置",
                skipped=skipped,
            )
        # 失败回执兼容原有 errors[model] 查询，路由顺序只记录实际调用的提供者。
        diagnostics = {key: value for models in provider_model_errors.values() for key, value in models.items()} | errors
        cause, retryable, hint = classify_provider_errors(diagnostics)
        return error_payload(
            f"{label}失败：已尝试的提供者均调用失败",
            cause=cause, retryable=retryable, hint=hint,
            errors=diagnostics, skipped=skipped, provider_model_errors=provider_model_errors or None,
        )
