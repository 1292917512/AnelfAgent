"""宿主 Python 环境事实，供运行时上下文与环境管理工具共用。

模型看到宿主解释器、可定位的 shell 命令及已确认的环境差异。
Token 影响为一行固定环境摘要，不列出包清单。
缓存影响限于进程首次创建的环境摘要，工具重新检查环境不刷新已建立的前缀。
"""

import importlib.util
import os
import shutil
import sys
from functools import lru_cache
from pathlib import Path
from typing import Any

from core.log import log
from core.shell_env import shell_environment


def python_prefix(python_path: str) -> Path:
    """解释器入口所在环境。保留 venv 链接，兼容根目录下直接放置解释器的环境。"""
    directory = Path(python_path).absolute().parent
    return directory.parent if directory.name.lower() in {"scripts", "bin"} else directory


@lru_cache(maxsize=64)
def _uv_marker(path: Path, _mtime_ns: int, _size: int) -> str | None:
    """仅复用同一版本的配置文件，不缓存不存在或读取失败的环境。"""
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        key, equals, value = line.partition("=")
        if equals and key.strip() == "uv":
            return value.strip()
    return None


def detect_env_manager(python_path: str | None = None) -> dict[str, Any]:
    """按解释器所属目录的 pyvenv.cfg 和 conda-meta 标志识别环境。"""
    prefix = python_prefix(python_path or sys.executable)
    cfg = prefix / "pyvenv.cfg"
    version = None
    try:
        info = cfg.stat()
        version = _uv_marker(cfg, info.st_mtime_ns, info.st_size)
    except FileNotFoundError:
        pass
    except (OSError, UnicodeError) as exc:
        log(f"读取 Python 环境标记失败 {cfg}: {exc}", "DEBUG")
    manager = "uv" if version is not None else "conda" if (prefix / "conda-meta").is_dir() else "pip"
    return {"manager": manager, "uv_managed": manager == "uv", "uv_version": version or None}


def shell_python() -> tuple[str, str] | None:
    """按工具子进程的 PATH 查询可用的 Python 命令。"""
    path = shell_environment().get("PATH", os.defpath)
    for command in ("python3", "python"):
        if executable := shutil.which(command, path=path):
            return command, executable
    return None


_runtime_env_summary_cache: str | None = None


def get_runtime_env_summary() -> str:
    """构建宿主解释器与包管理器摘要，进程内冻结以保持提示词前缀稳定。"""
    global _runtime_env_summary_cache
    if _runtime_env_summary_cache is not None:
        return _runtime_env_summary_cache

    exe = sys.executable
    version = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    line = f"宿主环境: 项目环境为宿主大环境，python_exec 为其解释器 {exe} ({version})"
    shell = shell_python()
    if shell is None:
        line += "，shell 的 PATH 未找到 python3 或 python"
    else:
        name, command = shell
        # 两个 venv 可链接到同一解释器文件，但拥有独立的 site-packages。
        if (python_prefix(command).resolve() != python_prefix(exe).resolve()
                or Path(command).resolve() != Path(exe).resolve()):
            line += f"，shell 的 {name} 为 {command}（路径不同）"
        else:
            line += f"，shell 的 {name} 使用同一解释器"
            if detect_env_manager(exe)["uv_managed"]:
                line += "，venv 由 uv 创建"
            if importlib.util.find_spec("pip") is None:
                line += "，不含 pip"

    _runtime_env_summary_cache = line
    return line


def clear_env_cache() -> None:
    """清除环境管理器检测缓存，保留已冻结的会话前缀。"""
    _uv_marker.cache_clear()
