"""Shell 会话状态 — 每 scope 的 cwd 持久化与超限输出落盘。

设计语义：
- 每条命令在独立进程中执行（无持久 shell），但工作目录跨命令持久
- POSIX 通过 pwd -P 捕获，Windows 在 CMD 命令成功后通过 cd 捕获
- cwd 漂出 workspace 或被删除时自动重置并附注
- 模型可见输出有上限，超限完整输出落盘，返回预览 + 路径
"""

from __future__ import annotations

import os
import shlex
import tempfile
from typing import Optional

from core.command import decode_command_output
from core.log import log
from core.shell_env import DEFAULT_SHELL
from entities._working_dirs import DirectoryCursor, WorkingDirectories

from .paths import check_sandbox

# 模型可见输出上限（默认 30000 字符）
MAX_OUTPUT_CHARS = 30000
# 落盘预览大小（2KB）
PREVIEW_CHARS = 2048

_cwds = WorkingDirectories()


def begin_command() -> DirectoryCursor:
    """仅对需要持久化目录的前台命令登记派发。"""
    return _cwds.begin()


def get_cwd(workspace_root: str, scope: str = "", sandbox: bool = True) -> str:
    """获取当前 scope 的 shell 工作目录（默认 workspace 根）。

    sandbox 开启时，目录失效或漂出 workspace 自动重置；关闭时仅检查目录存在。
    """
    root = os.path.abspath(workspace_root)
    cursor = _cwds.current(scope or None)
    cwd = cursor.path or root
    drifted = sandbox and not check_sandbox(cwd, root)
    if drifted or not os.path.isdir(cwd):
        cwd = root
        _cwds.confirm(cursor, cwd)
    return cwd


def set_cwd(cwd: str, workspace_root: str, scope: str = "", sandbox: bool = True,
            *, cursor: DirectoryCursor | None = None) -> bool:
    """记录命令执行后的 cwd。漂出约束范围时重置，返回是否被重置。"""
    cursor = cursor or _cwds.begin(scope or None)
    root = os.path.abspath(workspace_root)
    cwd = os.path.abspath(cwd)
    drifted = sandbox and not check_sandbox(cwd, root)
    reset = drifted or not os.path.isdir(cwd)
    return _cwds.confirm(cursor, root if reset else cwd) and reset


def wrap_command_capture_pwd(command: str, shell: str = DEFAULT_SHELL) -> tuple[str, str]:
    """在命令尾部追加 pwd 捕获，返回 (包装后的命令, pwd 临时文件路径)。

    CMD 用 && 保留失败码，不能用无条件的 & cd 覆盖原状态。
    """
    fd, pwd_file = tempfile.mkstemp(prefix="anelf_pwd_", suffix=".txt")
    os.close(fd)
    if shell == "cmd":
        return f'{command}&&"%COMSPEC%" /d /u /c cd >"{pwd_file}"', pwd_file
    if shell in {"powershell", "pwsh"}:
        dest = pwd_file.replace("'", "''")
        return (
            f"{command}\n$__anelf_ok = $?\n"
            "if (-not $__anelf_ok) { if ($LASTEXITCODE) { exit $LASTEXITCODE }; exit 1 }\n"
            "if ($PWD.Provider.Name -eq 'FileSystem') { "
            f"[IO.File]::WriteAllText('{dest}', $PWD.ProviderPath) }}\nexit 0", pwd_file,
        )
    wrapped = (
        f"{command}\n"
        f"__anelf_ec=$?\n"
        f"pwd -P > {shlex.quote(pwd_file)}\n"
        f"exit $__anelf_ec"
    )
    return wrapped, pwd_file


def read_captured_pwd(pwd_file: str, shell: str = DEFAULT_SHELL) -> Optional[str]:
    """读取捕获的 pwd 并清理临时文件。"""
    try:
        with open(pwd_file, "rb") as f:
            data = f.read(65538)
            if len(data) > 65536:
                return None
            text = data.decode("utf-16-le", errors="replace") if shell == "cmd" else decode_command_output(data)
            return text.rstrip("\r\n") or None
    except OSError:
        return None
    finally:
        try:
            os.unlink(pwd_file)
        except OSError:
            log("read_captured_pwd 异常已忽略", "DEBUG")


def output_directory(workspace_root: str) -> str:
    """获取可写入的工具结果目录，拒绝目录联接将内容转送到工作区外。"""
    out_dir = os.path.join(os.path.abspath(workspace_root), ".tool-results")
    if not check_sandbox(out_dir, workspace_root):
        raise PermissionError("工具输出目录超出 workspace")
    os.makedirs(out_dir, exist_ok=True)
    return out_dir


def persist_output(output: str, workspace_root: str) -> str:
    """把超限输出落盘到 workspace/.tool-results/，返回文件路径。"""
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="", delete=False,
                                     prefix="shell-", suffix=".txt", dir=output_directory(workspace_root)) as f:
        f.write(output)
        return f.name
