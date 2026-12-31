"""原生向量索引的持久化身份与写入校验，各数据卷独立绑定。

模型可见：来源不明或不兼容的向量不参与混排，仍可获得全文和标签证据。
Token 影响：用户确认来源后只在 SQLite 内核对维度，不发起模型探测或自动重建。
缓存影响：向量复用须同时匹配空间和维度，不改变对话前缀。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlsplit

import aiosqlite


@dataclass(frozen=True, slots=True)
class VectorSpace:
    """模型身份与实测维度分离，未声明维度时允许后续实测确认。"""

    key: str
    dims: int = 0

    @classmethod
    def from_model(cls, provider: str, model: str, endpoint: str, mode: str, dims: int = 0) -> VectorSpace:
        # 只持久化指纹。地址不含用户、密码、查询参数、片段，名称别名与生成参数不参与身份。
        parts = urlsplit(endpoint.strip())
        address = (parts.scheme, parts.netloc.rsplit("@", 1)[-1].lower(), parts.path.rstrip("/"))
        fields = (provider, model, address, mode)
        return cls(hashlib.sha256(json.dumps(fields).encode()).hexdigest(), dims)

    def compatible(self, other: VectorSpace) -> bool:
        return self.key == other.key and (not self.dims or not other.dims or self.dims == other.dims)


class VectorSource(Protocol):
    @property
    def vector_space(self) -> VectorSpace | None: ...


class QueryVector(list[float]):
    """保留查询发出时的空间，防止在途向量被当成切换后的查询。"""

    def __init__(self, values: list[float], space: VectorSpace) -> None:
        super().__init__(values)
        self.space = VectorSpace(space.key, len(values))


@dataclass(frozen=True, slots=True)
class VectorBatch:
    space: VectorSpace
    generation: int


_MANUAL = VectorSpace("manual")
_UNKNOWN = VectorSpace("unknown")


def vector_sizes(table: str, column: str, *, dims: str = "") -> str:
    """由卷声明固定表列。只读二进制长度，缓存另核对已声明的维度。"""
    size = f"length({column})"
    valid = f"typeof({column})='blob'"
    if dims:
        valid += f" AND ({dims} IS NULL OR {dims}*4={size})"
    return f"SELECT CASE WHEN {valid} THEN {size} ELSE -1 END AS bytes FROM {table} WHERE {column} IS NOT NULL"


class VectorIndex:
    """一个 SQLite 卷共享一个空间。旧库需明确确认来源，清空只允许显式重建路径。"""

    def __init__(self, source: VectorSource | None = None) -> None:
        self._source = source
        self.stored: VectorSpace | None = None
        self._generation = 0
        self._legacy_sizes = ""

    async def load(self, db: aiosqlite.Connection, *sizes: str) -> None:
        await db.execute("""CREATE TABLE IF NOT EXISTS embedding_space(
            id INTEGER PRIMARY KEY CHECK(id=1), fingerprint TEXT NOT NULL, dims INTEGER NOT NULL
        )""")
        row = await (await db.execute("SELECT fingerprint, dims FROM embedding_space WHERE id=1")).fetchone()
        self._legacy_sizes = ""
        if row:
            valid = isinstance(row[0], str) and bool(row[0]) and isinstance(row[1], int) and row[1] > 0
            self.stored = VectorSpace(row[0], row[1]) if valid else _UNKNOWN
        else:
            # 启动只检查是否存在，完整核验留给用户明确发起的复用操作。
            query = " UNION ALL ".join(sizes)
            existing = await (await db.execute(f"SELECT 1 FROM ({query}) LIMIT 1")).fetchone()
            self.stored = _UNKNOWN if existing else None
            if existing:
                self._legacy_sizes = query

    @property
    def active(self) -> VectorSpace | None:
        return self._source.vector_space if self._source is not None else None

    def _accepts(self, space: VectorSpace) -> bool:
        stored = self.stored
        if stored is None:
            return True
        if stored is _UNKNOWN:
            return self._source is None and space.key == _MANUAL.key
        return stored.compatible(space)

    def accepts(self, vector: list[float]) -> bool:
        """没有运行时模型的独立库可使用外部向量，但仍禁止跨已标注空间混排。"""
        current = self.active
        space = vector.space if isinstance(vector, QueryVector) else current or _MANUAL
        actual = VectorSpace(space.key, len(vector))
        if self.stored is None and self._source is not None:
            return False
        if not vector or not space.compatible(actual):
            return False
        if self._source is not None and (current is None or not current.compatible(actual)):
            return False
        return self._accepts(actual)

    @property
    def usable(self) -> bool:
        current = self.active
        if current is None:
            return self._source is None and self._accepts(_MANUAL)
        return self.stored is not None and self._accepts(current)

    def status(self) -> dict[str, object]:
        current, stored = self.active, self.stored
        if stored is None:
            state = "empty"
        elif stored is _UNKNOWN:
            state = "unverified"
        elif current is None:
            state = "unavailable"
        else:
            state = "ready" if stored.compatible(current) else "incompatible"
        status: dict[str, object] = {
            "state": state, "rebuild_required": state == "incompatible",
            "indexed_dims": stored.dims if stored and stored.dims else None,
            "current_dims": current.dims if current and current.dims else None,
        }
        if stored is _UNKNOWN and self._legacy_sizes and current:
            # 确认框绑定用户看到的模型和维度，不能在切换模型后沿用。
            target = f"{current.key}:{current.dims}:{self._legacy_sizes}"
            status["reuse_revision"] = hashlib.sha256(target.encode()).hexdigest()
        return status

    async def reuse(self, db: aiosqlite.Connection, revision: str) -> int:
        """调用方持有卷写事务。原子核对全部已有 float32 向量，只补写缺失的来源。"""
        current = self.active
        if current is None or not revision or self.status().get("reuse_revision") != revision:
            raise ValueError("向量模型或索引状态已变更，请刷新后重新确认")
        async with db.execute(
            "INSERT INTO embedding_space(id, fingerprint, dims) "
            f"SELECT 1, ?, MIN(bytes)/4 FROM ({self._legacy_sizes}) "
            "HAVING MIN(bytes)>0 AND MIN(bytes)=MAX(bytes) AND MIN(bytes)%4=0 "
            "AND (?=0 OR MIN(bytes)=?*4) ON CONFLICT(id) DO NOTHING RETURNING dims",
            (current.key, current.dims, current.dims),
        ) as cursor:
            result = await cursor.fetchone()
        if not result:
            raise ValueError("旧向量为空、格式异常、维度不一致或来源已绑定，已保留原数据")
        space = VectorSpace(current.key, int(result[0]))
        active = self.active
        if not active or not active.compatible(space):
            raise ValueError("核对期间向量模型或维度已变更，请重新确认")
        self.stored = space
        return space.dims

    def prepare(self, source: object) -> VectorBatch | None:
        """在取待办和调用模型前校验，旧索引不会反复消耗回填额度。"""
        identity = getattr(source, "vector_space", None)
        space = identity if isinstance(identity, VectorSpace) else _MANUAL
        current = self.active
        if self._source is not None and (current is None or not current.compatible(space)):
            return None
        if not self._accepts(space):
            return None
        return VectorBatch(space, self._generation)

    async def check_input(self, db: aiosqlite.Connection, vector: list[float]) -> None:
        """独立写入按配置中的空间声明，带来源的查询向量另核验其实际来源。"""
        space = vector.space if isinstance(vector, QueryVector) else self.active or _MANUAL
        batch = VectorBatch(space, self._generation)
        await self.bind(db, batch, len(vector))

    def writable(self, batch: VectorBatch, dims: int) -> bool:
        """持写锁核对结果。旧批次不可跨越显式重建，也不可改写已绑定的空间。"""
        space = VectorSpace(batch.space.key, dims)
        current = self.active
        return (dims > 0 and batch.generation == self._generation and batch.space.compatible(space)
                and (self._source is None or current is not None and current.compatible(space))
                and self._accepts(space))

    async def bind(self, db: aiosqlite.Connection, batch: VectorBatch, dims: int) -> None:
        """仅在成功更新原件的事务内绑定，期间发生切换时回滚本批次。"""
        if not self.writable(batch, dims):
            raise ValueError("向量与当前索引不兼容，请核对模型与维度或显式重建")
        space = VectorSpace(batch.space.key, dims)
        if self.stored is not None:
            return
        if space.key == _MANUAL.key:
            self.stored = _UNKNOWN
            return
        await db.execute("INSERT OR IGNORE INTO embedding_space VALUES(1,?,?)", (space.key, dims))
        row = await (await db.execute("SELECT fingerprint,dims FROM embedding_space WHERE id=1")).fetchone()
        if not row or tuple(row) != (space.key, dims):
            raise ValueError("向量空间已由其他写入者绑定，暂停本批回填")
        self.stored = space

    async def clear(self, db: aiosqlite.Connection, *, only_if_blocked: bool = False) -> None:
        """由所在卷的写事务调用。定向恢复在持锁后复核，避免旧页面清掉已经恢复的索引。"""
        if only_if_blocked and (self.active is None or self.status()["state"] not in {"unverified", "incompatible"}):
            raise ValueError("当前向量模型未就绪或索引已无需重建，请刷新检查")
        self._generation += 1
        await db.execute("DELETE FROM embedding_space")
        self.stored = None
