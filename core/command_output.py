"""按字节游标或末尾字符数读取追加中的 UTF-8 文件，内存只随单次预算增长。"""

from __future__ import annotations

import codecs
import os
from typing import NamedTuple


class OutputSlice(NamedTuple):
    text: str
    offset: int
    size: int


def read_output(
    path: str, max_chars: int, *, offset: int = 0, tail: bool = False, complete: bool = False,
) -> OutputSlice:
    """只读一次长度快照。写入中保留未完码点，结束后对损坏的尾部也推进游标。"""
    if max_chars <= 0:
        raise ValueError("输出字符预算必须为正数")
    budget = 4 * (max_chars + 1)
    with open(path, "rb") as stream:
        size = stream.seek(0, os.SEEK_END)
        if not 0 <= offset <= size:
            offset = 0
        if tail:
            offset = max(offset, size - budget)
        stream.seek(offset)
        raw = stream.read(min(size - offset, budget))

    # surrogateescape 允许截断后无损还原原始字节偏移，包括 Windows 命令的非 UTF-8 输出。
    final = complete and offset + len(raw) >= size
    decoded, used = codecs.utf_8_decode(raw, "surrogateescape", final)
    if not tail and len(decoded) > max_chars:
        end = max_chars + int(decoded[max_chars - 1:max_chars + 1] == "\r\n")
        used = len(decoded[:end].encode("utf-8", "surrogateescape"))
    text = raw[:used].decode("utf-8", errors="replace").replace("\r\n", "\n")
    if tail:
        text = text[-max_chars:]
    return OutputSlice(text, offset + used, size)
