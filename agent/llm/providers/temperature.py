"""按实际连接解析采样温度的可用性和取值范围。

模型看到：仅显式选择且端点可用时收到 temperature，未设置时省略。
Token 影响：无额外提示或探测调用。端点拒绝参数时复用已有的去参重试。
缓存影响：能力和临时值仅参与请求参数装配，不改写历史或提示前缀。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import Field

from .catalog import CATALOG

if TYPE_CHECKING:
    from agent.llm.config import LLMClientConfig

Temperature = Annotated[float, Field(strict=True, ge=0, le=2, allow_inf_nan=False)]
TemperatureMode = Literal["auto", "adjustable", "disabled"]
TEMPERATURE_FIELDS = frozenset({"temperature", "temperature_mode"})
_DASHSCOPE = frozenset({
    "dashscope.aliyuncs.com", "dashscope-intl.aliyuncs.com", "dashscope-us.aliyuncs.com",
    "token-plan.cn-beijing.maas.aliyuncs.com", "coding.dashscope.aliyuncs.com",
})
_MINIMAX = frozenset({"api.minimaxi.com", "api.minimax.cn", "api.minimax.io", "api-us.minimax.io"})


@dataclass(frozen=True, slots=True)
class TemperatureCapability:
    state: Literal["adjustable", "unknown", "fixed", "unavailable", "manual", "rejected", "disabled"]
    configurable: bool = False
    thinking_min: float = 0
    exclusive_max: bool = False
    fixed: float | None = None

    def fields(self) -> dict[str, Any]:
        return {"temperature_capability": {
            "state": self.state, "configurable": self.configurable,
            "thinking_min": self.thinking_min, "exclusive_max": self.exclusive_max, "fixed": self.fixed,
        }}

    def accepts(self, value: float | None) -> bool:
        """会话与用途仅允许已确认可调、且符合实际端点范围的温度。"""
        return (self.state == "adjustable" and value is not None and 0 <= value <= 2
                and not (self.exclusive_max and value == 2))

    def resolve(self, value: float | None, *, thinking: bool) -> float | None:
        """保留自定义接口的显式传值，并遵循当前思考模式的下限。"""
        if value is None or self.state not in ("adjustable", "unknown", "manual"):
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 2:
            raise ValueError("temperature 必须在 0~2 之间")
        if self.exclusive_max and value == 2:
            return None
        return max(value, self.thinking_min) if thinking else value


def capability(cfg: LLMClientConfig, *, rejected: bool = False) -> TemperatureCapability:
    """只为已知官方模型自动开放工作台。自定义端点由用户声明，旧配置仍可显式传值。"""
    provider = CATALOG[cfg.api_type]
    if provider.account or "chat" not in cfg.model_types:
        return TemperatureCapability("unavailable")
    try:
        host = urlsplit(cfg.base_url or provider.endpoint).hostname
    except ValueError:
        host = None
    model = cfg.model.lower().removeprefix("openai/").removeprefix("dashscope/")
    dashscope = host in _DASHSCOPE
    if ((host in _MINIMAX and model.startswith("minimax-"))
            or (dashscope and model in {"minimax/minimax-m4", "minimax/minimax-m3.1-flash", "minimax/minimax-m3"})):
        return TemperatureCapability("fixed", fixed=1)
    if rejected:
        return TemperatureCapability("rejected")
    if cfg.temperature_mode == "disabled":
        return TemperatureCapability("disabled", configurable=True)
    manual = any("temperature" in obj for obj in (cfg.request_params, cfg.extra_params, cfg.extra_body))
    if dashscope and model.startswith(("qwen3.7-", "qwen3.8-")):
        lower = 0.6 if model in {"qwen3.8-flash", "qwen3.8-max"} else 0
        return TemperatureCapability("manual" if manual else "adjustable", thinking_min=lower, exclusive_max=True)
    if manual:
        return TemperatureCapability("manual")
    if cfg.temperature_mode == "adjustable":
        return TemperatureCapability("adjustable", configurable=True)
    return TemperatureCapability("unknown", configurable=True)


def resolve_temperature(
    cfg: LLMClientConfig, caps: TemperatureCapability, *, effort: str | None,
    requested: float | None = None, purpose: float | None = None,
) -> float | None:
    """高级 JSON 仍拥有最高优先级。自动用途选择仅投递到明确支持的目标。"""
    value = requested
    if value is None and caps.accepts(purpose):
        value = purpose
    if value is None:
        value = cfg.temperature
    thinking = effort != "off"
    for params in (cfg.request_params, cfg.extra_params, cfg.extra_body):
        value = params.get("temperature", value)
        if "enable_thinking" in params:
            thinking = params["enable_thinking"] is not False
        if "reasoning_effort" in params:
            thinking = params["reasoning_effort"] not in ("none", "off")
    return caps.resolve(value, thinking=thinking)


def validate_temperature(cfg: LLMClientConfig, previous: LLMClientConfig | None) -> None:
    caps = capability(cfg)
    if (cfg.temperature_mode == "adjustable" and not caps.configurable
            and (not previous or previous.temperature_mode != cfg.temperature_mode)):
        raise ValueError("当前连接不允许手动声明温度可调")
    if cfg.temperature is None or (previous and previous.temperature == cfg.temperature):
        return
    if caps.state not in ("adjustable", "unknown"):
        raise ValueError("该模型不接受温度设置，或高级请求参数已指定温度")
    if caps.exclusive_max and cfg.temperature == 2:
        raise ValueError("该模型要求温度小于 2")
