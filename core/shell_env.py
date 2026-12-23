"""Shell 子进程环境变量卫生 — 子进程环境注入策略。

给工具发起的 shell 命令注入一组"面向脚本"的环境变量，避免两个常见事故：
- ANSI 色码混进输出（NO_COLOR / TERM=dumb / COLORTERM=""）——浪费 token
  且干扰模型解析；
- pager 在管道下等待输入（PAGER/GIT_PAGER/GH_PAGER=cat）——无 tty 时 less
  挂起直到超时被杀，整个输出丢失。
统一 UTF-8 locale 消除工具在 ASCII locale 下的解码警告与编码错误。

用户显式设置的同名变量优先（env.update 在前、本模块补缺在后）。
"""

from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass
from typing import Dict

# 注入的环境变量（强制集）
_SHELL_ENV_DEFAULTS: Dict[str, str] = {
    "NO_COLOR": "1",
    "TERM": "dumb",
    "COLORTERM": "",
    "PAGER": "cat",
    "GIT_PAGER": "cat",
    "GH_PAGER": "cat",
    "LANG": "C.UTF-8",
    "LC_CTYPE": "C.UTF-8",
    "LC_ALL": "C.UTF-8",
}


def shell_env_defaults() -> Dict[str, str]:
    """返回卫生变量的副本（调用方先并入自身 env，再以此补缺，用户值优先）。"""
    values = dict(_SHELL_ENV_DEFAULTS)
    if sys.platform == "darwin":
        values.update(LANG="en_US.UTF-8", LC_CTYPE="en_US.UTF-8", LC_ALL="en_US.UTF-8")
    return values


def shell_environment(overrides: dict[str, str] | None = None) -> dict[str, str]:
    """使用宿主环境；macOS 图形启动时仅在 PATH 尾部补入实际存在的包管理器目录。"""
    env = {**shell_env_defaults(), **os.environ, **(overrides or {})}
    if sys.platform == "darwin" and not (overrides and "PATH" in overrides):
        paths = env.get("PATH", os.defpath).split(os.pathsep)
        for path in ("/opt/homebrew/bin", "/usr/local/bin"):
            if path not in paths and os.path.isdir(path):
                paths.append(path)
        env["PATH"] = os.pathsep.join(paths)
    return env


@dataclass(frozen=True, slots=True)
class Shell:
    """仅选择可用的解释器。命令为单独参数，不重新解析或拼接用户参数。"""

    name: str
    executable: str

    def command(self, script: str) -> str | list[str]:
        if self.name == "cmd":
            # 让 subprocess 按 Windows shell 规则传输整条命令，避免按 C argv 转义。
            return script
        if self.name in {"powershell", "pwsh"}:
            return [self.executable, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script]
        return [self.executable, "-c", script]


DEFAULT_SHELL = "cmd" if os.name == "nt" else "sh"


def resolve_shell(name: str = "", *, interactive: bool = False) -> Shell:
    """默认一次性命令保留系统语义；交互时优先沿用支持的用户登录 shell。"""
    name = name.strip().lower()
    supported = ("cmd", "powershell", "pwsh") if os.name == "nt" else ("sh", "bash", "zsh", "pwsh")
    if not name and interactive:
        login = os.path.basename(os.environ.get("SHELL", ""))
        if login in supported:
            name = login
        elif sys.platform == "darwin":
            name = "zsh"
    name = name or DEFAULT_SHELL
    if name not in supported:
        raise ValueError(f"本机不支持 {name}，可选解释器为 {', '.join(supported)}（需已安装）")
    if name == "cmd":
        return Shell(name, os.environ.get("COMSPEC") or os.path.join(os.environ["SystemRoot"], "System32", "cmd.exe"))
    if name == "sh":
        return Shell(name, "/bin/sh")
    executable = shutil.which(name, path=shell_environment().get("PATH"))
    if not executable:
        raise FileNotFoundError(f"本机找不到解释器 {name}，命令未启动")
    return Shell(name, executable)
