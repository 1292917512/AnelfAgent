"""流式终端文本。过滤光标和标题控制串，保留换行、未结束的提示与有界的未读内容。

模型可见：只有显式读取才返回新增输出，溢出时量化丢弃的字符数。
Token：重复读取不回放历史，进度行原位更新，每次按调用预算截取。
缓存：只用于工具回执，不参与提示前缀。
"""

from __future__ import annotations

import re

# 单次扫描普通文本块；CSI 可跨读取，OSC/DCS 的内容不应进入日志或模型输入。
_PLAIN = re.compile(r"[^\x00-\x08\x0b-\x1f\x7f-\x9f]+")
_CSI = re.compile(r"[ -?]*[@-~]")
_END = re.compile(r"\x07|\x1b\\|\x9c")


class TerminalOutput:
    """单消费者增量缓冲。每次取走后立即释放，读取之外的状态不接触输出原文。"""

    def __init__(self, capacity: int = 65536) -> None:
        self._capacity = capacity
        self._text = ""
        self._mode = ""
        self._cr = False
        self._dropped = 0

    def __len__(self) -> int:
        return len(self._text)

    def feed(self, chunk: str) -> bool:
        """接收一段终端数据。跨块保留控制序列的解析状态，不累积其载荷。"""
        pos = 0
        changed = False
        chunk = chunk.replace("\r\n", "\n")
        while pos < len(chunk):
            if self._mode == "string":
                end = _END.search(chunk, pos)
                if end is None:
                    if chunk.endswith("\x1b"):
                        self._mode = "end"
                    break
                pos = end.end()
                self._mode = ""
                continue
            if self._mode == "end":
                self._mode = "string"
                if chunk[pos] == "\\":
                    self._mode = ""
                    pos += 1
                continue
            if self._mode == "csi":
                seq = _CSI.match(chunk, pos)
                if seq is None:
                    # 截断的控制序列可以跨块；遇到换行等非法字符则恢复文本处理。
                    invalid = re.search(r"[^ -?]", chunk[pos:])
                    if invalid:
                        self._mode = ""
                        pos += invalid.start()
                        continue
                    break
                pos = seq.end()
                self._mode = ""
                continue
            ch = chunk[pos]
            pos += 1
            if self._mode == "escape":
                self._mode = ("csi" if ch == "[" else "string" if ch in "]P^_X"
                              else "escape" if " " <= ch <= "/" else "")
            elif ch == "\x1b":
                self._mode = "escape"
            elif ch == "\x9b":
                self._mode = "csi"
            elif ch in "\x90\x9d\x9e\x9f":
                self._mode = "string"
            elif ch == "\r":
                self._cr = True
            elif ch == "\b":
                if self._text and not self._text.endswith("\n"):
                    self._text = self._text[:-1]
            elif match := _PLAIN.match(chunk, pos - 1):
                part = match.group()
                pos = match.end()
                if self._cr and not part.startswith("\n"):
                    self._text = self._text[:self._text.rfind("\n") + 1]
                self._cr = False
                self._text += part
                if len(self._text) > self._capacity:
                    self._dropped += len(self._text) - self._capacity
                    self._text = self._text[-self._capacity:]
                changed = True
        return changed

    def take(self, limit: int) -> tuple[str, int]:
        """按顺序消费未读文本及上次读取后因容量溢出被丢弃的数量。"""
        text, dropped = self._text[:limit], self._dropped
        self._text, self._dropped = self._text[len(text):], 0
        return text, dropped
