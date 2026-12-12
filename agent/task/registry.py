"""TaskRegistry：从 config/tasks/*.json 加载、CRUD 和热重载任务定义。"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.log import log
from core.path import ConfigPaths

from .files import definition_files, write_definition
from .model import TaskDefinition

# 任务文件写锁：AI 工具（agent/task/tools.py）与 Web API（web/routers/config.py）
# 同进程并发 CRUD 的 read-modify-write 互斥，防后写者覆盖先写者的字段
task_files_lock = asyncio.Lock()


class TaskRegistry:
    """任务注册表：管理所有 JSON 定义的任务。"""

    def __init__(self, tasks_dir: Optional[Path] = None) -> None:
        self._dir = tasks_dir or Path(ConfigPaths.TASKS_DIR)
        self._tasks: Dict[str, TaskDefinition] = {}
        # 任务名 → 定义文件路径（子目录任务的回写定位，随 reload 重建）
        self._paths: Dict[str, Path] = {}
        # 磁盘上存在的任务文件名（stem）集合：解析失败的文件也计入，
        # 用于区分"任务文件已删除"与"文件仍在但加载失败"两种缺失
        self._file_stems: set[str] = set()
        self.reload()

    def reload(self) -> int:
        """重新加载所有任务定义（递归子目录），返回加载数量。"""
        self._tasks.clear()
        self._paths.clear()
        self._file_stems.clear()
        if not self._dir.is_dir():
            return 0
        conflicts: set[str] = set()
        for json_file in definition_files(self._dir):
            self._file_stems.add(json_file.stem)
            try:
                data: Dict[str, Any] = json.loads(json_file.read_text("utf-8"))
                task = TaskDefinition.from_dict(data)
                folder = json_file.parent.relative_to(self._dir).as_posix()
                task.folder = "" if folder == "." else folder
                self._file_stems.add(task.name)
                if task.name in conflicts:
                    continue
                if task.name in self._tasks:
                    conflicts.add(task.name)
                    previous = self._paths.pop(task.name)
                    del self._tasks[task.name]
                    log(f"任务名称冲突 [{task.name}]，暂停调度：{previous}、{json_file}", "WARNING", tag="任务")
                    continue
                self._tasks[task.name] = task
                self._paths[task.name] = json_file
            except Exception as exc:
                log(f"任务加载失败 [{json_file.name}]: {exc}", "WARNING", tag="任务")
        log(f"任务注册表加载: {len(self._tasks)} 个任务", tag="任务")
        return len(self._tasks)

    def get(self, name: str) -> Optional[TaskDefinition]:
        return self._tasks.get(name)

    def task_file_exists(self, name: str) -> bool:
        """任务定义文件是否仍在磁盘上（含解析失败的文件，按文件名匹配）。"""
        return name in self._file_stems

    def mentioned_name(self, text: str) -> str:
        """从正文匹配唯一的已登记任务名，保留文件路径和相似编号的边界。"""
        names = {name for token in re.finditer(r"[A-Za-z0-9_./-]+", text)
                 if (name := token[0].rstrip(".")) in self._tasks and len(name) <= 128}
        return next(iter(names)) if len(names) == 1 else ""

    def file_stems(self) -> set[str]:
        """磁盘上全部任务文件名（stem）集合副本（含解析失败的文件）。"""
        return set(self._file_stems)

    def is_dir_available(self) -> bool:
        """任务目录是否可枚举（缺失时为 False——对账清理据此区分"目录异常"
        与"用户删光全部任务"，前者必须跳过防误清）。"""
        return self._dir.is_dir()

    def list_all(self) -> List[TaskDefinition]:
        return list(self._tasks.values())

    def list_info(self) -> List[Dict[str, Any]]:
        """返回所有任务的摘要信息（供 AI 工具调用）。"""
        return [
            {
                "name": t.name,
                "display_name": t.display_name,
                "description": t.description,
                "scope": t.scope.value,
                "enabled": t.enabled,
                "folder": t.folder,
                "tool_tags": t.tool_tags,
                "allow_output_tools": t.allow_output_tools,
                "save_result_to_memory": t.save_result_to_memory,
                "reasoning_effort": t.reasoning_effort or "",
                "trigger_event": t.trigger_event,
                "expires_at": t.expires_at,
                "created_at": t.created_at,
                "updated_at": t.updated_at,
            }
            for t in self._tasks.values()
        ]

    async def delete_file(self, name: str) -> bool:
        """删除任务定义文件并同步内存态（task_files_lock 互斥）。

        供引擎过期清理等系统内部路径使用；AI 工具 / Web API 的删除
        走各自既有流程（含调度/历史/交接清理）。
        """
        path = self._paths.get(name)
        if path is None:
            return False
        async with task_files_lock:
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                log(f"任务文件删除失败 [{path.name}]: {exc}", "WARNING", tag="任务")
                return False
        self._tasks.pop(name, None)
        self._paths.pop(name, None)
        self._file_stems.discard(path.stem)
        return True

    async def update_task_fields(self, name: str, fields: Dict[str, Any]) -> bool:
        """更新任务定义文件的指定字段并同步内存态（task_files_lock 互斥，原子写）。

        供运行时内部路径（如心跳引擎停用过期任务）回写任务文件；
        与 AI 工具 / Web API 的写入走同一把锁，防 read-modify-write 竞态。
        """
        path = self._paths.get(name)
        if path is None or not path.exists():
            return False
        async with task_files_lock:
            try:
                data: Dict[str, Any] = json.loads(path.read_text("utf-8"))
            except (json.JSONDecodeError, OSError) as exc:
                log(f"任务文件读取失败 [{path.name}]: {exc}", "WARNING", tag="任务")
                return False
            data.update(fields)
            write_definition(path, data)
        task = self._tasks.get(name)
        if task is not None:
            try:
                updated = TaskDefinition.from_dict(data)
                updated.folder = task.folder
                self._tasks[name] = updated
            except Exception as exc:
                log(f"任务内存态同步失败 [{name}]: {exc}", "WARNING", tag="任务")
        return True

    def names(self) -> List[str]:
        return list(self._tasks.keys())
