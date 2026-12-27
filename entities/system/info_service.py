"""系统信息服务 -- 系统、Python 环境、开发工具检测（不依赖 Qt）。"""

from __future__ import annotations

import asyncio
import os
import platform
import sys
from typing import Any, Dict, List

from core.command import get_tool_version, which_tool
from core.log import log
from core.shell_env import DEFAULT_SHELL, resolve_shell


def execution_shells() -> dict[str, str | None]:
    """复用命令与交互终端的解释器选择规则，不用宿主的 SHELL 推断工具行为。"""
    terminal: str | None
    try:
        terminal = resolve_shell(interactive=True).name
    except (FileNotFoundError, ValueError) as exc:
        log(f"默认交互解释器不可用: {exc}", "DEBUG")
        terminal = None
    return {"command_shell": DEFAULT_SHELL, "terminal_shell": terminal}


def get_system_info() -> Dict[str, Any]:
    """获取操作系统和硬件信息。"""
    info: Dict[str, Any] = {
        "os": platform.system(),
        "os_release": platform.release(),
        "architecture": platform.architecture()[0],
        "processor": platform.processor() or platform.machine(),
        "user": os.getenv("USER") or os.getenv("USERNAME") or "未知",
        "home": os.path.expanduser("~"),
        "shell": os.path.basename(os.environ.get("SHELL") or os.environ.get("COMSPEC", "")),
        **execution_shells(),
    }

    try:
        import psutil
        info["cpu_physical"] = psutil.cpu_count(logical=False)
        info["cpu_logical"] = psutil.cpu_count(logical=True)
        mem = psutil.virtual_memory()
        info["memory_total_gb"] = round(mem.total / (1024 ** 3), 1)
        info["memory_used_gb"] = round(mem.used / (1024 ** 3), 1)
        try:
            disk = psutil.disk_usage(sys.prefix)
            info["disk_total_gb"] = round(disk.total / (1024 ** 3), 1)
            info["disk_used_gb"] = round(disk.used / (1024 ** 3), 1)
        except Exception:
            log("get_system_info 异常已忽略", "DEBUG")
    except ImportError:
        log("get_system_info 异常已忽略", "DEBUG")

    return info


def get_python_info() -> Dict[str, Any]:
    """获取 Python 环境信息。"""
    in_venv = hasattr(sys, "real_prefix") or (
        hasattr(sys, "base_prefix") and sys.base_prefix != sys.prefix
    )
    return {
        "version": platform.python_version(),
        "implementation": platform.python_implementation(),
        "executable": sys.executable,
        "prefix": sys.prefix,
        "in_venv": in_venv,
        "venv_path": sys.prefix if in_venv else None,
        "sys_path": sys.path[:10],
    }


_DEV_TOOLS = {
    "Git": "git",
    "Python": "python",
    "pip": "pip",
    "Node.js": "node",
    "npm": "npm",
    "yarn": "yarn",
    "Docker": "docker",
    "curl": "curl",
    "wget": "wget",
    "VSCode": "code",
    "vim": "vim",
    "zsh": "zsh",
    "conda": "conda",
    "pipx": "pipx",
    "uv": "uv",
    "Bailian CLI": "bl",
}


def _probe_tool(name: str, command: str) -> Dict[str, Any]:
    """存在性按 PATH 判断，版本探测失败不抹去已确认的路径。"""
    entry: Dict[str, Any] = {"name": name, "command": command, "installed": False}
    if command == "bl":
        entry["install_url"] = "https://bailian.aliyun.com/cli/install.md"
    try:
        if path := which_tool(command):
            executable = os.path.abspath(path)
            entry.update(installed=True, path=executable)
            if version := get_tool_version(executable):
                entry["version"] = version
    except Exception as exc:
        log(f"工具探测失败 {command}: {exc}", "DEBUG")
    return entry


async def get_dev_tools() -> List[Dict[str, Any]]:
    """限制每次扫描的并发子进程数，按声明顺序返回本次 PATH 的结果。"""
    slots = asyncio.Semaphore(4)

    async def probe(name: str, command: str) -> Dict[str, Any]:
        async with slots:
            return await asyncio.to_thread(_probe_tool, name, command)

    return await asyncio.gather(*(probe(name, command) for name, command in _DEV_TOOLS.items()))
