"""自动召回的全局默认、输入覆盖与单轮策略。

模型可见：策略工具返回生效档位；自动召回与便签目录摘要按部署设置略过参考目录。
Token 影响：关闭/标签/快速档减少自动检索，手动 recall 不受限制。
缓存影响：策略不进入 stable 层，首轮深探快照仅经 provider 尾部注入。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import AsyncIterator, Iterator, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from core import config
from core.config import get_config, get_config_bool, register_configs_safe
from core.log import log

RecallLevel = Literal["off", "tags", "fast", "deep"]
LookupFocus = Literal["cue", "attribute"]
ReadFailure = Callable[[str, Exception], None]
RECENT_BACKFILL_LIMIT = 2
_T = TypeVar("_T")
_DEFAULT_PLAN_SECONDS = 30.0
_DEFAULT_SEARCH_SECONDS = 5.0
MATERIAL_RESERVE = 0.15
EVIDENCE_WINDOW = 1.0


def search_deadline(now: float, deadline: float) -> float:
    """在同一个总时限内为原件复核留出最多 150 毫秒，短请求按剩余时间等比缩短。"""
    return deadline - min(MATERIAL_RESERVE, max(0.0, deadline - now) * 0.1)


def recall_timeout_seconds(*, planning: bool = False) -> float:
    """显式总时限优先。自动模式只给依赖多查询计划的路径追加规划时间。"""
    total = config.get_config_float("memory_recall_timeout_seconds", 0.0)
    if total > 0:
        return max(1.0, total)
    if planning and get_config_bool("memory_query_rewrite_enabled", True):
        return _DEFAULT_SEARCH_SECONDS + max(0.0, _configured_plan_seconds())
    return _DEFAULT_SEARCH_SECONDS


def _configured_plan_seconds() -> float:
    return config.get_config_float("memory_plan_budget_seconds", _DEFAULT_PLAN_SECONDS)


def plan_budget_seconds(recall_timeout: float | None = None, *, remaining: float | None = None) -> float:
    """规划与实体解析共用上限，给后续检索留出一秒，并服从调用方的剩余时间。"""
    budget = _configured_plan_seconds()
    if budget <= 0:
        budget = recall_timeout * 0.4 if recall_timeout is not None else 8.0
    if recall_timeout is None:
        return max(1.0, budget)
    available = recall_timeout if remaining is None else min(recall_timeout, remaining)
    if available <= 1.0:
        return max(0.0, available)
    return max(1.0, min(budget, available - 1.0))


def mention_deadline(search_deadline: float) -> float:
    """提及只补充标签打分，最多借用剩余基础检索时间的一成且不超过 250 毫秒。"""
    now = asyncio.get_running_loop().time()
    return now + min(0.25, max(0.0, search_deadline - now) * 0.1)


async def read_supplement(
    read: Awaitable[_T], deadline: float | None, default: _T, label: str, *, on_error: ReadFailure | None = None,
) -> _T:
    """隔离补充读取的超时与存储故障。外部取消和程序错误仍向上传播。"""
    try:
        async with asyncio.timeout_at(deadline):
            return await read
    except (OSError, sqlite3.OperationalError) as exc:
        if on_error is not None:
            on_error(label, exc)
        if isinstance(exc, TimeoutError):
            log(f"召回补充超时，保留已获取的材料（{label}）", "DEBUG", tag="记忆")
        else:
            log(f"召回补充暂不可读（{label}）: {type(exc).__name__}", "WARNING", tag="记忆")
        return default


class RecallPolicy(BaseModel):
    """单轮自动召回策略；tags 是精确交集，不改变手动工具权限。"""

    model_config = ConfigDict(frozen=True, extra="forbid")
    level: RecallLevel = "deep"
    tags: tuple[str, ...] = Field(default=(), max_length=12)
    background: bool = True

    @field_validator("tags")
    @classmethod
    def validate_tags(cls, tags: tuple[str, ...]) -> tuple[str, ...]:
        if any(not tag.strip() or len(tag) > 160 for tag in tags):
            raise ValueError("标签不能为空且每个最多 160 字符")
        return tuple(dict.fromkeys(tag.strip() for tag in tags))

    @model_validator(mode="after")
    def validate_level_tags(self) -> RecallPolicy:
        if self.tags and self.level not in {"tags", "fast"}:
            raise ValueError("指定精确标签时请选择 tags 或 fast，避免深入检索超出指定范围")
        return self


@dataclass
class RecallTurn:
    scope: str
    policy: RecallPolicy
    active: bool = True
    adaptive: bool = False
    follow_evidence: bool = False
    probe_confirmed: bool = False
    lookup_focus: LookupFocus | None = None


_override: ContextVar[RecallPolicy | None] = ContextVar("recall_override", default=None)
_turn: ContextVar[RecallTurn | None] = ContextVar("recall_turn", default=None)


def _validate_reference_dirs(value: object) -> list[str]:
    """将配置中心的目录列表规范为区分大小写的便签索引路径。"""
    if not isinstance(value, list):
        raise ValueError('参考目录须为 JSON 数组，例如 ["memory/acceptance"]')
    directories: list[str] = []
    for item in value:
        path = item.replace("\\", "/").removesuffix("/") if isinstance(item, str) else ""
        if (not path.startswith("memory/") or "\x00" in path
                or any(part in {"", ".", ".."} for part in path.split("/"))):
            raise ValueError("参考目录须为 memory/ 下的子目录，例如 memory/projects/reports")
        directories.append(path)
    return list(dict.fromkeys(directories))


def reference_note_dirs() -> tuple[str, ...]:
    """读取自动召回的参考目录。手工配置格式错误时保留完整检索范围。"""
    try:
        value = get_config("memory_recall_reference_dirs", [])
        return tuple(_validate_reference_dirs(json.loads(value) if isinstance(value, str) else value))
    except ValueError as exc:
        log(f"参考便签目录配置无效，使用完整检索范围：{exc}", "DEBUG", tag="记忆")
        return ()


def default_recall_policy() -> RecallPolicy:
    return RecallPolicy.model_validate({
        "level": get_config("memory_recall_level", "deep"),
        "background": get_config_bool("memory_recall_background", True),
    })


def _active_turn(scope: str) -> RecallTurn | None:
    turn = _turn.get()
    return turn if turn is not None and turn.active and turn.scope == scope else None


def current_recall_policy(scope: str = "") -> RecallPolicy:
    turn = _active_turn(scope)
    return turn.policy if turn else _override.get() or default_recall_policy()


def has_recall_turn(scope: str) -> bool:
    return _active_turn(scope) is not None


def can_adapt_recall(scope: str) -> bool:
    turn = _active_turn(scope)
    return bool(turn and turn.adaptive and turn.policy.level == "deep"
                and get_config_bool("memory_recall_adaptive_enabled", True))


def wants_evidence_followup(scope: str) -> bool:
    """本轮自动分级明确需要沿中间事实追证；显式策略不参与。"""
    turn = _active_turn(scope)
    return bool(turn and turn.follow_evidence)


def probe_confirmed(scope: str) -> bool:
    """仅供同一轮规划确认需要深探后复用，未确认不代表应跳过。"""
    turn = _active_turn(scope)
    return bool(turn and turn.probe_confirmed)


def lookup_focus(scope: str) -> LookupFocus | None:
    """仅当前回复可复核候选；并发频道和显式策略各自隔离。"""
    turn = _active_turn(scope)
    return turn.lookup_focus if turn else None


def apply_adaptive_recall(scope: str, policy: RecallPolicy, *, follow_evidence: bool = False,
                          focus: LookupFocus | None = None, confirm_probe: bool = False) -> None:
    """准备开始前选择一次强度，不覆盖消息、SDK 或频道显式约定。"""
    if can_adapt_recall(scope):
        state = _turn.get()
        assert state is not None
        state.policy, state.adaptive = policy, False
        deep = policy.level == "deep" and policy.background
        state.follow_evidence = deep and follow_evidence
        state.probe_confirmed = deep and confirm_probe
        if policy.level in {"fast", "deep"} and not state.follow_evidence:
            state.lookup_focus = focus


def set_turn_recall_policy(policy: RecallPolicy, scope: str) -> None:
    """调整本轮策略并停止在途准备，不重启检索或重写已有上下文。"""
    turn = _active_turn(scope)
    if turn is None:
        raise ValueError("当前没有可调整的对话轮次")
    turn.adaptive = False
    turn.follow_evidence = False
    turn.probe_confirmed = False
    turn.lookup_focus = None
    if turn.policy == policy:
        return
    turn.policy = policy
    from .probe import deep_probe_hub
    deep_probe_hub.stop(scope)


@contextmanager
def recall_options(policy: RecallPolicy) -> Iterator[None]:
    """为 SDK 直接调用的回复入口提供隔离的策略覆盖。"""
    token = _override.set(policy)
    try:
        yield
    finally:
        _override.reset(token)


@asynccontextmanager
async def recall_turn(
    scope: str, policy: RecallPolicy | None = None, *, default_policy: RecallPolicy | None = None,
) -> AsyncIterator[RecallTurn]:
    """按消息、SDK、入口默认、全局顺序选择策略，结束时回收本轮召回。"""
    from .probe import deep_probe_hub
    explicit = policy or _override.get() or default_policy
    state = RecallTurn(scope, explicit or default_recall_policy(), adaptive=explicit is None)
    token = _turn.set(state)
    probe = deep_probe_hub.begin_reply(scope, managed=True)
    try:
        yield state
    finally:
        state.active = False
        try:
            await deep_probe_hub.end_reply(scope, expected=probe)
        finally:
            _turn.reset(token)


register_configs_safe({"memory/recall": {
    "memory_recall_reference_dirs": {
        "title": "仅供主动查阅的便签目录",
        "description": '便签子目录的 JSON 数组，例如 ["memory/acceptance"]。自动召回与目录摘要略过其中的便签，手动 recall、搜索与读取可查阅全部目录。空数组使用完整范围。',
        "default": [],
        "validator": _validate_reference_dirs,
        "advanced": True,
    },
    "memory_query_rewrite_enabled": {
        "description": "召回前是否用轻量 LLM 改写检索查询（口语→检索友好形式）",
        "default": True,
    },
    "memory_recall_timeout_seconds": {
        "description": "首轮召回总时限。0 表示自动，基础检索 5 秒，需要规划时再加规划预算。正数限制整个流程，含分级和规划。到期保留已有证据。",
        "default": 0.0,
        "min": 0,
        "advanced": True,
        "unit": "秒",
    },
    "memory_plan_budget_seconds": {
        "description": "检索规划与实体解析的最长用时，完成即继续，超时沿用原查询。受召回总时限约束。设为 0 沿用按总时限 40% 分配的方式。",
        "default": _DEFAULT_PLAN_SECONDS,
        "min": 0,
        "related_key": "memory_recall_timeout_seconds",
        "advanced": True,
        "unit": "秒",
    },
    "memory_recall_permanent_pin": {
        "description": "永久记忆置顶注入条数（0 = 关闭；教导/规则类每轮固定注入）",
        "default": 3,
        "advanced": True,
        "unit": "条",
    },
    "memory_forgotten_recall_limit": {
        "description": "每次召回最多附带展示的已遗忘记忆条数（归档 + 墓碑合并）",
        "default": 3,
        "advanced": True,
        "unit": "条",
    },
    "memory_archive_recall_min_score": {
        "description": "归档记忆兜底召回的最低相关度（低于此分的归档与全部墓碑仅在主检索无果时出现）",
        "default": 0.5,
        "advanced": True,
        "value_type": "range",
        "min": 0,
        "max": 1,
        "step": 0.05,
    },
    "memory_recall_adaptive_enabled": {
        "description": "自动按本轮需求选择召回强度：判断模型高置信时选择不检索或本地检索，不确定仍深入召回；显式消息、SDK 和频道策略优先",
        "default": True,
    },
    "memory_recall_route_timeout": {
        "description": "召回分级的原生判断总预算；不可用或超时沿用深入召回，不调用普通模型补判",
        "default": 1.0, "min": 0.1, "max": 5.0, "unit": "秒", "advanced": True,
    },
    "memory_recall_route_confidence": {
        "description": "自动召回分级的最低判断概率。背景充分时可按需减少检索，有歧义保留深入检索。历史事实和关联需求都达到此阈值且材料完整时，检索规划要求深探可复用本轮判断。",
        "default": 0.9, "min": 0.8, "max": 1.0, "advanced": True,
    },
    "memory_recall_level": {
        "description": "自动召回强度：off 仅保留固定纪律；tags 精确标签；fast 本地检索；deep 规划与联邦检索。手动 recall 始终可用",
        "default": "deep", "value_type": "enum", "options": ["off", "tags", "fast", "deep"],
    },
    "memory_recall_background": {
        "description": "允许首轮并行深探及新增对话的后台补充；工具输出不触发自动检索",
        "default": True,
    },
    "memory_dialogue_refresh_limit": {
        "description": "同一回复内新增对话触发补充召回的最大批次；0 关闭。只检索本地记忆和技能，不等待或唤醒主模型",
        "default": 3, "min": 0, "max": 10, "advanced": True,
    },
    "memory_dialogue_refresh_timeout": {
        "description": "每批对话补充召回的后台总预算，含查询向量、检索与可选判断；超时不影响主流程",
        "default": 5.0, "min": 0.1, "max": 30.0, "unit": "秒", "advanced": True,
    },
}})
