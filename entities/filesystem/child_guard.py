"""后台子进程看护。只有子进程身份可核对且原宿主已退出时才执行跨启动清扫。"""

from __future__ import annotations

import json
import os
import signal
import sys
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import Any, Dict

import psutil

from core.log import log
from core.path import ConfigPaths
from core.process import signal_process_group

_REGISTRY_LOCK = threading.Lock()
"""登记文件读-改-写锁：启动/结束/清扫可能来自不同线程（等待线程）。"""


def _registry_path() -> Path:
    return Path(ConfigPaths.SHELL_CHILDREN)


def _birth(pid: int) -> float | None:
    try:
        return psutil.Process(pid).create_time()
    except (psutil.Error, OSError, ValueError, OverflowError):
        return None


def register_child(pgid: int, description: str) -> None:
    """登记一个在册子进程组（等待线程结束时调 unregister_child 移除）。"""
    with _REGISTRY_LOCK:
        data = _load()
        data[str(pgid)] = {
            "pid": pgid, "desc": description[:60],
            "created": _birth(pgid), "boot_id": os.getpid(), "boot_created": _birth(os.getpid()),
        }
        _save(data)


def unregister_child(pgid: int) -> None:
    """移除登记（进程已结束——自然退出或被终止）。"""
    with _REGISTRY_LOCK:
        data = _load()
        if data.pop(str(pgid), None) is not None:
            _save(data)


def _load() -> Dict[str, Any]:
    p = _registry_path()
    try:
        entries = json.loads(p.read_text("utf-8"))
        return entries if isinstance(entries, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        log(f"无法读取后台进程登记: {exc}", "DEBUG", tag="后台")
        return {}


def _save(data: Dict[str, Any]) -> None:
    p = _registry_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), "utf-8")
        tmp.replace(p)
    except Exception as exc:
        log(f"后台子进程登记写盘失败: {exc}", "DEBUG", tag="后台")


def _matches(pid: int, created: float) -> bool:
    """确认仍是登记的进程组组长。不能验证身份时不发送信号。"""
    if pid <= 1 or pid == os.getpid() or not created or _birth(pid) != created:
        return False
    if sys.platform == "win32":
        return True
    else:
        try:
            return os.getpgid(pid) == pid
        except (OSError, OverflowError):
            return False


def _finish_posix_group(leader: psutil.Process, created: float, grace_seconds: float, force_signal: int) -> None:
    """通知退出后允许等待线程收走组长，仍须核对组号并清理忽略信号的成员。"""
    deadline = time.monotonic() + grace_seconds
    with suppress(psutil.NoSuchProcess):
        while time.monotonic() < deadline and leader.is_running():
            if leader.status() in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD):
                break
            time.sleep(.05)

    # 这里仅“已退出”允许继续。无法读取身份与 PID 已复用时都不能向该组发送信号。
    with suppress(psutil.NoSuchProcess):
        if psutil.Process(leader.pid).create_time() != created:
            return
    with suppress(ProcessLookupError):
        signal_process_group(leader.pid, force_signal)


def _terminate_group(pid: int, created: float, grace_seconds: float = 5.0) -> bool:
    """临发信号再次核对身份，遇到退出或权限变化时停止。"""
    stage = "核实身份"
    try:
        root = psutil.Process(pid)
        if not _matches(pid, created) or root.create_time() != created:
            return False
        if sys.platform == "win32":
            stage = "终止子进程树"
            # psutil 的 kill 会复核进程创建时间，避免另起按裸 PID 寻址的命令。
            for child in reversed(root.children(recursive=True)):
                try:
                    child.kill()
                except psutil.NoSuchProcess:
                    continue
            with suppress(psutil.NoSuchProcess):
                root.kill()
        else:
            stage = "通知进程组退出"
            signal_process_group(pid, signal.SIGTERM)
            stage = "等待组长退出并清理剩余成员"
            _finish_posix_group(root, created, grace_seconds, signal.SIGKILL)
        return True
    except (psutil.Error, OSError, ValueError, OverflowError) as exc:
        log(f"后台进程回收中止（{stage}）: {pid} - {exc}", "DEBUG", tag="后台")
        return False


def _sweep(*, shutdown: bool) -> int:
    with _REGISTRY_LOCK:
        snapshot = _load()
    removed: list[str] = []
    count = 0
    for key, entry in snapshot.items():
        pid = entry.get("pid") if isinstance(entry, dict) else None
        if (not isinstance(pid, int) or str(pid) != key or not _matches(pid, entry.get("created", 0))):
            removed.append(key)
            continue
        owner = entry.get("boot_id")
        birth = entry.get("boot_created")
        if not isinstance(owner, int) or owner <= 0 or not birth:
            removed.append(key)
            continue
        if shutdown:
            if owner != os.getpid() or _birth(owner) != birth:
                continue
        else:
            try:
                if psutil.Process(owner).create_time() == birth:
                    continue
            except psutil.NoSuchProcess:
                log(f"后台进程 {pid} 的宿主已退出", "DEBUG", tag="后台")
            except (psutil.Error, OSError, ValueError, OverflowError):
                continue
        if _terminate_group(pid, entry["created"]):
            count += 1
            removed.append(key)
    if removed:
        with _REGISTRY_LOCK:
            data = _load()
            for key in removed:
                if key in data and data[key] == snapshot[key]:
                    del data[key]
            _save(data)
    if count:
        log(f"清扫后台子进程组 {count} 个", "INFO", tag="后台")
    return count


def sweep_stale_children() -> int:
    """启动时只清理已失去宿主的进程组。"""
    return _sweep(shutdown=False)


def terminate_all_children() -> int:
    """关停时只回收本次运行所登记的进程组。"""
    return _sweep(shutdown=True)
