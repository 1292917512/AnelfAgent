"""非交互 SSH 的有界双流读取。按字节保留首尾，移除目录标记后按字符控制回执。"""

from __future__ import annotations

import asyncio
import codecs

import asyncssh


def _has_decode_anomaly(text: str) -> bool:
    """检测 GBK 被误作 UTF-8 解码的典型特征。

    GBK 字节对常为合法 UTF-8 双字节序列，解码结果是希腊/西里尔/希伯来/
    亚美尼亚字母区的"伪文字"——shell 输出几乎不会合法出现这些区段，
    连续出现即误判信号（阈值 2 容忍个别合法的数学符号等）。
    """
    suspect = 0
    for ch in text:
        code = ord(ch)
        if code == 0xFFFD or 0x0370 <= code <= 0x05FF:
            suspect += 1
            if suspect >= 2:
                return True
    return False


def decode_remote_text(data: bytes | str | None) -> str:
    """智能解码远端输出，矫正 Windows GBK 代码页中文乱码。

    执行通道以 encoding=None 收发原始字节（asyncssh 的连接级 utf-8/replace
    会在 GBK 字节对上静默产出希腊字母乱码，信息不可恢复，故解码在本地做）：
    utf-8 严格解码成功且无乱码特征直接采用；否则尝试 GB18030（GBK 超集，
    覆盖 Windows 中文代码页）；两路均不可用回退 utf-8/replace。
    utf-8 解码失败时仅在 GB18030 结果确实含 CJK 才采信（GB18030 编码空间
    过于宽松，任意二进制都能"解码"成功）。
    """
    if data is None or isinstance(data, str):
        return data or ""
    if not data:
        return ""
    text: str | None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        text = None
    if text is not None and not _has_decode_anomaly(text):
        return text
    try:
        gbk_text: str | None = data.decode("gb18030")
    except UnicodeDecodeError:
        gbk_text = None
    if gbk_text is not None and not _has_decode_anomaly(gbk_text):
        if text is not None or any("\u4e00" <= ch <= "\u9fff" for ch in gbk_text):
            return gbk_text
    return text if text is not None else data.decode("utf-8", errors="replace")


class OutputWindow:
    """保留首段与滚动尾段，尾段给目录标记及多字节字符预留空间。"""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self._head = bytearray()
        self._tail = bytearray()
        self._dropped = False

    async def read(self, stream: asyncssh.SSHReader[bytes]) -> None:
        head_size = self.limit * 2
        tail_size = head_size + 16384
        while chunk := await stream.read(32768):
            take = max(0, head_size - len(self._head))
            self._head.extend(chunk[:take])
            self._tail.extend(chunk[take:])
            if len(self._tail) > tail_size:
                self._dropped = True
                del self._tail[:-tail_size]

    def decode(self) -> str:
        """完整流复用远端编码识别。中间丢失时分别对齐首尾，避免拼出错误的多字节字符。"""
        if not self._dropped:
            return decode_remote_text(bytes(self._head + self._tail))
        head, tail = bytes(self._head), bytes(self._tail)
        try:
            first = codecs.getincrementaldecoder("utf-8")().decode(head)
            start = 0
            while start < min(3, len(tail)) and tail[start] & 0xC0 == 0x80:
                start += 1
            return first + tail[start:].decode("utf-8")
        except UnicodeDecodeError:
            # GB18030 首尾各自可能跨越 1~4 字节；只在可严格解码时沿用该编码。
            try:
                first = codecs.getincrementaldecoder("gb18030")().decode(head)
            except UnicodeDecodeError:
                return decode_remote_text(head) + decode_remote_text(tail)
            for start in range(4):
                try:
                    return first + tail[start:].decode("gb18030")
                except UnicodeDecodeError:
                    continue
            return decode_remote_text(head) + decode_remote_text(tail)

    def preview(self, text: str) -> tuple[str, bool]:
        if not self._dropped and len(text) <= self.limit:
            return text, False
        gap = "\n…（中间输出已省略）…\n"
        head = (self.limit - len(gap)) // 2
        tail = self.limit - head - len(gap)
        return text[:head] + gap + text[-tail:], True


async def drain_output(process: asyncssh.SSHClientProcess[bytes], stdout: OutputWindow, stderr: OutputWindow) -> None:
    """并发排空两条流，任何异常或取消都收束读任务，退出码以通道关闭为准。"""
    readers = (asyncio.create_task(stdout.read(process.stdout)), asyncio.create_task(stderr.read(process.stderr)))
    try:
        await asyncio.gather(*readers)
        await process.wait_closed()
    finally:
        for reader in readers:
            if not reader.done():
                reader.cancel()
        await asyncio.gather(*readers, return_exceptions=True)
