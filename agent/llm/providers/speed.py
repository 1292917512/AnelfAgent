"""按模型声明回复速度，供应商适配器负责线上字段与回执。

模型看到相同的消息和工具，仅改变服务等级参数。
Token 不增加，供应商可能提高额度或积分消耗。只在明确拒绝速度参数时允许一次标准重试。
缓存键和提示前缀不变。选择绑定本次回复的连接和模型，不传给其他候选。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Literal

from agent.llm.url_utils import split_endpoint_suffix

if TYPE_CHECKING:
    from agent.llm.config import LLMClientConfig

Speed = Literal["standard", "fast", "ultrafast"]
BOOSTS = ("fast", "ultrafast")
SPEED_FIELDS = frozenset({"reply_speed", "speed_fallback", "speed_modes"})


@dataclass(frozen=True, slots=True)
class SpeedAdapter:
    """只接受注册表声明的上行字段及取值，模型设置只能选用已声明的档位。"""

    parameter: str
    values: dict[str, str]
    models: dict[str, tuple[str, ...]]
    returned: dict[str, str]
    rejection_codes: frozenset[str]
    model_key: Callable[[str], str] = str

    def modes(self, model: str) -> tuple[str, ...]:
        return self.models.get(self.model_key(model), ())

    def rejects(self, exc: Exception) -> bool:
        """仅消费服务端结构化参数拒绝，不从自由文本推断能否重发。"""
        status = getattr(exc, "status", None) or getattr(exc, "status_code", None)
        if status not in (400, 422):
            return False
        body = getattr(exc, "body", None)
        if not isinstance(body, dict):
            response = getattr(exc, "response", None)
            try:
                body = response.json() if response is not None else {}
            except (ValueError, AttributeError, RuntimeError):
                return False
        error = body.get("error", body) if isinstance(body, dict) else {}
        if not isinstance(error, dict):
            return False
        param = error.get("param") or getattr(exc, "param", None)
        code = error.get("code") or getattr(exc, "code", None)
        return param == self.parameter and isinstance(code, str) and code in self.rejection_codes


@dataclass(frozen=True, slots=True)
class SpeedCapabilities:
    adapter: SpeedAdapter | None = None
    levels: tuple[str, ...] = ()
    configurable: tuple[str, ...] = ()
    manual: bool = False

    def fields(self, cfg: LLMClientConfig) -> dict[str, Any]:
        if not self.adapter:
            return {}
        return {
            "speed_levels": list(self.levels),
            "speed_configurable": list(self.configurable),
            "speed_manual": self.manual,
            "reply_speed": cfg.reply_speed if cfg.reply_speed in self.levels else "standard",
            "speed_fallback": cfg.speed_fallback,
        }


def capabilities(cfg: LLMClientConfig) -> SpeedCapabilities:
    from .catalog import CATALOG

    provider = CATALOG.get(cfg.api_type)
    if not provider or not provider.speed or "chat" not in cfg.model_types:
        return SpeedCapabilities()
    adapter = provider.speed
    if any(adapter.parameter in params for params in (cfg.request_params, cfg.extra_body, cfg.extra_params)):
        return SpeedCapabilities(adapter, manual=True)
    endpoint, shape = split_endpoint_suffix(cfg.base_url)
    if shape and shape not in ("chat_completions", "responses"):
        return SpeedCapabilities()
    endpoint = endpoint or provider.endpoint
    if provider.account or endpoint == provider.endpoint:
        modes = adapter.modes(cfg.model)
        if provider.account and provider.account.speed_lookup:
            discovered = provider.account.speed_lookup(cfg.connection_id, cfg.model)
            if discovered is not None:
                modes = tuple(k for k in (modes or tuple(adapter.values)) if k in discovered)
                adapter = replace(adapter, values=discovered)
        return SpeedCapabilities(adapter, modes) if modes else SpeedCapabilities()
    configurable = tuple(adapter.values)
    return SpeedCapabilities(adapter, tuple(k for k in configurable if k in cfg.speed_modes), configurable)


def validate_speed(cfg: LLMClientConfig, previous: LLMClientConfig | None = None) -> None:
    choices = capabilities(cfg)
    if cfg.speed_modes and (previous is None or cfg.speed_modes != previous.speed_modes):
        if not set(cfg.speed_modes) <= set(choices.configurable):
            raise ValueError("当前端点不允许手动指定这些速度档位")
    if cfg.reply_speed != "standard" and cfg.reply_speed not in choices.levels:
        if previous is None or cfg.reply_speed != previous.reply_speed:
            raise ValueError("当前模型未声明该速度，或已手动设置服务等级")
    if cfg.speed_fallback and not choices.levels and not (previous and previous.speed_fallback):
        raise ValueError("仅支持加速的模型可启用标准重试")


@dataclass(frozen=True, slots=True)
class SpeedChoice:
    """在聊天轮次开始时冻结目标。普通 SDK、后台和回退调用不继承聊天加速。"""

    target: str = field(repr=False)
    level: str

    @staticmethod
    def target_for(cfg: LLMClientConfig) -> str:
        from agent.llm.reasoning import endpoint_key

        return endpoint_key(cfg, cfg.resolved_chat_protocol)

    @classmethod
    def for_reply(cls, cfg: LLMClientConfig, preference: str | None) -> SpeedChoice | None:
        level = preference or cfg.reply_speed
        if level == "standard" or level not in capabilities(cfg).levels:
            return None
        return cls(cls.target_for(cfg), level)


@dataclass(slots=True)
class SpeedRun:
    """一次出站调用的独立状态。无回执时只标明请求的速度，不能推定已获得加速。"""

    adapter: SpeedAdapter
    choice: SpeedChoice
    retry_standard: bool
    actual: str = ""
    downgraded: bool = False
    started: bool = False

    @classmethod
    def bind(cls, cfg: LLMClientConfig, options: dict[str, Any] | None) -> SpeedRun | None:
        choice = (options or {}).get("_reply_speed")
        if not isinstance(choice, SpeedChoice) or choice.target != choice.target_for(cfg):
            return None
        caps = capabilities(cfg)
        if caps.adapter is None or choice.level not in caps.levels:
            return None
        return cls(caps.adapter, choice, cfg.speed_fallback)

    def apply(self, request: dict[str, Any]) -> None:
        from . import ProviderError

        field = self.adapter.parameter
        if field in request or field in (request.get("extra_body") or {}):
            raise ProviderError("请求中已有服务等级，请勿重复设置", category="param_error")
        if not self.downgraded:
            request[field] = self.adapter.values[self.choice.level]

    def observe(self, payload: Any) -> None:
        field = self.adapter.parameter
        value = payload.get(field) if isinstance(payload, dict) else getattr(payload, field, None)
        if isinstance(value, str) and value in self.adapter.returned:
            self.actual = self.adapter.returned[value]

    def retry(self, exc: Exception, cfg: LLMClientConfig) -> bool:
        from . import ProviderError

        if not self.adapter.rejects(exc):
            return False
        if (self.retry_standard and cfg.speed_fallback and not self.started and not self.downgraded
                and cfg.active and self.choice.target == self.choice.target_for(cfg)):
            self.downgraded = True
            self.actual = ""
            return True
        raise ProviderError("供应商拒绝加速，请切换为标准速度或检查套餐权限", category="param_error") from None

    def fields(self) -> dict[str, Any]:
        return {"requested_speed": self.choice.level, "actual_speed": self.actual,
                "speed_downgraded": self.downgraded}
