"""用途、费用与自动切换策略。空策略保留现有优先级与按能力回退开关。

模型看到选中客户端实际支持的档位，无法识别的档位继承该模型的默认值。
Token 消耗由实际候选决定，禁止的候选不会收到请求。
缓存按目的客户端使用，规则及费用信息不进入提示词。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, ValidationError, field_validator

from agent.llm.providers import ProviderError
from agent.llm.providers.catalog import CATALOG
from agent.llm.providers.temperature import Temperature
from agent.llm.reasoning import CANONICAL_EFFORTS
from core.activity import current_activity_owner

if TYPE_CHECKING:
    from agent.llm.config import LLMClientConfig


@dataclass(frozen=True, slots=True)
class Purpose:
    """用途的静态约束供调用层、候选筛选和配置界面共用。"""

    background: bool = True
    requires_tools: bool = False
    # 路由许可和时延要求不同。判断、守卫和压缩等同步依赖不能排在维护请求之后。
    maintenance: bool = False


PURPOSES = {
    "reply": Purpose(background=False, requires_tools=True),
    "sdk": Purpose(background=False),
    "task": Purpose(),
    "delegation": Purpose(),
    "heartbeat": Purpose(maintenance=True),
    "hook": Purpose(maintenance=True),
    "reflect": Purpose(),
    "memory": Purpose(maintenance=True),
    "judgment": Purpose(),
    "guardian": Purpose(),
    "meta_decision": Purpose(requires_tools=True),
    "compress": Purpose(),
    "summarize": Purpose(),
    "internal": Purpose(),
}
_ALIASES = {"memory_light_model": "memory", "judgment_fallback_model": "judgment"}


def route_purpose(purpose: str) -> str:
    key = purpose.partition("/")[0]
    if key == "reflect":
        context = current_activity_owner.get() or {}
        owner = context.get("kind", "")
        if owner == "task" and context.get("trigger") in {"heartbeat", "scheduled", "idle"}:
            return "heartbeat"
        if owner in {"task", "delegation", "heartbeat", "hook"}:
            return owner
    return key if key in PURPOSES else _ALIASES.get(key, "internal")


class PolicyConfigError(ValueError):
    """磁盘路由不合法时保留原文件，阻止静默取消费用限制。"""


class _Rule(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class PurposeRule(_Rule):
    enabled: StrictBool = True
    models: tuple[str, ...] = Field(default=(), max_length=512)
    include_remaining: StrictBool = True
    allow_metered_fallback: StrictBool = True
    effort: str = ""
    temperature: Temperature | None = None

    @field_validator("models")
    @classmethod
    def unique_models(cls, ids: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(ids)) != len(ids) or any(not mid.strip() or len(mid) > 512 for mid in ids):
            raise ValueError("用途候选必须为非空、唯一的模型 ID")
        return ids

    @field_validator("effort")
    @classmethod
    def validate_effort(cls, value: str) -> str:
        if value and value not in CANONICAL_EFFORTS:
            raise ValueError("未知的用途思考档位")
        return value

    def options(self, original: dict[str, Any] | None) -> dict[str, Any] | None:
        params = original or {}
        if self.effort and not (params.get("reasoning_effort") or params.get("_reply_effort")):
            params = {**params, "reasoning_effort": self.effort}
        if self.temperature is not None:
            # 回退到另一候选时仍需按目标能力判断，不能把会话覆盖值当作用途值。
            params = {**params, "_purpose_temperature": self.temperature}
        return params if params else original


class ProviderRule(_Rule):
    billing: Literal["auto", "metered", "subscription", "local"] = "auto"
    allow_background: StrictBool = True
    accept_fallback: StrictBool = True


_DEFAULT_PURPOSE = PurposeRule()
_DEFAULT_PROVIDER = ProviderRule()


class RoutingPolicy(_Rule):
    allow_metered_fallback: StrictBool = True
    providers: dict[str, ProviderRule] = Field(default_factory=dict)
    purposes: dict[str, PurposeRule] = Field(default_factory=dict)

    @field_validator("purposes")
    @classmethod
    def validate_purposes(cls, rules: dict[str, PurposeRule]) -> dict[str, PurposeRule]:
        if rules.keys() - PURPOSES.keys():
            raise ValueError("未知的模型调用用途")
        return rules

    def rule(self, purpose: str) -> PurposeRule:
        rule = self.purposes.get(purpose)
        return rule if rule and rule.enabled else _DEFAULT_PURPOSE

    def patched(self, changes: dict[str, Any]) -> RoutingPolicy:
        """局部修改保留未提及的费用限制。仅显式 null 可删除指定规则。"""
        if not isinstance(changes, dict) or not changes:
            raise ValueError("请提供需要修改的路由字段")
        data = self.model_dump(mode="json")
        for key, patch in changes.items():
            if key not in ("purposes", "providers"):
                data[key] = patch
                continue
            if not isinstance(patch, dict):
                raise ValueError("路由分组必须是对象")
            for name, rule in patch.items():
                if rule is None:
                    if name not in data[key]:
                        raise ValueError("指定规则不存在")
                    del data[key][name]
                elif isinstance(rule, dict):
                    data[key][name] = {**data[key].get(name, {}), **rule}
                else:
                    raise ValueError("路由规则必须是对象或 null")
        return type(self).model_validate(data)

    @classmethod
    def from_document(cls, document: dict[str, Any]) -> RoutingPolicy:
        try:
            return cls.model_validate(document.get("routing", {}))
        except ValidationError as exc:
            raise PolicyConfigError("模型路由配置无效，请检查 routing 并重新加载模型") from exc

    def billing(self, provider_id: str, api_type: str) -> str:
        billing = self.providers.get(provider_id, _DEFAULT_PROVIDER).billing
        spec = CATALOG.get(api_type)
        if spec and (spec.account or billing == "auto"):
            return spec.billing
        return billing if billing != "auto" else "metered"

    def check(self, cfg: LLMClientConfig, purpose: str, *, fallback: bool, chat: bool = True) -> None:
        provider = self.providers.get(cfg.provider_id, _DEFAULT_PROVIDER)
        if purpose != "media" and PURPOSES.get(purpose, PURPOSES["internal"]).background and not provider.allow_background:
            raise ProviderError("该连接不允许后台调用", code="background_blocked", fallback=True)
        if not fallback:
            return
        if not provider.accept_fallback:
            raise ProviderError("该连接不接受自动回退", code="fallback_blocked", fallback=True)
        rule = self.rule(purpose) if chat else _DEFAULT_PURPOSE
        if not rule.include_remaining and cfg.name not in rule.models:
            raise ProviderError("候选不在本用途的允许列表中", code="not_in_pool", fallback=True)
        if (not self.allow_metered_fallback or not rule.allow_metered_fallback) and (
            self.billing(cfg.provider_id, cfg.api_type) == "metered"
        ):
            raise ProviderError("已禁止回退到按量计费模型", code="metered_blocked", fallback=True)

    def remap(self, replacements: dict[str, str], *, remove_provider: str = "") -> RoutingPolicy:
        """删除最后一个专用候选后仍保留封闭池，避免改为调用默认付费模型。"""
        purposes = {}
        for key, rule in self.purposes.items():
            models = tuple(target for mid in rule.models if (target := replacements.get(mid, mid)))
            purposes[key] = rule.model_copy(update={"models": models})
        providers = {pid: rule for pid, rule in self.providers.items() if pid != remove_provider}
        return self.model_copy(update={"purposes": purposes, "providers": providers})

    def write(self, document: dict[str, Any]) -> None:
        content = self.model_dump(mode="json", exclude_defaults=True)
        if content:
            document["routing"] = content
        else:
            document.pop("routing", None)
