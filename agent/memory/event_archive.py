"""按读取的文件修订提炼日期便签，在分段结果提交后归档原件。

模型看到独立反思请求中的日期与该段完整正文，输出要点或“无”。
每段最多 8000 字，长便签按段调用，已落盘的段在恢复时跳过。
提炼请求独立于主对话，事件记忆沿用现有召回通道和缓存层。
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections.abc import Iterator
from typing import Any, Protocol

from agent.llm.response_parsing import clean_internal_output
from core.log import log

from . import notes
from .memory_types import MemoryEntry, MemoryType
from .ports import MemoryHost
from .provenance import MemoryOrigin


class _Reflect(Protocol):
    async def __call__(self, messages: list[dict[str, Any]], *, options: dict[str, Any]) -> str: ...


_EVENT_DISTILL_PROMPT = (
    "以下是一天的事件便签内容，即将超过保留期被归档删除。\n"
    "请提取其中值得长期保留的事实、事件、约定、里程碑，"
    "以要点列表输出（每行以“- ”开头，简洁具体，保留关键时间与对象）。\n"
    "若没有长期保留价值的内容，只输出一个字：无。不要输出任何其他解释。\n\n"
    "【日期】{date}\n【便签内容】\n{content}"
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


async def archive_event_note(note: notes.ExpiredEventNote, memory: MemoryHost, *, reflect: _Reflect | None) -> bool:
    """处理一份过期便签，返回是否已清理该修订。关闭提炼时只执行文件修订校验与归档。"""
    content, revision = notes.read_note_snapshot(note.path)
    if reflect is not None and content.strip():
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
            summary = await _distill_event_note(reflect, note.date, part)
            current = note.abs_path.stat()
            if summary is None or (current.st_ino, current.st_size, current.st_mtime_ns) != (
                    source.st_ino, source.st_size, source.st_mtime_ns):
                return False
            if summary:
                origin = MemoryOrigin(kind="event_note", scope="_global", file_path=note.path,
                                      file_revision=revision, part=index, capture_key=key)
                await _store_distilled_event(memory, note.date, summary, origin)
    archived = await asyncio.to_thread(notes.archive_event_file, note, revision)
    if archived and memory.memory_store is not None:
        from .memory_sync import index_single_file
        try:
            await index_single_file(memory.memory_store, memory.embedder, note.abs_path, note.path, remove_missing=True)
        except Exception as exc:
            log(f"日期便签已归档，索引等待周期同步 {note.path}: {exc}", "WARNING", tag="记忆")
    return archived


async def _distill_event_note(reflect: _Reflect, note_date: str, content: str) -> str | None:
    """返回长期要点，明确无保留价值返回空串，调用失败或无法解析返回 None 供重试。"""
    prompt = _EVENT_DISTILL_PROMPT.replace("{date}", note_date).replace("{content}", content)
    try:
        raw = await reflect(
            [{"role": "user", "content": f"[系统任务 - events_archive]\n{prompt}"}], options={"temperature": 0.3},
        )
    except Exception as exc:
        log(f"日期便签提炼失败 {note_date}: {exc}", "WARNING", tag="心跳")
        return None
    text = clean_internal_output(raw)
    if text == "无":
        return ""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if lines and all(re.fullmatch(r"(?:[-*•]|\d+[.、)])\s+\S.*", line) for line in lines):
        return text
    return None


async def _store_distilled_event(memory: MemoryHost, note_date: str, distilled: str, origin: MemoryOrigin) -> None:
    """将分段出处随长期记忆一起提交，已有等价事实时将出处写到所见版本。"""
    store = memory.memory_store
    if store is None:
        raise RuntimeError("事件归档记忆库未就绪")
    metadata = {"temporal_scope": "episode", "activity_date": note_date,
                "origins": [origin.model_dump(exclude_defaults=True)]}
    content = f"[{note_date} 事件归档]\n{distilled}"
    tags = ["type:event", f"date:{note_date}"]
    try:
        from . import dedup

        candidates = await dedup.gather_dedup_candidates(store, memory.embedder, content)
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
