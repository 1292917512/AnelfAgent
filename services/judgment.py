"""判断能力管理门面；连接目录与诊断由 agent.judgment 统一提供。"""
from __future__ import annotations

from typing import Any

from agent.judgment.catalog import CatalogAction, public_catalog, update_catalog
from agent.judgment.diagnostics import check_connection, test_inference
from agent.judgment.engine import get_judgment_engine, load_config
from agent.judgment.health import judgment_health
from agent.judgment.probes import ProbeCase as ProbeCase
from agent.judgment.types import JsonValue, JudgmentError, parse_questions
from core.sanitizer import sanitize_text
from core.tool_errors import ErrorCause


class JudgmentService:
    """供 Web 调用的模型目录、状态与测试接口。"""

    @staticmethod
    def status() -> dict[str, Any]:
        try:
            cfg = load_config()
        except JudgmentError as exc:
            return {"enabled": False, "channel": "unavailable", "error": sanitize_text(str(exc))}
        return {
            "enabled": cfg.enabled, "channel": cfg.channel,
            "api_key_configured": bool(cfg.api_key), "base_url": cfg.base_url,
            "use_proxy": cfg.use_proxy,
            "protocol": cfg.protocol, "supports_vision": cfg.supports_vision, "supports_box": cfg.supports_box,
            "model": cfg.model, "model_id": cfg.model_id, "provider_id": cfg.provider_id,
            "timeout": cfg.timeout, "fallback_enabled": cfg.fallback_enabled,
            "fallback_model": cfg.fallback_model, "fallback_effort": cfg.fallback_effort,
        }

    @staticmethod
    def catalog() -> dict[str, Any]:
        return {**public_catalog(), "health": judgment_health.snapshot()}

    @staticmethod
    def update(action: CatalogAction, identifier: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        return update_catalog(action, identifier, data)

    @staticmethod
    async def test(model_id: str = "", *, inference: bool = False, case: ProbeCase = "text") -> dict[str, Any]:
        return await test_inference(model_id, case) if inference else await check_connection(model_id)

    @staticmethod
    async def evaluate(model_id: str, state: JsonValue, questions: dict[str, Any], images: list[str]) -> dict[str, Any]:
        """将浏览器上传的图片和问题提交给所选原生模型，返回实际来源和逐题结果。"""
        if not model_id.strip() or any(not src.startswith("data:image/") for src in images):
            raise JudgmentError("请选择模型，图片须作为 Data URL 上传", cause=ErrorCause.PARAM, retryable=False)
        report = await get_judgment_engine().judge(state, parse_questions(questions), model_id=model_id,
                                                   images=images, native_only=True)
        return report.model_dump(mode="json")


judgment_service = JudgmentService()
