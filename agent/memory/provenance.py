"""记忆出处的保存、校验与读取，不从主题或人物标签猜测发言来源。

模型看到摘要的材料会话、消息范围和记录方式。出处未知时明确标注，来源全部撤销的自动首稿不注入。
每条召回只展示简短来源，完整材料指针按 mem ID 读取；不新增模型调用。
出处随动态召回和工具结果进入上下文，不改变稳定前缀的装配位置。
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from itertools import chain
from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import BaseModel, Field, ValidationError, ValidationInfo, field_validator

from agent.session_memory import sessions_port

from .recall_policy import ReadFailure, read_supplement

if TYPE_CHECKING:
    from .memory_types import MemoryEntry, MemorySearchResult


class MemoryOrigin(BaseModel):
    """对话材料、已核对原文的引句、AI 记录会话或事件便签分段的来源。"""

    kind: Literal["conversation_summary", "agent_note", "event_note"]
    scope: str
    file_path: str = ""
    file_revision: str = Field(default="", pattern=r"^(?:[0-9a-f]{64})?$")
    part: int = Field(default=0, ge=0)
    quote: str = Field(default="", max_length=200)
    role: Literal["", "user", "assistant"] = ""
    speaker_scope: str = ""
    message_hash: str = Field(default="", pattern=r"^(?:[0-9a-f]{64})?$")
    message_ids: list[Annotated[int, Field(strict=True, gt=0)]] = Field(default_factory=list)
    capture_key: str = Field(default="", pattern=r"^(?:[0-9a-f]{64})?$")
    started_at: float = Field(default=0, ge=0, lt=253402300800, allow_inf_nan=False)
    ended_at: float = Field(default=0, ge=0, lt=253402300800, allow_inf_nan=False)

    @field_validator("scope")
    @classmethod
    def valid_scope(cls, value: str, info: ValidationInfo) -> str:
        from agent.messages import parse_entity_scope
        if info.data.get("kind") == "agent_note" and re.fullmatch(r"reflect:[0-9a-f]{8}", value):
            return value
        if value != "_global" and not parse_entity_scope(value)[0]:
            raise ValueError("材料会话无效")
        return value

    @field_validator("speaker_scope")
    @classmethod
    def valid_speaker(cls, value: str) -> str:
        from agent.messages import parse_entity_scope
        if value and parse_entity_scope(value)[0] != "user":
            raise ValueError("发言者须为用户身份")
        return value


def origins_from(metadata: Mapping[str, Any]) -> list[MemoryOrigin]:
    """读取合法出处，旧记录缺失时保持未知。"""
    raw = metadata.get("origins", [])
    if not isinstance(raw, list):
        return []
    origins: list[MemoryOrigin] = []
    for value in raw:
        try:
            origin = MemoryOrigin.model_validate(value)
        except (ValidationError, TypeError):
            continue
        if origin.scope and origin not in origins:
            origins.append(origin)
    return origins


def _all_cancelled(origin: MemoryOrigin, cancelled: Mapping[int, tuple[str, float]]) -> bool:
    if origin.kind != "conversation_summary" or not origin.message_ids:
        return False
    for mid in origin.message_ids:
        record = cancelled.get(mid)
        if record is None or record[0] != origin.scope:
            return False
        if (origin.started_at and record[1] < origin.started_at) or (origin.ended_at and record[1] > origin.ended_at):
            return False
    return True


def _is_capture(source: object, version: int | None, kind: str | None) -> bool:
    return source == "auto_capture" and version == 1 and kind in {"semantic", "episodic"}


async def _cancelled_sources(groups: Iterable[list[MemoryOrigin]]) -> Mapping[int, tuple[str, float]]:
    ids = tuple({mid for sources in groups for origin in sources for mid in origin.message_ids})
    return await sessions_port.get().cancelled_sources(ids) if ids else {}


def requires_capture_review() -> bool:
    """存在撤回记录时，保留后续候选以便核验后补足名额。"""
    return sessions_port.bound and sessions_port.get().has_exclusions


async def cancelled_capture_ids(entries: Iterable[MemoryEntry]) -> set[int]:
    """判断和提交时均排除已失去全部来源的首稿，避免旧内容借合并进入新版本。"""
    if not requires_capture_review():
        return set()
    origins = {
        entry.id: origins_from(entry.metadata) for entry in entries
        if entry.id and _is_capture(entry.source, entry.version, entry.memory_type.value)
    }
    cancelled = await _cancelled_sources(origins.values())
    return {mid for mid, sources in origins.items() if sources and all(_all_cancelled(o, cancelled) for o in sources)}


async def visible_captures(
    hits: list[MemorySearchResult], *, evidence: list[MemorySearchResult] | None = None,
    deadline: float | None = None, on_error: ReadFailure | None = None,
) -> list[MemorySearchResult]:
    """批量复核自动首稿，排除已全部撤回或本轮无法核验的来源。"""
    if not requires_capture_review():
        return hits
    origins: dict[str, list[MemoryOrigin]] = {}
    for hit in chain(hits, evidence or ()):
        if (hit.source == "memory" and hit.id not in origins
                and _is_capture(hit.provenance.get("recorded_by"), hit.version, hit.memory_type)):
            if sources := origins_from(hit.provenance):
                origins[hit.id] = sources
    if not origins:
        return hits
    cancelled = await read_supplement(
        _cancelled_sources(origins.values()), deadline, None, "撤回来源复核", on_error=on_error,
    )
    if cancelled is None:
        if evidence:
            evidence[:] = [hit for hit in evidence if hit.id not in origins]
        return [hit for hit in hits if hit.id not in origins]
    if not cancelled:
        return hits

    def retain(items: list[MemorySearchResult]) -> list[MemorySearchResult]:
        visible: list[MemorySearchResult] = []
        for hit in items:
            sources = origins.get(hit.id) if hit.source == "memory" and hit.version == 1 else None
            if sources:
                kept = [o for o in sources if not _all_cancelled(o, cancelled)]
                if not kept:
                    continue
                if len(kept) < len(sources):
                    attribution = dict(hit.provenance, origins=[
                        o.model_dump(exclude_defaults=True, exclude={"capture_key"}) for o in kept
                    ])
                    hit = hit.model_copy(update={"provenance": attribution})
            visible.append(hit)
        return visible

    if evidence:
        evidence[:] = retain(evidence)
    return retain(hits)


def capture_origin(
    scope: str, messages: Sequence[Mapping[str, Any]], *, capture_key: str = "",
) -> dict[str, Any]:
    """保存实际送入提取器的材料指针，不复制正文或信任模型生成的 ID。"""
    ids = [m["id"] for m in messages if type(m.get("id")) is int and m["id"] > 0]
    times = [int(m["ts_ns"]) / 1e9 for m in messages if m.get("ts_ns")]
    origin = MemoryOrigin(
        kind="conversation_summary", scope=scope, message_ids=list(dict.fromkeys(ids)),
        capture_key=capture_key,
        started_at=min(times, default=0), ended_at=max(times, default=0),
    )
    return {"origins": [origin.model_dump(exclude_defaults=True)]}


def note_origin(scope: str) -> dict[str, Any]:
    """保留 AI 记录的执行会话，包括内部反思；不据此推断事实发言者。"""
    return {"origins": [MemoryOrigin(kind="agent_note", scope=scope).model_dump(exclude_defaults=True)]}


def merge_metadata(*items: Mapping[str, Any]) -> dict[str, Any]:
    """合并更新元数据，保留来源谱系与最严格的隐私级别。"""
    merged: dict[str, Any] = {}
    origins: list[MemoryOrigin] = []
    sensitivity = "normal"
    linked: list[int] = []
    levels = {"normal": 0, "private": 1, "secret": 2}
    for item in items:
        merged.update(item)
        for reference in item.get("linked_to", []) if isinstance(item.get("linked_to"), list) else []:
            if type(reference) is int and reference > 0 and reference not in linked:
                linked.append(reference)
        for origin in origins_from(item):
            if origin not in origins:
                origins.append(origin)
        level = str(item.get("sensitivity", "normal"))
        if levels.get(level, 0) > levels[sensitivity]:
            sensitivity = level
    if origins:
        merged["origins"] = [o.model_dump(exclude_defaults=True) for o in origins]
    if sensitivity != "normal":
        merged["sensitivity"] = sensitivity
    if linked:
        merged["linked_to"] = linked[:5]
    return merged


def recall_provenance(metadata: Mapping[str, Any], *, source: str = "") -> dict[str, Any]:
    """召回只携带出处与时间语义，不将运行状态等任意元数据注入模型。"""
    result = {key: metadata[key] for key in ("activity_date", "temporal_scope") if metadata.get(key)}
    origins = origins_from(metadata)
    if origins:
        result["origins"] = [o.model_dump(exclude_defaults=True, exclude={"capture_key"}) for o in origins]
    if source:
        result["recorded_by"] = source
    return result


def visible_provenance(provenance: Mapping[str, Any]) -> dict[str, Any]:
    """工具展示最近三份出处，更多来源保留在原记忆的元数据中。"""
    result = recall_provenance(provenance, source=str(provenance.get("recorded_by", "")))
    origins = result.get("origins", [])
    if len(origins) > 3:
        result["origins"] = origins[-3:]
        result["origin_count"] = len(origins)
    result["attribution"] = "recorded" if origins else "unrecorded"
    for key in ("conflicts", "references", "source_memory_ids", "graph_node_id", "evidence_kind", "via_note"):
        if key in provenance:
            value = provenance[key]
            result[key] = value[:5] if isinstance(value, list) else value
    return result
