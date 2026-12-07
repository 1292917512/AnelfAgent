"""按读取的文件修订提炼日期便签，在分段结果提交后归档原件。

模型只收到便签日期、该段正文及提炼任务，输出结构化要点及可选的共同发生日。
每段最多 8000 字，长便签按段调用，已落盘的段在恢复时跳过。
提炼请求独立于主对话，事件记忆沿用现有召回通道和缓存层。
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Iterator

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from agent.llm.response_parsing import clean_internal_output
from core.log import log

from . import notes
from .dedup import light_llm
from .event_time import event_day
from .memory_types import MemoryEntry, MemoryType
from .ports import MemoryHost
from .provenance import MemoryOrigin


class _EventPoint(BaseModel):
    """一条保留要点及原件中支持其发生日的原句。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    text: str = Field(min_length=1)
    activity_date: str = ""
    date_quote: str = Field(default="", max_length=200)

    @field_validator("activity_date")
    @classmethod
    def valid_day(cls, value: str) -> str:
        if value and event_day(value) is None:
            raise ValueError("无效发生日")
        return value


class _Distillation(BaseModel):
    """一个分段保留一份回执，只有每个要点都有同日材料时才进日期目录。"""

    model_config = ConfigDict(extra="forbid")
    points: list[_EventPoint]

    def common_day(self, recorded: str, material: str) -> tuple[str, list[str]]:
        day = self.points[0].activity_date if self.points else ""
        if day and day <= recorded and all(p.activity_date == day and p.date_quote and p.date_quote in material
                                           for p in self.points):
            return day, list(dict.fromkeys(p.date_quote for p in self.points))
        return "", []


_EVENT_DISTILL_PROMPT = (
    "以下是即将归档的一份日期便签。\n"
    "请提取其中值得长期保留的事实、事件、约定、里程碑，"
    '只输出 JSON 对象 {"points":[{"text":"要点","activity_date":"YYYY-MM-DD","date_quote":"支持该要点发生日的原句"}]}。'
    "每项简洁具体，保留关键时间与对象。对每个已发生且日期明确的要点逐字摘录其时间依据，至多 200 字。"
    '相对日期以便签记录日为参照。计划、一般事实或日期未知的要点只填写 text。没有保留价值时输出 {"points":[]}。\n\n'
    "【便签记录日】{date}\n【便签内容】\n{content}"
)
_DISTILL_MAX_CHARS = 8000


def _event_parts(text: str) -> Iterator[str]:
    """按换行分段，超长单行在切点保留上下文。分段边界也是持久回执的一部分。"""
    start = 0
    while start < len(text):
        end = min(start + _DISTILL_MAX_CHARS, len(text))
        if end < len(text):
            boundary = text.rfind("\n", start, end)
            if boundary >= start:
                end = boundary + 1
        yield text[start:end]
        start = end - min(120, (end - start) // 4) if end < len(text) and text[end - 1] != "\n" else end


async def archive_event_note(note: notes.ExpiredEventNote, memory: MemoryHost, *, distill: bool) -> bool:
    """处理一份过期便签，返回是否已清理该修订。关闭提炼时只执行文件修订校验与归档。"""
    content, revision = notes.read_note_snapshot(note.path)
    if distill and content.strip():
        store = memory.memory_store
        if store is None:
            return False
        source = note.abs_path.stat()
        for index, part in enumerate(_event_parts(content), start=1):
            if not part.strip():
                continue
            key = hashlib.sha256(f"event:{revision}:{index}:{part}".encode()).hexdigest()
            if await store.has_capture_origin(key):
                continue
            summary = await _distill_event_note(note.date, part)
            current = note.abs_path.stat()
            if summary is None or (current.st_ino, current.st_size, current.st_mtime_ns) != (
                    source.st_ino, source.st_size, source.st_mtime_ns):
                return False
            if summary.points:
                origin = MemoryOrigin(kind="event_note", scope="_global", file_path=note.path,
                                      file_revision=revision, part=index, capture_key=key)
                await _store_distilled_event(memory, note.date, summary, origin, material=part)
    archived = await asyncio.to_thread(notes.archive_event_file, note, revision)
    if archived and memory.memory_store is not None:
        from .memory_sync import index_single_file
        try:
            await index_single_file(memory.memory_store, memory.embedder, note.abs_path, note.path, remove_missing=True)
        except Exception as exc:
            log(f"日期便签已归档，索引等待周期同步 {note.path}: {exc}", "WARNING", tag="记忆")
    return archived


async def _distill_event_note(note_date: str, content: str) -> _Distillation | None:
    """返回保留要点与共同发生日；输出无法解析时保留原件供重试。"""
    prompt = _EVENT_DISTILL_PROMPT.replace("{date}", note_date).replace("{content}", content)
    try:
        raw = await light_llm(prompt, purpose="日期便签归档", temperature=0.3)
    except Exception as exc:
        log(f"日期便签提炼失败 {note_date}: {exc}", "WARNING", tag="心跳")
        return None
    try:
        return _Distillation.model_validate_json(clean_internal_output(raw))
    except ValidationError:
        return None


async def _store_distilled_event(
    memory: MemoryHost, note_date: str, distilled: _Distillation, origin: MemoryOrigin, *, material: str,
) -> None:
    """将分段出处随长期记忆一起提交，已有等价事实时将出处写到所见版本。"""
    store = memory.memory_store
    if store is None:
        raise RuntimeError("事件归档记忆库未就绪")
    activity_date, quotes = distilled.common_day(note_date, material)
    source = origin.model_dump(exclude_defaults=True)
    metadata = {"temporal_scope": "episode", **({"activity_date": activity_date} if activity_date else {}),
                "origins": [{**source, "quote": quote} for quote in quotes] or [source]}
    content = "\n".join([f"[{note_date} 便签归档]", *(f"- {point.text}" for point in distilled.points)])
    tags = ["type:event", f"date:{note_date}"]
    try:
        from . import dedup

        if activity_date and await store.retain_exact_duplicate(content, tags, metadata, activity_date=activity_date) is not None:
            return
        candidates = await dedup.gather_dedup_candidates(store, memory.embedder, content, activity_date=activity_date)
        decision = await dedup.judge_write(content, candidates, tags=tags)
        committed = await dedup.commit_dedup_target(
            store, decision, content, tags, actor="heartbeat_distill", metadata=metadata,
        )
        if isinstance(committed, dedup.RetainedDuplicate):
            log(f"事件归档去重: {note_date} 已有等价记忆，跳过", "DEBUG", tag="心跳")
        if committed is not None:
            return
    except Exception as exc:
        log(f"事件归档去重裁决失败，直接写入: {exc}", "DEBUG", tag="心跳")
    entry = MemoryEntry(
        memory_type=MemoryType.EPISODIC, content=content, source="events_archive",
        tags=tags, importance=0.6, metadata=metadata,
    )
    await store.add(entry, actor="heartbeat_distill")
    from .embedding import wake_embedding_worker

    wake_embedding_worker()
