"""判断服务的连通检查与显式文本、图片、定位推理自检。"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Dict

from agent.judgment.engine import get_judgment_engine, load_config
from agent.judgment.health import judgment_health
from agent.judgment.latency import slow_threshold_ms
from agent.judgment.probes import ProbeCase, probe_sample
from agent.judgment.types import JudgmentError
from core.config import get_config_float
from core.sanitizer import sanitize_text
from core.tool_errors import ErrorCause


async def check_connection(model_id: str = "") -> dict[str, Any]:
    """检查指定或首选服务是否可达，不发送密钥、会话内容或推理问题。"""
    started = time.monotonic()
    result: dict[str, Any] = {"kind": "connectivity", "slow": False, "slow_after_ms": 0, "gate_budget_ms": 0}
    try:
        cfg = load_config(model_id) if model_id else load_config()
        if not cfg.native_configured:
            raise JudgmentError("未选择判断服务", cause=ErrorCause.CONFIG, retryable=False)
        result.update(model=cfg.model, model_id=cfg.model_id)
        await judgment_health.check_connectivity(cfg)
        result["ok"] = True
    except JudgmentError as exc:
        result.update(ok=False, error=sanitize_text(str(exc)), cause=exc.cause.value, retryable=exc.retryable)
    result["latency_ms"] = max(0, round((time.monotonic() - started) * 1000))
    return result


async def test_inference(model_id: str = "", case: ProbeCase = "text") -> Dict[str, Any]:
    """测试当前通道与端到端延迟；已配置原生通道时不以回退成功掩盖故障。"""
    try:
        cfg = load_config(model_id) if model_id else load_config()
    except JudgmentError as exc:
        return {"ok": False, "error": sanitize_text(str(exc)), "cause": exc.cause.value,
                "retryable": False, "source": "unavailable", "latency_ms": 0,
                "slow": False, "slow_after_ms": 0, "gate_budget_ms": 0}
    budget = max(0.1, min(cfg.timeout, get_config_float("judgment_gate_timeout", 5.0)))
    slow_after_ms = slow_threshold_ms()
    started = time.monotonic()
    try:
        async with asyncio.timeout(cfg.timeout):
            sample = probe_sample(case)
            report = await get_judgment_engine().judge(
                sample.state, sample.questions, images=list(sample.images), native_only=cfg.native_configured or bool(sample.images),
                probe=True,
                model_id=cfg.model_id or model_id,
            )
    except (JudgmentError, TimeoutError) as exc:
        if isinstance(exc, TimeoutError):
            judgment_health.failure(cfg, JudgmentError("判断服务请求超时", cause=ErrorCause.TIMEOUT, retryable=True), time.monotonic() - started)
        result: Dict[str, Any] = {
            "ok": False,
            "error": sanitize_text(str(exc)) or "判断请求超过等待预算",
            "cause": exc.cause.value if isinstance(exc, JudgmentError) else "timeout",
            "retryable": exc.retryable if isinstance(exc, JudgmentError) else True,
        }
    else:
        error = sample.error(report)
        result = {**report.model_dump(mode="json"), "ok": not error}
        if error:
            result.update(error=error, cause=ErrorCause.INTERNAL.value, retryable=False)
    elapsed = max(0, round((time.monotonic() - started) * 1000))
    result.setdefault("source", cfg.channel)
    result.update(kind="inference", case=case, latency_ms=elapsed, slow=cfg.native_configured and elapsed >= slow_after_ms,
                  slow_after_ms=slow_after_ms, gate_budget_ms=round(budget * 1000))
    return result
