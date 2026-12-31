"""模型编辑输入的统一校验。只替换明确提交的字段，不清除未编辑的请求头或其他参数。

模型看到已验证的设置摘要，密钥和连接字段由独立的供应商操作管理。
不增加模型调用或消息 Token。校验不改变现有提示缓存。
"""

from __future__ import annotations

import json
import re
from typing import Annotated, Any, Dict, List, Literal, Optional

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError

from core.config import MASK_TOKEN

from .config import _RESERVED_REQUEST_PARAMS, LLMClientConfig, ModelType
from .providers.speed import Speed
from .providers.temperature import Temperature, TemperatureMode
from .reasoning import normalize_effort


def _validate_reasoning_effort(value: str) -> str:
    normalized = normalize_effort(value)
    if value.strip() and not normalized:
        raise ValueError(
            f"无效的 reasoning_effort: {value}（可选 off/minimal/low/medium/high/xhigh/max）"
        )
    return normalized


ReasoningEffort = Annotated[str, AfterValidator(_validate_reasoning_effort)]
VisionFormat = Literal["base64", "url", "both"]
ChatProtocolValue = Literal["chat_completions", "responses", "auto"]


def _validate_request_params(value: Dict[str, Any]) -> Dict[str, Any]:
    collisions = _RESERVED_REQUEST_PARAMS.intersection(value)
    if collisions:
        raise ValueError(f"request_params 不允许覆盖保留参数: {sorted(collisions)}")
    return value


def _validate_extra_headers(value: Dict[str, str]) -> Dict[str, str]:
    if not all(isinstance(k, str) and isinstance(v, str) for k, v in value.items()):
        raise ValueError("extra_headers 必须是字符串键值对对象")
    return value


RequestParams = Annotated[Dict[str, Any], AfterValidator(_validate_request_params)]
ExtraHeaders = Annotated[Dict[str, str], AfterValidator(_validate_extra_headers)]

# 允许通过显式传 null 清除配置、恢复"由模型默认决定"的可选采样参数
_CLEARABLE_PARAM_FIELDS = frozenset({"temperature", "top_p", "max_tokens", "media_protocol_override"})


class ModelPatch(BaseModel):
    """WebUI 和模型管理工具共用的局部修改，连接和模型 ID 走独立入口。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, hide_input_in_errors=True)
    enabled: Optional[bool] = None
    model: Optional[str] = None
    model_types: Optional[List[ModelType]] = None
    media_protocol_override: Optional[str] = None
    temperature: Temperature | None = None
    temperature_mode: TemperatureMode | None = None
    top_p: Optional[float] = Field(default=None, ge=0, le=1)
    max_tokens: Optional[int] = Field(default=None, ge=0)
    frequency_penalty: Optional[float] = Field(default=None, ge=-2, le=2)
    presence_penalty: Optional[float] = Field(default=None, ge=-2, le=2)
    timeout: Optional[float] = Field(default=None, gt=0)
    context_window: Optional[int] = Field(default=None, ge=0)
    supports_vision: Optional[bool] = None
    supports_video: Optional[bool] = None
    supports_tools: Optional[bool] = None
    supports_forced_tool_choice: Optional[bool] = None
    vision_format: Optional[VisionFormat] = None
    supports_reasoning: Optional[bool] = None
    reasoning_effort: Optional[ReasoningEffort] = None
    reply_reasoning_auto: bool | None = None
    reply_speed: Speed | None = None
    speed_fallback: bool | None = Field(default=None, strict=True)
    speed_modes: list[str] | None = Field(default=None, max_length=2)
    reply_reasoning_auto_rounds: int | None = Field(default=None, strict=True, ge=1)
    thinking: Optional[Dict[str, Any]] = None
    chat_protocol: Optional[ChatProtocolValue] = None
    cache_system_prompt: bool | None = None
    builtin_tools: Optional[List[Any]] = None
    request_params: Optional[RequestParams] = None
    extra_body: Optional[Dict[str, Any]] = None
    extra_params: Optional[Dict[str, Any]] = None
    extra_headers: Optional[ExtraHeaders] = None


def normalize_model_params(req: BaseModel, *, create: bool = False) -> dict[str, Any]:
    """可清空字段保留显式 null。兼容旧版 extra_params，其他对象互不覆盖。"""
    params = {
        key: value for key, value in req.model_dump(mode="json", exclude_unset=True).items()
        if value is not None or key in _CLEARABLE_PARAM_FIELDS
    }
    if create or {"extra_body", "extra_params"} & params.keys():
        params["extra_body"] = {**params.pop("extra_params", {}), **params.get("extra_body", {})}
        params["extra_params"] = {}
    if create:
        params.setdefault("request_params", {})
        params.setdefault("extra_headers", {})
    return params


def editable_settings(cfg: LLMClientConfig) -> dict[str, Any]:
    """模型工具可查的公开设置。自定义请求头仅列出名称，其他对象递归隐藏凭据字段。"""
    sensitive = re.compile(r"secret|password|api[_.-]?key|authorization|cookie|(?:^|[_.-])token$", re.I)

    def public(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: MASK_TOKEN if sensitive.search(k) else public(v) for k, v in value.items()}
        if isinstance(value, list):
            return [public(v) for v in value]
        return value

    return {key: ({k: MASK_TOKEN for k in cfg.extra_headers} if key == "extra_headers" else public(getattr(cfg, key)))
            for key in ModelPatch.model_fields if key != "extra_params"}


def validated_changes(changes: dict[str, Any]) -> dict[str, Any]:
    """工具与页面共用字段取值、空值和落盘规则。校验失败时不回显输入值。"""
    try:
        payload = json.dumps(changes, allow_nan=False)
        params = normalize_model_params(ModelPatch.model_validate(changes))
    except ValidationError as exc:
        fields = sorted({str(issue["loc"][0]) for issue in exc.errors() if issue["loc"]})
        raise ValueError(f"模型参数无效，请检查字段 {fields} 及其取值") from None
    if not params or changes.keys() - params.keys() - {"extra_params"}:
        raise ValueError("请提供可修改的字段，只有采样参数、输出预算和媒体协议允许使用 null")
    if "model" in params and not params["model"].strip():
        raise ValueError("模型名不能为空")
    if json.dumps(MASK_TOKEN) in payload:
        raise ValueError("不能回写掩码，请省略未修改的字段或填写完整新值")
    return params
