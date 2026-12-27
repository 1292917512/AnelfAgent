"""读取同一文件句柄中的正文，按完整行定位有界窗口。

模型看到与原文件行号对应的文本，超长行走字符窗口，非自动识别的编码随续读位置返回。
Token 沿用行数、字符数和字节数上限，显式编码提示约增加数个 token。
缓存仅复用逐字符核对过的本地正文，不凭时间戳或大小推断内容相同。
"""

from __future__ import annotations

import codecs
import io
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path

from .scan import BINARY_SAMPLE_BYTES

_BLOCK = 128 * 1024
_SIGNATURES = {
    codecs.BOM_UTF32_LE: ("utf-32", "utf-32-le"),
    codecs.BOM_UTF32_BE: ("utf-32", "utf-32-be"),
    codecs.BOM_UTF16_LE: ("utf-16", "utf-16-le"),
    codecs.BOM_UTF16_BE: ("utf-16", "utf-16-be"),
    codecs.BOM_UTF8: ("utf-8-sig", "utf-8"),
}


class BinaryContent(ValueError):
    """采样含 NUL 且没有 Unicode 文本字节序标记。"""


def _text_format(sample: bytes, encoding: str) -> tuple[str, bytes]:
    """签名优先于指定编码，先识别与 UTF-16 LE 共享前两字节的 UTF-32 LE。"""
    for signature, (decoder, _) in _SIGNATURES.items():
        if sample.startswith(signature):
            return decoder, signature
    codec = codecs.lookup(encoding).name
    return ("utf-8" if codec == "utf-8-sig" else codec), b""


def encoding_argument(encoding: str) -> str:
    """返回继续读取同一文件所需的显式编码参数。"""
    return "" if encoding in {"utf-8", "utf-8-sig", "utf-16", "utf-32"} else f', encoding="{encoding}"'


@dataclass(frozen=True)
class TextDocument:
    """写入前严格解码的原文。只对匹配视图规整换行，未编辑区段保留原样。"""

    raw: str = ""
    encoding: str = "utf-8"
    signature: bytes = b""
    original_size: int | None = None

    @classmethod
    def load(cls, path: str, encoding: str) -> TextDocument:
        data = Path(path).read_bytes()
        codec, signature = _text_format(data[:4], encoding)
        doc = cls(data.decode(codec), codec, signature, len(data))
        if not signature and codec != "utf-8" and doc.encode(doc.raw) != data:
            raise UnicodeError("无法按所选编码无损还原原文件")
        return doc

    @cached_property
    def content(self) -> str:
        return self.raw.replace("\r\n", "\n")

    def format_insert(self, text: str) -> str:
        """只有新增文本沿用文件换行偏好。"""
        if "\r\n" in self.raw:
            return text.replace("\r\n", "\n").replace("\n", "\r\n")
        return text

    def encode(self, text: str) -> bytes:
        if self.signature:
            return self.signature + text.encode(_SIGNATURES[self.signature][1])
        data = text.encode(self.encoding)
        if self.encoding != "utf-8" and data.decode(self.encoding) != text:
            raise UnicodeError("新增文本无法按原编码无损表示")
        return data


def _blocks(stream: io.TextIOWrapper, *, block_size: int | None = None) -> Iterator[str]:
    """保留独立 CR，在块边界只暂存最后一个可能属于 CRLF 的字符。"""
    carry = ""
    while block := stream.read(block_size or _BLOCK):
        piece = carry + block
        carry = ""
        if piece.endswith("\r"):
            piece, carry = piece[:-1], "\r"
        yield piece.replace("\r\n", "\n")
    if carry:
        yield carry


def _verified_text(stream: io.TextIOWrapper, previous: str | None) -> str:
    """逐段核对前次正文，遇到变化后只拼接一次，不再整段解码剩余字节。"""
    blocks = _blocks(stream)
    if not previous:
        return "".join(blocks)
    position = 0
    for piece in blocks:
        if not previous.startswith(piece, position):
            return "".join([previous[:position], piece, *blocks])
        position += len(piece)
    return previous if position == len(previous) else previous[:position]


@contextmanager
def _open_text(
    path: str, encoding: str, *, check_binary: bool, errors: str,
) -> Iterator[tuple[io.TextIOWrapper, bool]]:
    """嗅探和解码使用同一文件。采样和大小只选择读取方式，不参与内容判等。"""
    with open(path, "rb") as source:
        sample = source.read(BINARY_SAMPLE_BYTES)
        encoding, signature = _text_format(sample, encoding)
        if check_binary and not signature and b"\x00" in sample:
            raise BinaryContent
        source.seek(0)
        with io.TextIOWrapper(source, encoding=encoding, errors=errors, newline="") as stream:
            yield stream, len(sample) == BINARY_SAMPLE_BYTES and not sample.isascii()


def read_text_with_metadata(
    path: str, encoding: str = "utf-8", *, check_binary: bool = False, previous: str | None = None,
) -> tuple[str, str, str]:
    """返回规范化正文及其解码、换行方式。"""
    with _open_text(path, encoding, check_binary=check_binary, errors="replace") as (stream, multibyte):
        verify = previous is not None and len(previous) >= _BLOCK
        if verify or (multibyte and os.fstat(stream.fileno()).st_size >= _BLOCK):
            content = _verified_text(stream, previous)
        else:
            content = stream.read().replace("\r\n", "\n")
        eol = "CRLF" if "\r\n" in (stream.newlines or ()) else "LF"
        return content, stream.encoding, eol


def read_fragment(path: str, encoding: str, start: int, stop: int) -> str:
    """按 read_file 的字符坐标核对片段，不保留窗口以外的正文，不登记读取。"""
    pieces: list[str] = []
    offset = 0
    with _open_text(path, encoding, check_binary=True, errors="strict") as (stream, _):
        for block in _blocks(stream, block_size=min(_BLOCK, stop + 1)):
            if offset + len(block) > start:
                pieces.append(block[max(0, start - offset):stop - offset])
            offset += len(block)
            if offset >= stop:
                break
    return "".join(pieces)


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
