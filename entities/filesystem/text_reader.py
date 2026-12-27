"""读取同一文件句柄中的正文，按完整行定位有界窗口。

模型看到与原文件行号对应的文本，超长行仍走字符窗口。
Token 沿用行数、字符数和字节数上限，读取过程不产生模型调用。
缓存仅复用逐字符核对过的本地正文，不凭时间戳或大小推断内容相同。
"""

from __future__ import annotations

import io

from .scan import BINARY_SAMPLE_BYTES

_BLOCK = 128 * 1024


class BinaryContent(ValueError):
    """采样含 NUL 且没有 UTF-16 字节序标记。"""


def _verified_text(stream: io.TextIOWrapper, previous: str) -> str:
    """复读时逐段比较，发现差异只重建一次正文。保留独立 CR 和跨块 CRLF 的原有语义。"""
    position = 0
    carry = ""
    while True:
        block = stream.read(_BLOCK)
        piece = carry + block
        carry = ""
        if block and piece.endswith("\r"):
            piece, carry = piece[:-1], "\r"
        piece = piece.replace("\r\n", "\n")
        if not previous.startswith(piece, position):
            tail = (carry + stream.read()).replace("\r\n", "\n")
            return "".join((previous[:position], piece, tail))
        position += len(piece)
        if not block:
            return previous if position == len(previous) else previous[:position]


def read_text_with_metadata(
    path: str, encoding: str = "utf-8", *, check_binary: bool = False, previous: str | None = None,
) -> tuple[str, str, str]:
    """读取规范化正文、编码和换行风格，嗅探、解码和核对使用同一文件。"""
    with open(path, "rb") as source:
        sample = source.read(BINARY_SAMPLE_BYTES if check_binary else 2)
        if sample.startswith((b"\xff\xfe", b"\xfe\xff")):
            encoding = "utf-16"
        elif check_binary and b"\x00" in sample:
            raise BinaryContent
        source.seek(0)
        with io.TextIOWrapper(source, encoding=encoding, errors="replace", newline="") as stream:
            if previous is not None and len(previous) >= _BLOCK:
                content = _verified_text(stream, previous)
            else:
                content = stream.read().replace("\r\n", "\n")
            eol = "CRLF" if "\r\n" in (stream.newlines or ()) else "LF"
    return content, encoding, eol


def line_start(content: str, line: int, total: int) -> int:
    """按一基行号定位字符起点。近尾从后找，远处二分统计换行，避免创建前面所有行。"""
    if not 1 <= line <= total:
        raise ValueError("行号超出正文范围")
    before = line - 1
    after = total - line + 1
    left, right = 0, len(content)
    if after < before and after <= 64:
        for _ in range(after):
            right = content.rfind("\n", 0, right)
        return right + 1
    while before > 64 and left + 1 < right:
        mid = (left + right) // 2
        count = content.count("\n", left, mid)
        if count >= before:
            right = mid
        else:
            before -= count
            left = mid
    for _ in range(before):
        left = content.find("\n", left, right) + 1
    return left


def line_window(content: str, start: int, *, lines: int, width: int, chars: int, max_bytes: int) -> tuple[str, int]:
    """只枚举展示范围内的完整行。行数为零表示第一行已经超出预算。"""
    end, used = start, 0
    for index in range(lines):
        pos = end + int(index > 0)
        stop = content.find("\n", pos, pos + width + 1)
        if stop == -1:
            stop = len(content)
        if stop - pos > width or stop - start > chars:
            return content[start:end], index
        used += int(index > 0) + (stop - pos if content.isascii() else len(content[pos:stop].encode("utf-8")))
        if used > max_bytes:
            return content[start:end], index
        end = stop
    return content[start:end], lines
