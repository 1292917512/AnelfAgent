"""判断引擎 — System One 服务与普通模型回退的统一编排。

模型看到：所选原生服务接收状态、问题与共享图片，回退保留原输入能力。
Token：复用原生批量评判；失败或调用方明确判定答案不足时，共用原预算回退普通模型。
缓存：配置逐次现读，仅影响判断请求，不改变主模型上下文或缓存前缀。
"""
from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass, replace
from typing import Dict, Optional

from agent.judgment.bridge import judge_via_llm
from agent.judgment.catalog import load_catalog, select_model
from agent.judgment.client import SystemOneClient
from agent.judgment.health import judgment_health
from agent.judgment.protocol import JudgmentRequest
from agent.judgment.types import (
    IncompatibleRequest,
    JsonValue,
    JudgmentError,
    JudgmentProtocol,
    JudgmentReport,
    JudgmentSource,
    Question,
)
from core.config import get_config, get_config_bool, get_config_float
from core.log import log
from core.sanitizer import sanitize_text
from core.tool_errors import ErrorCause


@dataclass(frozen=True)
class JudgmentConfig:
    """判断配置快照（每次调用现读，热更即时生效）。"""

    enabled: bool
    api_key: str
    base_url: str
    model: str
    timeout: float
    fallback_enabled: bool
    fallback_model: str
    fallback_effort: str
    model_id: str = ""
    provider_id: str = ""
    fallback_models: tuple[str, ...] = ()
    use_proxy: bool = False
    protocol: JudgmentProtocol = "typesafe"
    supports_vision: bool = False
    supports_box: bool = False
    in_priority: bool = False

    @property
    def target(self) -> str:
        """稳定的服务商与模型目录标识，日志不记录密钥、地址或问题正文。"""
        identity = f"{self.provider_id or self.protocol}/{self.model_id or self.model}"
        return f"{identity} ({self.model})" if self.model_id and self.model_id != self.model else identity

    @property
    def native_configured(self) -> bool:
        """已选择服务连接，不以是否需要认证决定通道可用性。"""
        return bool(self.base_url)

    @property
    def channel(self) -> str:
        """当前生效通道标识（disabled / typesafe / llm_fallback）。"""
        if not self.enabled:
            return "disabled"
        if self.native_configured:
            return JudgmentSource.TYPESAFE.value
        if self.fallback_enabled:
            return JudgmentSource.LLM_FALLBACK.value
        return "unavailable"


def load_config(model_id: str = "", *, exclude: Collection[str] = ()) -> JudgmentConfig:
    """点名调用只绑定指定模型，自动请求从当前顺序选尚未尝试的首项。"""
    try:
        catalog = load_catalog()
        order = (model_id,) if model_id else tuple(mid for mid in catalog.priority if mid not in exclude)
        selected = select_model(order[0], catalog=catalog) if order else None
    except (ValueError, OSError) as exc:
        raise JudgmentError(str(exc), cause=ErrorCause.CONFIG, retryable=False) from exc
    mid, pid, provider, model = selected if selected else ("", "", None, None)
    return JudgmentConfig(
        enabled=get_config_bool("judgment_enabled", True),
        api_key=provider.api_key if provider else "",
        base_url=provider.base_url if provider else "",
        use_proxy=provider.use_proxy if provider else False,
        protocol=provider.protocol if provider else "typesafe",
        supports_vision=bool(model and model.supports_vision),
        supports_box=bool(model and model.supports_box),
        model=model.model if model else "",
        timeout=get_config_float("judgment_timeout", 30.0),
        fallback_enabled=get_config_bool("judgment_fallback_enabled", True),
        fallback_model=str(get_config("judgment_fallback_model", "") or "").strip(),
        fallback_effort=str(get_config("judgment_fallback_effort", "low") or "").strip(),
        model_id=mid, provider_id=pid,
        fallback_models=order[1:], in_priority=mid in catalog.priority,
    )


class JudgmentEngine:
    """在总等待预算内按优先级选择原生服务，普通模型回退独立受开关控制。"""

    async def judge(
        self,
        state: JsonValue,
        questions: Dict[str, Question],
        *,
        native_only: bool = False,
        timeout: float | None = None,
        model_id: str = "",
        probe: bool = False,
        images: list[str] | None = None,
        accept_native: Callable[[JudgmentReport], bool] | None = None,
        fallback_purpose: str = "judgment",
    ) -> JudgmentReport:
        """批量评判。调用方可声明哪些答案足以决策，未满足时仅允许按原策略转普通模型。

        业务上的不确定不影响服务健康，也不轮询其他原生模型。默认接受部分有效的报告。
        """
        cfg = load_config(model_id) if model_id else load_config()
        if timeout is not None:
            cfg = replace(cfg, timeout=min(cfg.timeout, timeout))
        if not cfg.enabled:
            raise JudgmentError(
                "判断能力已停用（judgment_enabled=false）",
                cause=ErrorCause.STATE,
                retryable=False,
            )
        if images is not None and not isinstance(images, list):
            raise JudgmentError("images 需要有序图片数组", cause=ErrorCause.PARAM, retryable=False)
        request = JudgmentRequest(state, questions, tuple(images or ()))
        can_fallback = cfg.fallback_enabled and not (native_only or model_id or request.images)

        deadline = time.monotonic() + cfg.timeout
        last_error: JudgmentError | None = None
        mismatch: JudgmentError | None = None
        tried: set[str] = set()
        failures: list[str] = []
        while cfg.native_configured:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            attempt = replace(cfg, timeout=min(cfg.timeout, remaining))
            exhausted = False
            try:
                request.require_support(attempt.protocol, vision=attempt.supports_vision, box=attempt.supports_box)
                judgment_health.begin(attempt, probe=probe)
                started = time.monotonic()
                try:
                    async with asyncio.timeout(attempt.timeout):
                        report = await self._judge_native(attempt, request)
                except TimeoutError as exc:
                    exhausted = True
                    error = JudgmentError("判断服务请求超时", cause=ErrorCause.TIMEOUT, retryable=True)
                    judgment_health.failure(attempt, error, time.monotonic() - started)
                    raise error from exc
                except JudgmentError as exc:
                    judgment_health.failure(attempt, exc, time.monotonic() - started)
                    raise
                except asyncio.CancelledError:
                    judgment_health.cancel(attempt)
                    raise
                except Exception:
                    judgment_health.cancel(attempt)
                    raise
                judgment_health.success(attempt, time.monotonic() - started)
            except JudgmentError as exc:
                if isinstance(exc, IncompatibleRequest):
                    mismatch = exc
                elif exhausted or exc.cause in {ErrorCause.PARAM, ErrorCause.PERMISSION, ErrorCause.NOT_FOUND}:
                    raise
                elif exc.cause != ErrorCause.STATE or last_error is None:
                    # 冷却跳过不能覆盖前面实际发生的服务错误。
                    last_error = exc
                failures.append(f"{attempt.target} {sanitize_text(str(exc))[:120]}")
                if model_id or not cfg.fallback_models:
                    break
                # 切换可能发生在网络等待期间，下一次出站前重新选择，已移除的候选不再请求。
                tried.add(cfg.model_id)
                cfg = load_config(exclude=tried)
                if not cfg.enabled:
                    raise JudgmentError("判断能力已停用", cause=ErrorCause.STATE, retryable=False) from exc
                can_fallback = cfg.fallback_enabled and not (native_only or request.images)
                continue

            if failures:
                log("判断候选切换 " + " → ".join([*failures, attempt.target]), "DEBUG", tag="判断")
                failures.clear()
            if not can_fallback or accept_native is None or accept_native(report):
                return report
            log(f"原生判断不足以决策，转普通模型复核 用途={fallback_purpose}", "DEBUG", tag="判断")
            last_error = None
            break

        if failures:
            # 仅新的服务故障告警。能力不匹配、已知冷却和检查中都没有产生新的失败请求。
            level = "WARNING" if last_error and last_error.cause != ErrorCause.STATE else "DEBUG"
            action = "转普通模型" if can_fallback else "未使用普通模型"
            log(f"判断候选 {action} [{fallback_purpose}] " + " → ".join(failures), level, tag="判断")
        if not can_fallback:
            raise last_error or mismatch or JudgmentError(
                "没有可处理此请求的原生判断模型",
                cause=ErrorCause.CONFIG, retryable=False,
            )
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise last_error or JudgmentError("判断等待预算已耗尽", cause=ErrorCause.TIMEOUT, retryable=True)

        return await self._judge_fallback(replace(cfg, timeout=remaining), state, questions, purpose=fallback_purpose)

    async def _judge_native(
        self, cfg: JudgmentConfig, request: JudgmentRequest,
    ) -> JudgmentReport:
        client = SystemOneClient(
            base_url=cfg.base_url, api_key=cfg.api_key, timeout=cfg.timeout, use_proxy=cfg.use_proxy, protocol=cfg.protocol,
        )
        started = time.monotonic()
        answers, missing, model, usage = await client.evaluate(request, model=cfg.model)
        log(
            f"判断完成 [{cfg.target}] 返回模型={model or cfg.model} {len(answers)}/{len(request.questions)} 题 "
            f"{time.monotonic() - started:.2f}s",
            "DEBUG", tag="判断",
        )
        return JudgmentReport(
            answers=answers, missing=missing, source=JudgmentSource.TYPESAFE, model=model or cfg.model, usage=usage,
            model_id=cfg.model_id, provider_id=cfg.provider_id, protocol=cfg.protocol,
        )

    async def _judge_fallback(
        self, cfg: JudgmentConfig, state: JsonValue, questions: Dict[str, Question], *, purpose: str,
    ) -> JudgmentReport:
        started = time.monotonic()
        answers, missing, model, usage = await judge_via_llm(
            state=state,
            questions=questions,
            model_id=cfg.fallback_model,
            effort=cfg.fallback_effort,
            timeout=cfg.timeout,
            purpose=purpose,
        )
        log(
            f"判断完成 [llm_fallback/{model or 'default'}] {len(answers)} 题"
            f"{'（缺失: ' + ','.join(missing) + '）' if missing else ''} "
            f"{time.monotonic() - started:.2f}s",
            "DEBUG", tag="判断",
        )
        return JudgmentReport(
            answers=answers,
            source=JudgmentSource.LLM_FALLBACK,
            model=model,
            usage=usage,
            missing=missing,
        )


_engine: Optional[JudgmentEngine] = None


def get_judgment_engine() -> JudgmentEngine:
    """进程级单例（引擎无内部状态，配置调用时现读）。"""
    global _engine
    if _engine is None:
        _engine = JudgmentEngine()
    return _engine
