"""记忆数据结构与检索摘录。

模型看到查询命中附近的原文和省略标记，二次裁剪保留同一处证据。
Token 沿用各出口的字符预算，不增加模型请求。
缓存只涉及动态召回，不修改稳定前缀，定位偏移不进入序列化结果。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass
from enum import Enum
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field

from core.text_passage import TextPassage, passage_around

from .memory_utils import FileSignature
from .passages import PassageQuery
from .topic_conclusions import ConclusionPassage


class MemoryType(str, Enum):
    """记忆类型。"""

    EPISODIC = "episodic"
    """事件记忆：对话中发生的具体事件。"""

    SEMANTIC = "semantic"
    """语义记忆：总结性知识、常识。"""

    ENTITY = "entity"
    """实体记忆：人/群画像。"""

    REFLECTION = "reflection"
    """反思记忆：自我反思产物。"""

    PERMANENT = "permanent"
    """永久记忆：重要知识和关键信息，不会被自动清理。"""


#: 规划条目（目标/执行计划）的 source 标记：content 是结构化 JSON 文档
#: 而非自由文本，由规划状态机独占维护——语义合并（dedup）不得将其作为
#: 候选，合并会破坏结构并让目标凭空消失。定义在记忆层供各层共用。
GOAL_SOURCE = "goal"


class MemoryEntry(BaseModel):
    """单条记忆。"""

    id: Optional[int] = None
    memory_type: MemoryType
    content: str
    source: str = ""
    tags: List[str] = Field(default_factory=list)
    importance: float = 0.5
    timestamp: float = Field(default_factory=time.time)
    access_count: int = 0
    last_accessed: float = 0.0
    version: int = 1
    """内容修订版本号：update/合并演进时 +1，审计与冲突排查用。"""
    metadata: Dict[str, Any] = Field(default_factory=dict)
    embedding: Optional[List[float]] = None
    archived_at: float = 0.0
    """显式穿透查询的归档时间；0 表示活跃条目，不改变持久化内容。"""
    archive_reason: str = ""

    @property
    def merge_blocked(self) -> bool:
        """系统维护的记录与已退出召回的条目不能参与合并。"""
        from .evidence import is_protected

        return (self.importance <= 0 or bool(self.metadata.get("merged_into")) or is_protected(self)
                or self.memory_type is MemoryType.ENTITY or self.source == GOAL_SOURCE)

    def to_message(self) -> Dict[str, str]:
        """转换为 LLM messages 格式。"""
        return {"role": "system", "content": self.content}

    def age_hours(self) -> float:
        """距今经过的小时数。"""
        return (time.time() - self.timestamp) / 3600.0


@dataclass(slots=True)
class RetrievalSignals:
    """一次本地查询的实测值。缺席的通道没有分数，原文核验独立于全文名次。"""

    text_score: float | None = None
    text_rank: int | None = None
    similarity: float | None = None
    vector_rank: int | None = None
    vector_state: Literal["unavailable", "pending", "outside", "matched"] = "unavailable"
    support: float = 0.0
    foreground: float = 0.0
    winner: str = ""


class MemorySearchResult(BaseModel):
    """统一的搜索结果，兼容文件 chunk 和工具记忆两种来源。"""

    id: str
    """结果标识：chunk id 或 "mem:{memory_id}"。"""
    path: str = ""
    """来源文件路径（仅 file 来源有值）。"""
    start_line: int = 0
    end_line: int = 0
    snippet: str
    """摘要文本（最多 700 字符）。"""
    snippet_span: tuple[int, int] | None = Field(default=None, exclude=True)
    """命中范围相对当前摘录的字符偏移，供不同输出预算复用。"""
    snippet_truncated: bool = Field(default=False, exclude=True)
    score: float
    signals: RetrievalSignals | None = Field(default=None, exclude=True, repr=False)
    source: Literal["file", "memory", "cognee_graph", "cognee_chunk"] = "memory"
    """来源类型：本地记忆、文件块或 Cognee 图/向量结果。"""
    memory_type: Optional[str] = None
    """原始 MemoryType 值（仅 memory 来源有值）。"""
    version: int | None = Field(default=None, exclude=True)
    """本地记忆搜索命中时的版本，供管理界面提交所见修订。"""
    merge_blocked: bool = Field(default=False, exclude=True)
    file_signature: FileSignature | None = Field(default=None, exclude=True)
    """本次命中原件的文件标识，仅供融合、重排后的修订复核。"""
    note_references: tuple[int, ...] = Field(default=(), exclude=True)
    """便签小节的未授权候选指针，解析并检查披露范围后才作为关联结果返回。"""
    linked_ids: tuple[int, ...] = Field(default=(), exclude=True, repr=False)
    """命中版本自带的显式链接，保留作者的顺序，交付前与原件一起核验。"""
    note_conclusion: ConclusionPassage | None = Field(default=None, exclude=True)
    """随当前便签快照暂存；交付前按原库版本恢复可用的结论。"""
    tags: List[str] = Field(default_factory=list)
    timestamp: float = 0.0
    """记忆写入时间（Unix 秒，仅 memory 来源有值）。"""
    sensitivity: str = "normal"
    """私密度：normal / private / secret（仅 memory 来源有值，注入侧标注用）。"""
    dataset_id: str = ""
    dataset_name: str = ""
    provenance: Dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def from_entry(cls, entry: MemoryEntry, score: float, *, max_chars: int = 700,
                   flags: Optional[Dict[str, Any]] = None, focus: PassageQuery | None = None) -> MemorySearchResult:
        """所有本地召回分支共用的出处映射。"""
        from .provenance import recall_provenance

        text = entry.content
        budget = min(300, max_chars)
        span = focus.evidence_span(text, limit=budget) if focus and len(text) > budget else None
        if span and max_chars >= 3:
            window = passage_around(text, *span, max_chars=max_chars)
            snippet = window.text
            offset = window.start - int(window.start > 0)
            span = (span[0] - offset, min(span[1], window.end) - offset)
        else:
            snippet = excerpt(text, max_chars)
        links = entry.metadata.get("linked_to")
        return cls(
            id=f"mem:{entry.id}", snippet=snippet, score=score,
            linked_ids=tuple(i for i in links if type(i) is int and i > 0) if isinstance(links, list) else (),
            snippet_span=span, snippet_truncated=len(text) > max_chars,
            memory_type=entry.memory_type.value, version=entry.version, tags=list(entry.tags), timestamp=entry.timestamp,
            sensitivity=str(entry.metadata.get("sensitivity", "normal")), merge_blocked=entry.merge_blocked,
            provenance={**recall_provenance(entry.metadata, source=entry.source), **(flags or {})},
        )

    def display_passage(self, limit: int) -> TextPassage:
        """在输出预算内保留同一处事实与相对位置，无命中时沿用原文开头。"""
        if self.snippet_span and len(self.snippet) > limit and limit >= 3:
            return passage_around(self.snippet, *self.snippet_span, max_chars=limit)
        end = len(self.snippet) if len(self.snippet) <= limit else max(0, limit - 1)
        return TextPassage(excerpt(self.snippet, limit), 0, end)

    def display_text(self, limit: int) -> str:
        return self.display_passage(limit).text

    def display_lines(self, passage: TextPassage) -> tuple[int, int]:
        """完整摘录和重写过的便签沿用原件范围，只有逐行对应的原文才可收窄行号。"""
        if ((passage.start == 0 and passage.end == len(self.snippet)) or self.note_conclusion
                or self.end_line - self.start_line != self.snippet.count("\n", 0, -1)):
            return self.start_line, self.end_line
        return passage.line_range(self.snippet, self.start_line)

    def memory_reference(self) -> str:
        """返回可追溯到主库的 ID；图谱综合回答不冒充原始记忆。"""
        if self.source == "memory" and re.fullmatch(r"mem:\d+", self.id):
            return self.id
        mid = str(self.provenance.get("anelf_memory_id", ""))
        if self.source == "cognee_chunk" and mid.isdecimal() and int(mid) > 0:
            return f"mem:{int(mid)}"
        return ""

    def revision_key(self) -> tuple[int, int] | None:
        """可由原生库核验的本地记忆版本，派生摘要及文件不使用记忆版本号。"""
        if self.source != "memory" or self.version is None:
            return None
        reference = self.memory_reference()
        return (int(reference[4:]), self.version) if reference else None

    def access_key(self) -> tuple[int, int] | None:
        """只有本地原文及其确切修订可参与访问反馈，索引提示不能替代原文。"""
        return None if self.provenance.get("lookup_support") == "index" else self.revision_key()

    def content_key(self) -> str:
        """同文不同归属、事件日期、隐私或文件位置不能互相覆盖。"""
        from .provenance import origins_from

        body = normalized_content_key(self.snippet)
        if not body:
            return ""
        attribution = {
            "tags": sorted(set(self.tags)),
            "scopes": sorted({o.scope for o in origins_from(self.provenance)}),
            "date": self.provenance.get("activity_date", ""),
            "temporal_scope": self.provenance.get("temporal_scope", ""),
            "sensitivity": self.sensitivity if self.sensitivity != "normal" else "",
            "file": [self.path, self.start_line, self.end_line] if self.source == "file" else [],
        }
        if not any(attribution.values()):
            return body
        return hashlib.sha256(json.dumps([body, attribution], sort_keys=True, ensure_ascii=False).encode()).hexdigest()


class RetrievalPlan(BaseModel):
    """检索规划：轻量 LLM 对"该查什么"的结构化决策（被动召回的驱动计划）。

    由 MemoryRetriever 产出、异步深探消费——放在类型层供双方共享，
    规划逻辑归 retriever，执行归 probe。
    """

    queries: List[str] = Field(default_factory=list)
    """互补检索查询（1-3 条），首条为主查询。"""

    time_sensitive: bool = False
    """检索规划判断是否需要事件时间与近期变化加权。"""

    entities: List[str] = Field(default_factory=list)
    """对话中提及的实体名（人名/称呼/项目/话题），用于图谱解析与定向检索。"""

    deep_needed: bool = False
    """是否需要异步深度检索（关系类问题 / 多实体交叉 / 明确回忆过去）。"""

    rationale: str = ""
    """规划依据（审计用，不注入上下文）。"""

    node_keys: List[str] = Field(default_factory=list)
    """entities 解析到的图谱节点 key（运行期产物，非 LLM 输出）。"""

    node_labels: List[str] = Field(default_factory=list)
    """对应节点的人类可读名称；Cognee 定向检索使用完整 node_keys。"""


_WHITESPACE_RE = re.compile(r"\s+")


def normalized_content_key(snippet: str) -> str:
    """完整摘录的归一化键，避免共同前缀掩盖后文的相反结论。"""
    return _WHITESPACE_RE.sub("", snippet or "")


def excerpt(text: str, limit: int) -> str:
    """有界摘录明确标记截断，避免模型把片段误认为完整事实。"""
    return text if len(text) <= limit else text[:max(0, limit - 1)] + "…"
