"""MemoryStore 共用纯函数助手：评分衰减、行转换、FTS/LIKE 查询构建。

本模块不依赖连接与子模块，仅供 connection / cognee_queue / file_index /
search / memory_store 门面共享，避免代码重复。
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
import time
from typing import Any, Dict, Optional

from ..memory_types import MemoryEntry, MemoryType
from ..memory_utils import unpack_embedding

# memories 表显式列名（避免 SELECT * 对顺序的依赖）
ACTIVITY_DAY_SQL = "CASE WHEN json_valid(metadata_json) THEN json_extract(metadata_json, '$.activity_date') END"

MEM_COLUMNS = (
    "id, type, content, source, importance, ts_ns, "
    "metadata_json, embedding_blob, tags_json, access_count, last_accessed_ns, "
    "migrated, version"
)

# 取中段避开模板首尾，索引只负责缩小范围，查询仍须比较完整正文。
CONTENT_KEY_SQL = "substr({value},max(1,length({value})/2-5),10)"

# 无向量列清单：评分/投影/遗忘扫描等不需要向量的路径使用，
# 避免逐行 unpack_embedding 的无效 IO 与 CPU
MEM_COLUMNS_NO_EMB = (
    "id, type, content, source, importance, ts_ns, "
    "metadata_json, tags_json, access_count, last_accessed_ns, "
    "migrated, version"
)


def tombstone_disclosure(sensitivity: str | None, gist: str, tags: list[str], reason: str) -> dict[str, Any]:
    """只有普通墓碑可披露梗概及可能含自由文本的标签、清理原因。"""
    level = sensitivity if sensitivity in ("normal", "private", "secret") else "unknown"
    if level == "normal":
        return {"sensitivity": level, "gist": gist, "tags": tags, "reason": reason}
    return {"sensitivity": level, "gist_withheld": True, "tags": [], "reason": ""}


def memory_query_source(*, include_archived: bool = False) -> str:
    """显式管理查询可穿透归档；普通召回仍只读取活跃表。"""
    if not include_archived:
        return "memories"
    # 归档表没有 migrated 列，补齐现有读取投影，不扩散存储迁移。
    archived_columns = MEM_COLUMNS.replace("migrated, version", "0 AS migrated, version")
    return (
        f"(SELECT {MEM_COLUMNS}, 0 AS archived_at_ns, '' AS archive_reason FROM memories "
        f"UNION ALL SELECT {archived_columns}, archived_at_ns, archive_reason FROM memories_archive)"
    )


def get_memory_config_value(field: str, default: Any = None) -> Any:
    """从 MindConfig 安全读取配置值。"""
    try:
        from agent.config import get_config_provider
        return getattr(get_config_provider().mind, field, default)
    except Exception:
        return default


def decay_half_life_hours() -> float:
    return max(1.0, float(get_memory_config_value("memory_time_decay_days", 30)) * 24)


def time_decay(
    ts: float,
    half_life_hours: Optional[float] = None,
    now: Optional[float] = None,
) -> float:
    """基于时间的衰减因子，越新越接近 1（艾宾浩斯式半衰期指数衰减）。"""
    if half_life_hours is None:
        half_life_hours = decay_half_life_hours()
    age_hours = ((time.time() if now is None else now) - ts) / 3600.0
    return 0.5 ** (max(0.0, age_hours) / half_life_hours)


def idf_tag_score(
    query_tags: list[str],
    memory_tags: list[str],
    tag_df: Dict[str, int],
    total_docs: int,
) -> float:
    """IDF 加权标签匹配分：命中标签的 IDF 和 / 查询标签的 IDF 和（0~1）。

    高频标签（如全局 user: 标签）区分度低、权重小；稀有标签（如某次事件的
    topic:）信息量高、权重大。查询标签不在统计中时按 0 文档计（最高权重）。
    """
    if not query_tags or not memory_tags:
        return 0.0
    mem_set = set(memory_tags)
    total = 0.0
    hits = 0.0
    for tag in query_tags:
        weight = math.log(1.0 + total_docs / (1.0 + tag_df.get(tag, 0)))
        total += weight
        if tag in mem_set:
            hits += weight
    return hits / total if total > 0 else 0.0


def frequency_boost(access_count: int, max_access: int) -> float:
    """访问频率归一化得分。"""
    if max_access <= 0:
        return 0.0
    return math.log(1 + access_count) / math.log(1 + max_access)


_DATED_PATH_RE = re.compile(r"(?:^|/)memory/(?:events/)?(\d{4})-(\d{2})-(\d{2})\.md$")
_HALF_LIFE_DAYS = 30


def file_temporal_decay(path: str, *, now: float | None = None) -> float:
    """文件级时间衰减：常青文件不衰减，memory/events/YYYY-MM-DD.md 按日期衰减。"""
    normalized = path.replace("\\", "/").lstrip("./")
    if normalized in ("MEMORY.md", "memory.md"):
        return 1.0
    if normalized.startswith("memory/") and not _DATED_PATH_RE.search(normalized):
        return 1.0
    m = _DATED_PATH_RE.search(normalized)
    if m:
        try:
            from datetime import datetime, timezone
            file_date = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=timezone.utc)
            return time_decay(file_date.timestamp(), _HALF_LIFE_DAYS * 24, now)
        except (ValueError, OverflowError):
            pass
    return 1.0


# temporal_scope 的合法取值（写入侧 auto_capture/memorize 已校验）
_TEMPORAL_STATE = "state"
_TEMPORAL_EPISODE = "episode"


def _temporal_reference_ts(metadata: Dict[str, Any], timestamp: float) -> float:
    """时间语义基准时刻：优先事件发生日（activity_date），缺省回落写入时刻。"""
    raw = str((metadata or {}).get("activity_date", "") or "")
    if raw:
        try:
            from datetime import datetime
            return datetime.strptime(raw[:10], "%Y-%m-%d").timestamp()
        except ValueError:
            pass
    return timestamp


def temporal_is_past(metadata: Dict[str, Any], timestamp: float, now: Optional[float] = None) -> bool:
    """state/episode 类记忆是否已越过"当前有效"窗口（pattern 永不过期）。

    state（持续状态）超期 = 状态大概率已变（出差回来了、计划结束了）；
    episode（一次性事件）超期 = 事件已成往事。两者都应按过去时表述，
    而非从记忆里消失——遗忘曲线与 importance 衰减负责淘汰，时间语义
    只负责"怎么说"与检索降权。
    """
    scope = str((metadata or {}).get("temporal_scope", "") or "")
    if scope == _TEMPORAL_STATE:
        ttl_days = int(get_memory_config_value("memory_state_past_days", 7) or 7)
    elif scope == _TEMPORAL_EPISODE:
        ttl_days = int(get_memory_config_value("memory_episode_past_days", 3) or 3)
    else:
        return False
    ref = _temporal_reference_ts(metadata, timestamp)
    if ref <= 0:
        return False
    age_days = ((now or time.time()) - ref) / 86400.0
    return age_days > max(0, ttl_days)


def temporal_weight(metadata: Dict[str, Any], timestamp: float, now: Optional[float] = None) -> float:
    """超期 state/episode 的检索降权系数（未过期/无时间语义恒 1.0）。

    过期状态不应再以"现状"的权重被召回（用户已离开上海就别再说他在上海），
    但相关查询时仍可低权命中（聊往事时用得上）。
    """
    if temporal_is_past(metadata, timestamp, now=now):
        try:
            weight = float(get_memory_config_value("memory_temporal_expired_weight", 0.5))
        except (TypeError, ValueError):
            weight = 0.5
        return min(1.0, max(0.0, weight))
    return 1.0


def compute_effective_score(entry: MemoryEntry, now: Optional[float] = None) -> float:
    """计算记忆的有效分：importance × 时间衰减 × 访问强化。

    有效分模拟人脑遗忘曲线：重要性是基础，时间推移衰减，
    频繁访问的记忆获得强化抵抗遗忘。permanent 永远返回 1.0（不遗忘）。
    时间衰减项与检索评分共用 time_decay（同一半衰期配置，单一实现）。
    """
    if entry.memory_type == MemoryType.PERMANENT:
        return 1.0
    now = now or time.time()
    decay = time_decay(entry.timestamp, now=now)
    reinforcement = 1.0 + math.log1p(entry.access_count) * 0.15
    return entry.importance * decay * reinforcement


def row_to_entry(row: Any, *, with_embedding: bool = True) -> MemoryEntry:
    """将数据库行转换为 MemoryEntry（按列名访问，不依赖列顺序）。

    with_embedding=False 时跳过向量解包（配合 MEM_COLUMNS_NO_EMB 查询）。
    """
    embedding = None
    if with_embedding:
        embedding = unpack_embedding(row["embedding_blob"]) if row["embedding_blob"] else None
    tags: list[str] = []
    access_count = 0
    last_accessed = 0.0
    try:
        tags = json.loads(row["tags_json"]) if row["tags_json"] else []
    except (json.JSONDecodeError, TypeError, KeyError):
        pass
    try:
        access_count = row["access_count"] or 0
    except (TypeError, KeyError):
        pass
    try:
        last_accessed = (row["last_accessed_ns"] or 0) / 1e9
    except (TypeError, KeyError):
        pass
    version = 1
    try:
        version = int(row["version"] or 1)
    except (TypeError, KeyError, ValueError):
        pass

    return MemoryEntry(
        id=row["id"],
        memory_type=MemoryType(row["type"]),
        content=row["content"],
        source=row["source"],
        importance=row["importance"],
        timestamp=row["ts_ns"] / 1e9,
        metadata=json.loads(row["metadata_json"]) if row["metadata_json"] else {},
        embedding=embedding,
        tags=tags,
        access_count=access_count,
        last_accessed=last_accessed,
        version=version,
        archived_at=float(row["archived_at_ns"] or 0) / 1e9 if "archived_at_ns" in row.keys() else 0.0,
        archive_reason=str(row["archive_reason"] or "") if "archive_reason" in row.keys() else "",
    )


def entry_projection_payload(entry: MemoryEntry, memory_id: int) -> Dict[str, Any]:
    """构造 Cognee 投影负载（记忆字段快照）。"""
    return {
        "memory_id": memory_id,
        "type": entry.memory_type.value,
        "content": entry.content,
        "source": entry.source,
        "importance": entry.importance,
        "timestamp": entry.timestamp,
        "metadata": entry.metadata,
        "tags": entry.tags,
    }


def row_projection_payload(row: sqlite3.Row) -> dict[str, Any]:
    """同步、回填和覆盖审计共用同一份投影字段，无需加载或解包向量。"""
    return entry_projection_payload(row_to_entry(row, with_embedding=False), int(row["id"]))


def merged_redirect_target(metadata: Any) -> Optional[int]:
    """从条目 metadata 提取合并去向（merged_into 谱系），无合法去向返回 None。"""
    if not isinstance(metadata, dict):
        return None
    try:
        target = int(metadata.get("merged_into") or 0)
    except (TypeError, ValueError):
        return None
    return target or None


def parse_metadata_json(raw: Any) -> Dict[str, Any]:
    """容错解析 metadata_json 列（非法 JSON/空值归一为空字典）。"""
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


# 参与投影内容指纹的字段：投影文档的直接输入，不含 importance——
# importance 召回强化/松弛回归高频漂移但与图谱抽取无关，纳入会让
# 指纹跳过失效（24h 内 211 次此类"更新"曾把写盘配额打爆）
_PROJECTION_HASH_FIELDS = ("type", "content", "source", "metadata", "tags", "timestamp")


def projection_content_hash(payload: Dict[str, Any]) -> str:
    """计算投影负载的内容指纹（完整 SHA-256，含契约版本）。

    仅覆盖投影文档的稳定输入字段，canonical JSON 保证字典序无关；
    序列化失败返回空串，调用方以空串跳过判重（fail-open 为重投影）。
    """
    try:
        from ..projection import canonical_tags, projection_hash

        value = {field: payload.get(field) for field in _PROJECTION_HASH_FIELDS}
        value["tags"] = canonical_tags(value["tags"])
        return projection_hash(value)
    except (TypeError, ValueError):
        return ""


def build_fts_query(raw: str) -> Optional[str]:
    """构建 FTS5 查询：分词（jieba，降级 bigram）+ 短语引用，OR 组合。"""
    from .identifiers import literal_phrases
    from .tokenizer import tokenize_for_query

    tokens = tokenize_for_query(raw)
    tokens.extend(dict.fromkeys(literal_phrases(raw)))
    return " OR ".join(f'"{t}"' for t in tokens) or None


def extract_like_keywords(query: str) -> list[str]:
    """从查询中提取 LIKE 搜索关键词（中文按 2-4 字滑窗，英文按空格分词）。"""
    keywords: list[str] = []
    for word in query.split():
        cjk_chars = [ch for ch in word if '\u4e00' <= ch <= '\u9fff']
        if len(cjk_chars) >= 2:
            # 2-4 字滑窗，优先长片段
            step = 2 if len(cjk_chars) <= 4 else 3
            for i in range(0, len(cjk_chars) - step + 1, step):
                kw = "".join(cjk_chars[i:i + min(step + 1, len(cjk_chars) - i)])
                keywords.append(kw)
        elif len(word) >= 2:
            keywords.append(word)
    return keywords[:10]
