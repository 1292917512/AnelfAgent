"""嵌入响应的公共契约。批内位置与输入一一对应，批间共享维度。

模型可见：仅验证返回值，输入和顺序不变。
Token 影响：不增加请求或输入。
缓存影响：拒绝错误配对和不可存储的向量，不触碰对话前缀。
"""

from __future__ import annotations

from collections.abc import Mapping

from pydantic import BaseModel

_FLOAT32_MAX = 3.4028234663852886e38


class InvalidEmbedding(ValueError):
    """响应无法与输入安全配对，整批不可用。"""


def ordered_embeddings(rows: object, count: int, dimensions: int) -> list[list[float]]:
    """恢复输入顺序。仅整批无索引的协议允许按返回顺序配对。"""
    if not isinstance(rows, list) or len(rows) != count:
        raise InvalidEmbedding("向量数量与请求不一致")
    ordered: list[list[float]] = [[] for _ in range(count)]
    indexed: bool | None = None
    for position, row in enumerate(rows):
        if isinstance(row, BaseModel):
            row = dict(row)
        if not isinstance(row, Mapping):
            raise InvalidEmbedding("向量条目格式错误")
        index = row.get("index")
        if index is None:
            index = row.get("text_index")
        elif row.get("text_index") is not None and row["text_index"] != index:
            raise InvalidEmbedding("向量索引冲突")
        if indexed is None:
            indexed = index is not None
        if indexed != (index is not None):
            raise InvalidEmbedding("部分向量缺少索引")
        if index is None:
            index = position
        if type(index) is not int or not 0 <= index < count or ordered[index]:
            raise InvalidEmbedding("向量索引无效、重复或越界")
        vector = row.get("embedding")
        if not isinstance(vector, list) or not vector:
            raise InvalidEmbedding("向量为空或格式错误")
        dimensions = dimensions or len(vector)
        if len(vector) != dimensions:
            raise InvalidEmbedding("向量维度不一致")
        # 记忆、文件与向量索引均使用 float32。区间比较同时排除 NaN 和无穷大。
        if any(type(v) not in (float, int) or not -_FLOAT32_MAX <= v <= _FLOAT32_MAX for v in vector):
            raise InvalidEmbedding("向量含无效数值")
        ordered[index] = vector
    return ordered
