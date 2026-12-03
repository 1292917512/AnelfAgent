"""任务执行历史 — 每任务保留最近 N 次执行记录（时间/时长/状态/触发来源）。

持久化到 <data_dir>/task_history.json（运行数据，非配置，与 heartbeat.md 同域；
不放 config/tasks/ —— 那里的 *.json 会被任务注册表当作定义文件扫描）。

写入方唯一：TaskExecutor.run 的各终态路径（tick 调度与手动触发共用该汇聚点），
写入失败的终态留在当前进程待提交，下次写入或定时槽核验只重试存储；
读取方为心跳调度（"今日已跑"判据）、
Web（services.task）与 AI（list_tasks 概览 / task_history 明细），均为只读消费。

本模块同时是调度去重的事实源：记录在任务终态即原子落盘，先于任何调度侧记账，
重启后的去重依据为已经成功提交的记录。
"""

from __future__ import annotations

import json
import threading
import uuid
from pathlib import Path
from typing import Any, Dict, List, Set

from agent.artifacts import TaskArtifact, history_for_scope
from core.config import get_config_int, register_configs_safe
from core.file_utils import atomic_write_text
from core.log import log
from core.path import ConfigPaths

# 执行状态词汇（写入方为 executor 内部，读取方按词渲染）
STATUS_SUCCESS = "success"
STATUS_NO_OUTPUT = "no_output"
STATUS_ERROR = "error"
STATUS_INCOMPLETE = "incomplete"
_VALID_STATUSES = frozenset({STATUS_SUCCESS, STATUS_NO_OUTPUT, STATUS_ERROR, STATUS_INCOMPLETE})

# 调度槽位已尝试的事实；未完成不自动重放副作用，error 保留重试语义。
_SETTLED_STATUSES = frozenset({STATUS_SUCCESS, STATUS_NO_OUTPUT, STATUS_INCOMPLETE})

# 执行历史保留调度、手动与事件触发来源。
VALID_TRIGGERS = frozenset({"heartbeat", "scheduled", "idle", "manual", "event", "autonomous"})

# 产出摘要与错误信息截断上限（单条记录保持轻量）
_PREVIEW_MAX_CHARS = 200
_ERROR_MAX_CHARS = 300

# 进程内锁：读写互斥（执行路径已由引擎锁串行化，此为防御性兜底）
_LOCK = threading.Lock()
# 暂存的终态与正式文件共用保留上限，按数据卷隔离；只在持有 _LOCK 时访问。
_pending: dict[Path, dict[str, list[dict[str, Any]]]] = {}


def _history_path() -> Path:
    return Path(ConfigPaths.TASK_HISTORY)


def _max_records() -> int:
    return max(1, get_config_int("task_history_max_records", 5))


def _load_all(path: Path) -> Dict[str, List[Dict[str, Any]]]:
    """只有文件尚未建立时才按空表处理，读取故障不能作为重跑依据。"""
    try:
        data = json.loads(path.read_text("utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict) or not all(
        isinstance(rows, list) and all(isinstance(row, dict) for row in rows)
        for rows in data.values()
    ):
        raise ValueError("任务执行历史格式无效")
    return data


def _save_all(path: Path, data: Dict[str, List[Dict[str, Any]]]) -> None:
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2))


def _flush_and_load(path: Path) -> Dict[str, List[Dict[str, Any]]]:
    """在历史锁内合并未提交终态；发布成功后才释放其内存副本。"""
    data = _load_all(path)
    pending = _pending.get(path)
    if pending:
        cap = _max_records()
        for name, batch in pending.items():
            previous = data.get(name, [])
            # 网络文件系统可能在替换已生效后才向调用方返回错误。
            seen = {r.get("record_id") for r in previous}
            combined = previous + [r for r in batch if r["record_id"] not in seen]
            data[name] = combined[-cap:]
        _save_all(path, data)
        del _pending[path]
    return data


def _normalize_record(
    task_name: str,
    *,
    started_at: float,
    duration_ms: int,
    status: str,
    trigger: str,
    preview: str,
    error: str,
) -> Dict[str, Any]:
    return {
        "task_name": task_name,
        "started_at": round(float(started_at), 3),
        "duration_ms": max(0, int(duration_ms)),
        "status": status if status in _VALID_STATUSES else STATUS_ERROR,
        "trigger": trigger if trigger in VALID_TRIGGERS else "manual",
        "preview": (preview or "").strip()[:_PREVIEW_MAX_CHARS],
        "error": (error or "").strip()[:_ERROR_MAX_CHARS],
    }


def record_execution(
    task_name: str,
    *,
    started_at: float,
    duration_ms: int,
    status: str,
    trigger: str,
    preview: str = "",
    error: str = "",
    artifacts: list[TaskArtifact] | None = None,
    artifact_scope: str = "",
) -> bool:
    """记录一次任务执行（追加并按上限裁剪，原子落盘）。返回是否成功。"""
    record = _normalize_record(
        task_name, started_at=started_at, duration_ms=duration_ms,
        status=status, trigger=trigger, preview=preview, error=error,
    )
    if artifacts:
        record.update(artifacts=artifacts, artifact_scope=artifact_scope)
    record["record_id"] = uuid.uuid4().hex
    try:
        with _LOCK:
            path = _history_path()
            records = _pending.setdefault(path, {}).setdefault(task_name, [])
            records.append(record)
            del records[:-_max_records()]
            _flush_and_load(path)
        return True
    except Exception as exc:
        log(f"任务 [{task_name}] 终态尚未持久化，等待补写历史: {exc}", "WARNING", tag="任务")
        return False


def get_history(task_name: str, *, with_ids: bool = False) -> List[Dict[str, Any]]:
    """读取指定任务的执行记录（新→旧排序；无记录返回空列表）。"""
    with _LOCK:
        records = _load_all(_history_path()).get(task_name, [])
    if not with_ids:
        for row in records:
            row.pop("record_id", None)
    records.reverse()
    return records


def citing_file(path: str, scope: str, *, revision: str = "", limit: int = 16, owner_only: bool = False) -> list[tuple[str, str]]:
    """只查当前范围有权看到的产物登记和送达记录，优先返回最近结算的执行。"""
    with _LOCK:
        history = _load_all(_history_path())
    matches = []
    for name, records in history.items():
        for record in records:
            identifier = record.get("record_id")
            if not identifier or not record.get("artifacts"):
                continue
            if owner_only and (record.get("artifact_scope") != scope or not scope):
                continue
            artifacts = history_for_scope(record, scope).get("artifacts", [])
            if any(item["path"] == path and (not revision or item.get("revision") == revision) for item in artifacts):
                matches.append((record.get("started_at", 0), name, identifier))
    return [(name, identifier) for _, name, identifier in sorted(matches, reverse=True)[:limit]]


def get_last_settled_runs() -> Dict[str, float]:
    """最近已结算的尝试时间；未完成也抑制同一时段自动重放，错误保留重试。

    incomplete 只说明本次尝试的结果未确认，不表示成功；完整进展和原因在执行记录中。
    """
    with _LOCK:
        data = _flush_and_load(_history_path())
    runs: Dict[str, float] = {}
    for name, records in data.items():
        for record in reversed(records):
            if record.get("status") in _SETTLED_STATUSES:
                started_at = float(record.get("started_at") or 0.0)
                if started_at > 0:
                    runs[name] = started_at
                break
    return runs


def get_summary() -> Dict[str, Dict[str, Any]]:
    """全部任务的最近一次执行概况：{任务名: {started_at/duration_ms/status/trigger}}。"""
    with _LOCK:
        data = _load_all(_history_path())
    summary: Dict[str, Dict[str, Any]] = {}
    for name, records in data.items():
        if not records:
            continue
        last = records[-1]
        summary[name] = {
            "started_at": last.get("started_at", 0.0),
            "duration_ms": last.get("duration_ms", 0),
            "status": last.get("status", ""),
            "trigger": last.get("trigger", ""),
        }
    return summary


def clear_history(task_name: str) -> bool:
    """清除指定任务的执行历史（任务删除时调用，防同名重建后残留误导）。"""
    try:
        with _LOCK:
            path = _history_path()
            data = _flush_and_load(path)
            if task_name not in data:
                return False
            del data[task_name]
            _save_all(path, data)
        return True
    except Exception as exc:
        log(f"任务执行历史清理失败 [{task_name}]: {exc}", "WARNING", tag="任务")
        return False


def prune_orphans(valid_names: Set[str]) -> List[str]:
    """对账清除无对应任务文件的历史条目，返回被清除的任务名（无残留返回空）。

    正式删除路径（delete_task 工具 / Web API）已即时 clear_history；本函数
    兜住绕过正式路径的删除（手工/脚本直删定义文件），由心跳引擎构造与
    reload 时对账调用。valid_names 须来自注册表正常枚举——空集语义是
    "全部清理"，调用方负责在目录不可枚举时跳过（防误清）。
    """
    try:
        with _LOCK:
            path = _history_path()
            data = _flush_and_load(path)
            stale = [name for name in data if name not in valid_names]
            if not stale:
                return []
            for name in stale:
                del data[name]
            _save_all(path, data)
        return stale
    except Exception as exc:
        log(f"任务执行历史对账清理失败: {exc}", "WARNING", tag="任务")
        return []


def format_duration_ms(duration_ms: int) -> str:
    """毫秒时长渲染为人类可读文本（如 1m24s / 830ms）——Web/AI 消费面共用。"""
    seconds = max(0, duration_ms) / 1000
    if seconds < 1:
        return f"{max(0, duration_ms)}ms"
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, sec = divmod(int(seconds), 60)
    if minutes < 60:
        return f"{minutes}m{sec:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"


# ------------------------------------------------------------------
# 配置注册
# ------------------------------------------------------------------

_HISTORY_CONFIGS = {
    "task/history": {
        "task_history_max_records": {
            "description": "每个任务保留的最近执行记录条数（Web 任务页与 AI task_history 可见）",
            "default": 5,
            "min": 1,
            "max": 50,
            "advanced": True,
            "unit": "条",
        },
    },
}

register_configs_safe(_HISTORY_CONFIGS)
