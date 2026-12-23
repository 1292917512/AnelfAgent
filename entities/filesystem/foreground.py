"""本机前台命令的输出呈现。Shell 和 Python 共用收束边界，不把长日志整体读入内存。

模型可见：短输出、长输出首尾和原文引用，停止时保留已收到的内容。
Token：沿用两路输出上限，预览每路最多约两千字符。
缓存：仅产生工具结果，执行期不修改上下文前缀。
"""

from __future__ import annotations

import codecs
import locale
import os
import tempfile
from typing import IO

from core import command as commands
from core.log import log

from .shell_state import MAX_OUTPUT_CHARS, PREVIEW_CHARS, output_directory


def _present(stream: IO[bytes], workspace: str, limit: int) -> tuple[str, str | None]:
    """只将超出回执预算的输出转存为 UTF-8。落盘失败仍保留真实首尾。"""
    stream.seek(0)
    sample = stream.read(4 * limit + 4)
    decoder: codecs.IncrementalDecoder
    try:
        decoder = codecs.getincrementaldecoder("utf-8-sig")()
        first = decoder.decode(sample)
    except UnicodeDecodeError:
        decoder = codecs.getincrementaldecoder(locale.getencoding())(errors="replace")
        first = decoder.decode(sample)
    # 后续块可能包含非文本输出，停止时最后一个字符也可能尚未写完。
    decoder.errors = "replace"
    if len(first) <= limit and len(sample) < 4 * limit + 4:
        return (first + decoder.decode(b"", final=True)).strip(), None

    half = min(limit, PREVIEW_CHARS) // 2
    total = len(first)
    head, tail = first[:half], first[-half:]
    saved: str | None = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="", delete=False, prefix="shell-",
                                         suffix=".txt", dir=output_directory(workspace)) as dest:
            saved = dest.name
            dest.write(first)
            while True:
                chunk = stream.read(65536)
                text = decoder.decode(chunk, final=not chunk)
                total += len(text)
                tail = (tail + text)[-half:]
                dest.write(text)
                if not chunk:
                    break
    except OSError as exc:
        log(f"命令完整输出保存失败: {exc}", "WARNING")
        if saved:
            try:
                os.unlink(saved)
            except OSError as error:
                log(f"命令输出残片清理失败: {error}", "DEBUG")
        size = stream.seek(0, os.SEEK_END)
        stream.seek(max(0, size - half * 4))
        tail = commands.decode_command_output(stream.read(half * 4))[-half:]
        return f"完整输出未能保存（共 {size} 字节）。首尾预览：\n{head}\n…\n{tail}", None
    return (f"<persisted-output>\n输出过大（{total} 字符），完整输出已保存到: {saved}\n"
            f"首尾预览:\n{head}\n…\n{tail}\n</persisted-output>\n可用 read_file 配合 offset/limit 查看。"), saved


def run_foreground(command: str | list[str], *, timeout: int, cwd: str, workspace: str,
                   stderr_limit: int = 2000) -> tuple[commands.CommandResult, dict[str, str]]:
    """子进程直接写入临时文件，避免管道阻塞；退出或超时后才读取有界快照。"""
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        result = commands.run_command(command, timeout_sec=timeout, cwd=cwd, strip_output=False,
                                      keep_partial_output=True, output_files=(stdout, stderr))
        out, out_path = _present(stdout, workspace, MAX_OUTPUT_CHARS)
        err, err_path = _present(stderr, workspace, stderr_limit)
    output = {"stdout": out or result.stdout, "stderr": err or result.stderr}
    if out_path:
        output["persisted"] = out_path
    if err_path:
        output["persisted_stderr"] = err_path
    return result, output
