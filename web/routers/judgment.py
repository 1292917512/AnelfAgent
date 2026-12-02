"""判断服务商与模型管理、通道状态和连接测试。"""
from __future__ import annotations

from typing import Any, Dict

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, JsonValue

from core.sanitizer import sanitize_text
from core.tool_errors import ErrorCause
from services.judgment import JudgmentError, ProbeCase, judgment_service

router = APIRouter(prefix="/judgment", tags=["judgment"])


class ModelSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model_id: str = ""


class ModelPriority(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model_ids: list[str] = Field(max_length=65)


class ModelTest(ModelSelection):
    inference: bool = False
    case: ProbeCase = "text"


class JudgmentEvaluation(ModelSelection):
    model_id: str = Field(min_length=1)
    state: str | dict[str, JsonValue] | list[JsonValue] = ""
    questions: dict[str, dict[str, JsonValue]] = Field(min_length=1)
    images: list[str] = Field(default_factory=list)


@router.post("/evaluate")
async def evaluate_judgment(body: JudgmentEvaluation) -> dict[str, Any]:
    try:
        return await judgment_service.evaluate(body.model_id, body.state, body.questions, body.images)
    except JudgmentError as exc:
        status = {ErrorCause.PARAM: 422, ErrorCause.CONFIG: 400, ErrorCause.STATE: 409,
                  ErrorCause.TIMEOUT: 504}.get(exc.cause, 502)
        raise HTTPException(status, sanitize_text(str(exc))) from exc


@router.get("/providers")
async def list_judgment_providers() -> Dict[str, Any]:
    try:
        return judgment_service.catalog()
    except (ValueError, OSError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.put("/providers/{provider_id}")
async def save_judgment_provider(provider_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
    try:
        return judgment_service.update("save_provider", provider_id, body)
    except (ValueError, OSError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.delete("/providers/{provider_id}")
async def delete_judgment_provider(provider_id: str) -> Dict[str, Any]:
    try:
        return judgment_service.update("delete_provider", provider_id)
    except (ValueError, OSError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.put("/default")
async def set_judgment_default(body: ModelSelection) -> Dict[str, Any]:
    try:
        return judgment_service.update("set_default", body.model_id)
    except (ValueError, OSError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.put("/models/{model_id}")
async def save_judgment_model(model_id: str, body: Dict[str, Any]) -> Dict[str, Any]:
    try:
        return judgment_service.update("save_model", model_id, body)
    except (ValueError, OSError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.put("/priority")
async def set_judgment_priority(body: ModelPriority) -> Dict[str, Any]:
    try:
        return judgment_service.update("set_priority", "", {"model_ids": body.model_ids})
    except (ValueError, OSError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.delete("/models/{model_id}")
async def delete_judgment_model(model_id: str) -> Dict[str, Any]:
    try:
        return judgment_service.update("delete_model", model_id)
    except (ValueError, OSError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/status")
async def get_judgment_status() -> Dict[str, Any]:
    """判断通道状态（启用态 / 当前通道 / 密钥已配与否 / 回退配置）。"""
    return judgment_service.status()


@router.post("/test")
async def test_judgment(body: ModelTest | None = None) -> Dict[str, Any]:
    """默认检查连通性，inference=true 时执行所选推理自检。"""
    try:
        selection = body or ModelTest()
        return await judgment_service.test(selection.model_id, inference=selection.inference, case=selection.case)
    except (ValueError, OSError) as exc:
        raise HTTPException(400, str(exc)) from exc
