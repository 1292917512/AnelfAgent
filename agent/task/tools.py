"""任务定义、调度、执行与工作回执工具。

模型可见：按需查询任务进度、延后拍数、产物与送达回执。
Token 影响：有积压时额外返回一个计数，查询历史沿用现有上限。
缓存影响：保持工具名称及分组，运行状态只进入工具结果。
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from core.latebind import LateBinding
from core.log import log
from core.path import ConfigPaths
from core.tool_errors import ErrorCause, error_from_exception, tool_error
from core.tool_registry import deferred_tool

from .files import locate_definition, write_definition
from .model import (
    TASK_MEMORY_TYPES,
    _normalize_reasoning_effort,
    normalize_task_time,
    parse_task_time,
)

if TYPE_CHECKING:
    from agent.heartbeat.engine import HeartbeatEngine


task_engine_port: LateBinding["HeartbeatEngine"] = LateBinding("task.heartbeat")
_TASK_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_TASK_MEMORY_TYPES = {mt.value for mt in TASK_MEMORY_TYPES}
_SCHEDULE_MODES = {"heartbeat", "scheduled", "idle", "manual"}
# update_task 的 expires_at 清除标记（空串 = 不变）
_EXPIRY_CLEAR_TOKENS = {"clear", "永久"}
# update_task 的可选覆盖字段清除标记（model_id / reasoning_effort / trigger_event）
_OPTIONAL_CLEAR_TOKENS = {"clear", "none"}


@deferred_tool(group="planning", tags=["planning", "heartbeat"], source="mind.task",
               description="将已存在的工作区文件登记到当前任务执行历史，供用户下载。")
async def present_task_file(path: str) -> str:
    """登记本次任务的文件产物。

    Args:
        path: 工作区相对路径或工作区内的绝对路径。
    """
    from agent.artifacts import present_file

    try:
        return json.dumps(await asyncio.to_thread(present_file, path), ensure_ascii=False)
    except Exception as exc:
        return error_from_exception(exc, action="登记任务产物")


def _validate_trigger_event(value: str) -> str:
    """校验任务事件触发名（须在钩子事件白名单内）；非法时抛 ValueError。"""
    from agent.hooks_llm import HOOK_EVENTS
    v = value.strip()
    if v and v not in HOOK_EVENTS:
        raise ValueError(
            f"trigger_event 非法: {value!r}（须为 {sorted(HOOK_EVENTS)} 之一）"
        )
    return v


def _validate_expiry(value: str) -> str:
    """校验并规范化 expires_at（须为将来时间）；非法时抛 ValueError。"""
    ts = parse_task_time(value)
    if ts is None:
        raise ValueError(f"expires_at 格式非法: {value!r}（期望 YYYY-MM-DD 或 YYYY-MM-DD HH:MM）")
    if ts <= time.time():
        raise ValueError("expires_at 必须是将来的时间")
    return normalize_task_time(value)


def _tasks_dir() -> Path:
    return Path(ConfigPaths.TASKS_DIR)


def _task_path(name: str) -> Path:
    return locate_definition(_tasks_dir(), name)


def _reload_engine() -> None:
    """热重载任务注册表与心跳调度（运行时不可用时静默跳过）。"""
    try:
        if task_engine_port.bound:
            task_engine_port.get().reload()
    except Exception as exc:
        log(f"任务热重载跳过（运行时不可用）: {exc}", "DEBUG", tag="任务")


def _load_task_data(path: Path) -> Optional[Dict[str, Any]]:
    if not path.exists():
        return None
    data = json.loads(path.read_text("utf-8"))
    if not isinstance(data, dict) or not data.get("name"):
        raise ValueError(f"任务定义无效 [{path.name}]")
    return data


def _split_csv(value: str) -> List[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


@deferred_tool(
    group="planning", tags=["planning", "heartbeat"], source="mind.task",
    description=(
        "创建一个新的心跳任务定义（沉淀可复用的自治流程）。"
        "当你发现某类工作反复出现、值得定期自动执行时，用它把流程固化下来；"
        "创建后默认 manual 触发，需要自动执行时用 set_task_schedule 绑定调度；"
        "例行任务建议指定轻量 model_id 省成本，临时性任务可设 expires_at 到期自动停用。"
    ),
)
async def create_task(
    name: str,
    prompt: str,
    display_name: str = "",
    description: str = "",
    memory_type: str = "reflection",
    importance: float = 0.5,
    tags: str = "",
    tool_tags: str = "heartbeat",
    null_keywords: str = "",
    allow_output_tools: bool = True,
    save_result_to_memory: bool = True,
    model_id: str = "",
    reasoning_effort: str = "",
    handoff: bool = False,
    expires_at: str = "",
    trigger_event: str = "",
) -> str:
    """创建任务定义。

    Args:
        name: 任务标识（小写字母/数字/下划线，如 daily_summary）
        prompt: 任务执行指令（写给执行时的自己，描述要做什么、怎么做、红线约束）
        display_name: 展示名（默认同 name）
        description: 任务描述（可选）
        memory_type: 结果存入的记忆类型（reflection/semantic/episodic，默认 reflection）
        importance: 结果记忆重要性 0-1（默认 0.5）
        tags: 结果记忆标签，逗号分隔（如 type:reflection,topic:周报）
        tool_tags: 首轮工具选择器，逗号分隔（默认 heartbeat）。可追加 tool:精确方法名预载单项。
        null_keywords: 空响应关键词，逗号分隔（命中则本次产出不入库不记忆）
        allow_output_tools: 是否允许显式发送消息（默认 True；普通正文始终作为内部产出）
        save_result_to_memory: 结果是否写入长期记忆（默认 True）
        model_id: 指定执行模型 ID（空 = 默认模型；例行任务建议指定轻量模型省成本）
        reasoning_effort: 任务级思考等级（off/minimal/low/medium/high/xhigh/max，空 = 全局默认）
        handoff: 是否为多轮接力任务（输出末尾 # HANDOFF 块持久化供下次运行接续）
        expires_at: 生效截止时间（YYYY-MM-DD 或 YYYY-MM-DD HH:MM，空 = 永久有效）；
            到期后系统自动停用任务并移除调度，适合临时性/阶段性任务
        trigger_event: 事件触发（after_reply/context_pressure/delegation_resolved，
            空 = 不启用）；与时间调度正交——事件发生即触发本任务，适合"某事后跟进"
    """
    try:
        if not _TASK_NAME_RE.match(name or ""):
            return tool_error(
                f"任务名非法: {name!r}（须为小写字母/数字/下划线，字母开头）",
                cause=ErrorCause.PARAM, retryable=False,
            )
        if not (prompt or "").strip():
            return tool_error("prompt 不能为空", cause=ErrorCause.PARAM, retryable=False)
        if memory_type not in _TASK_MEMORY_TYPES:
            return tool_error(
                f"memory_type 须为 {sorted(_TASK_MEMORY_TYPES)} 之一",
                cause=ErrorCause.PARAM, retryable=False,
            )
        effective_effort = _normalize_reasoning_effort(reasoning_effort)
        if reasoning_effort.strip() and effective_effort is None:
            return tool_error(
                f"reasoning_effort 非法: {reasoning_effort!r}（须为 off/minimal/low/medium/high/xhigh/max）",
                cause=ErrorCause.PARAM, retryable=False,
            )
        try:
            normalized_trigger = _validate_trigger_event(trigger_event)
        except ValueError as ve:
            return tool_error(str(ve), cause=ErrorCause.PARAM, retryable=False)
        normalized_expiry = ""
        if expires_at.strip():
            try:
                normalized_expiry = _validate_expiry(expires_at)
            except ValueError as ve:
                return tool_error(str(ve), cause=ErrorCause.PARAM, retryable=False)
        from .registry import task_files_lock
        async with task_files_lock:
            path = _task_path(name)
            if path.exists():
                return tool_error(
                    f"任务 [{name}] 已存在，修改请用 update_task",
                    cause=ErrorCause.STATE, retryable=False,
                )

            now = time.time()
            data: Dict[str, Any] = {
                "name": name,
                "display_name": display_name.strip() or name,
                "description": description.strip(),
                "scope": "global",
                "enabled": True,
                "memory_type": memory_type,
                "importance": max(0.0, min(1.0, importance)),
                "tags": _split_csv(tags),
                "source": name,
                "null_keywords": _split_csv(null_keywords),
                "tool_tags": _split_csv(tool_tags) or ["heartbeat"],
                "prompt": prompt.strip(),
                "allow_output_tools": allow_output_tools,
                "save_result_to_memory": save_result_to_memory,
                "handoff": bool(handoff),
                "created_at": now,
                "updated_at": now,
            }
            if model_id.strip():
                data["model_id"] = model_id.strip()
            if effective_effort:
                data["reasoning_effort"] = effective_effort
            if normalized_expiry:
                data["expires_at"] = normalized_expiry
            if normalized_trigger:
                data["trigger_event"] = normalized_trigger
            write_definition(path, data)
        _reload_engine()
        log(f"🛠 AI 创建任务: {name}", tag="任务")
        return json.dumps({
            "ok": True, "task": name,
            "expires_at": normalized_expiry or None,
            "message": f"任务 [{name}] 已创建（默认 manual 触发）。"
                       "需要自动执行时用 set_task_schedule 绑定心跳/定时调度。",
        }, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="创建任务")


@deferred_tool(
    group="planning", tags=["planning", "heartbeat"], source="mind.task",
    description=(
        "修改已有任务定义的字段（prompt/启用状态/记忆类型/标签/指定模型/思考等级/"
        "外发与记忆开关/接力开关/null_keywords/expires_at 等，空参数不变）。"
    ),
)
async def update_task(
    name: str,
    prompt: str = "",
    display_name: str = "",
    description: str = "",
    enabled: str = "",
    memory_type: str = "",
    importance: float = -1.0,
    tags: str = "",
    tool_tags: str = "",
    null_keywords: str = "",
    allow_output_tools: str = "",
    save_result_to_memory: str = "",
    model_id: str = "",
    reasoning_effort: str = "",
    handoff: str = "",
    expires_at: str = "",
    trigger_event: str = "",
) -> str:
    """修改任务定义。

    Args:
        name: 任务标识
        prompt: 新的执行指令（空串不变）
        display_name: 展示名（空串不变）
        description: 描述（空串不变）
        enabled: "true"/"false"（空串不变）
        memory_type: reflection/semantic/episodic（空串不变）
        importance: 0-1（负数不变）
        tags: 结果记忆标签（空串不变，逗号分隔，整体替换）
        tool_tags: 首轮工具选择器，支持标签、分组和 tool:精确方法名（空串不变，逗号分隔，整体替换）
        null_keywords: 空响应关键词（空串不变，逗号分隔，整体替换）
        allow_output_tools: "true"/"false" 是否允许对外发消息（空串不变）
        save_result_to_memory: "true"/"false" 结果是否写入长期记忆（空串不变）
        model_id: 指定执行模型 ID（空串不变；"clear"/"none" 恢复默认模型）
        reasoning_effort: 思考等级 off/minimal/low/medium/high/xhigh/max
            （空串不变；"clear"/"none" 恢复全局默认）
        handoff: "true"/"false" 多轮接力任务开关（空串不变）
        expires_at: 生效截止时间 YYYY-MM-DD 或 YYYY-MM-DD HH:MM（空串不变，
            "clear"/"永久" 清除即恢复永久有效）；延期可让被停用的任务恢复
            （需同时 enabled="true" 并重新 set_task_schedule）
        trigger_event: 事件触发 after_reply/context_pressure/delegation_resolved
            （空串不变；"clear"/"none" 清除事件触发）
    """
    try:
        from .registry import task_files_lock
        async with task_files_lock:
            path = _task_path(name)
            data = _load_task_data(path)
            if data is None:
                return tool_error(f"任务 [{name}] 不存在", cause=ErrorCause.NOT_FOUND, retryable=False)
            if memory_type and memory_type not in _TASK_MEMORY_TYPES:
                return tool_error(
                    f"memory_type 须为 {sorted(_TASK_MEMORY_TYPES)} 之一",
                    cause=ErrorCause.PARAM, retryable=False,
                )

            changed: List[str] = []
            if prompt.strip():
                data["prompt"] = prompt.strip()
                changed.append("prompt")
            if display_name.strip():
                data["display_name"] = display_name.strip()
                changed.append("display_name")
            if description.strip():
                data["description"] = description.strip()
                changed.append("description")
            if enabled.strip().lower() in ("true", "false"):
                data["enabled"] = enabled.strip().lower() == "true"
                changed.append("enabled")
            if memory_type:
                data["memory_type"] = memory_type
                changed.append("memory_type")
            if importance >= 0:
                data["importance"] = max(0.0, min(1.0, importance))
                changed.append("importance")
            if tags.strip():
                data["tags"] = _split_csv(tags)
                changed.append("tags")
            if tool_tags.strip():
                data["tool_tags"] = _split_csv(tool_tags)
                changed.append("tool_tags")
            if null_keywords.strip():
                data["null_keywords"] = _split_csv(null_keywords)
                changed.append("null_keywords")
            if allow_output_tools.strip().lower() in ("true", "false"):
                data["allow_output_tools"] = allow_output_tools.strip().lower() == "true"
                changed.append("allow_output_tools")
            if save_result_to_memory.strip().lower() in ("true", "false"):
                data["save_result_to_memory"] = save_result_to_memory.strip().lower() == "true"
                changed.append("save_result_to_memory")
            if model_id.strip():
                if model_id.strip().lower() in _OPTIONAL_CLEAR_TOKENS:
                    data.pop("model_id", None)
                else:
                    data["model_id"] = model_id.strip()
                changed.append("model_id")
            if reasoning_effort.strip():
                if reasoning_effort.strip().lower() in _OPTIONAL_CLEAR_TOKENS:
                    data.pop("reasoning_effort", None)
                else:
                    effective = _normalize_reasoning_effort(reasoning_effort)
                    if effective is None:
                        return tool_error(
                            f"reasoning_effort 非法: {reasoning_effort!r}"
                            "（须为 off/minimal/low/medium/high/xhigh/max，或 clear 恢复默认）",
                            cause=ErrorCause.PARAM, retryable=False,
                        )
                    data["reasoning_effort"] = effective
                changed.append("reasoning_effort")
            if handoff.strip().lower() in ("true", "false"):
                data["handoff"] = handoff.strip().lower() == "true"
                changed.append("handoff")
            if expires_at.strip():
                if expires_at.strip().lower() in _EXPIRY_CLEAR_TOKENS:
                    data.pop("expires_at", None)
                    changed.append("expires_at")
                else:
                    try:
                        data["expires_at"] = _validate_expiry(expires_at)
                    except ValueError as ve:
                        return tool_error(str(ve), cause=ErrorCause.PARAM, retryable=False)
                    changed.append("expires_at")
            if trigger_event.strip():
                if trigger_event.strip().lower() in _OPTIONAL_CLEAR_TOKENS:
                    data.pop("trigger_event", None)
                else:
                    try:
                        data["trigger_event"] = _validate_trigger_event(trigger_event)
                    except ValueError as ve:
                        return tool_error(str(ve), cause=ErrorCause.PARAM, retryable=False)
                changed.append("trigger_event")
            if not changed:
                return tool_error("没有任何字段需要更新", cause=ErrorCause.PARAM, retryable=False)

            data["updated_at"] = time.time()
            write_definition(path, data)
        _reload_engine()
        log(f"🛠 AI 更新任务: {name} ({', '.join(changed)})", tag="任务")
        return json.dumps({"ok": True, "task": name, "changed": changed}, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="更新任务")


@deferred_tool(
    group="planning", tags=["planning", "heartbeat"], source="mind.task",
    description="删除一个任务定义（同时移除其心跳调度绑定、执行历史与交接文件）。仅确认任务彻底废弃时使用。",
)
async def delete_task(name: str) -> str:
    """删除任务定义。

    Args:
        name: 任务标识
    """
    try:
        from .registry import task_files_lock
        async with task_files_lock:
            path = _task_path(name)
            if not path.exists():
                return tool_error(f"任务 [{name}] 不存在", cause=ErrorCause.NOT_FOUND, retryable=False)
            path.unlink()

        # 同步移除调度绑定，避免孤儿调度项
        from agent.heartbeat.config import get_heartbeat_config
        cfg = get_heartbeat_config()
        schedule_removed = cfg.remove_schedule(name)
        if schedule_removed:
            cfg.save()
        # 清理执行历史与交接文件（防同名重建后残留记录/旧交接误导）
        from .handoff import delete_handoff
        from .history import clear_history
        history_cleared = clear_history(name)
        handoff_cleared = delete_handoff(name)
        _reload_engine()
        log(f"🛠 AI 删除任务: {name}（调度绑定移除: {schedule_removed}，历史清理: {history_cleared}，交接清理: {handoff_cleared}）", tag="任务")
        return json.dumps({
            "ok": True, "task": name, "schedule_removed": schedule_removed,
        }, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="删除任务")


@deferred_tool(
    group="planning", tags=["planning", "heartbeat"], source="mind.task",
    description=(
        "绑定/调整任务的心跳调度：heartbeat=每 N 次心跳执行，scheduled=每天指定时间，"
        "idle=连续 N 次心跳无思考活动后执行（全局仅一条，承载反思+自由活动，"
        "须短于所有 heartbeat 任务的循环），manual=仅手动（移除自动调度）。"
        "创建任务后用它让任务自动跑起来。"
    ),
)
async def set_task_schedule(
    task_name: str,
    mode: str,
    every_n_beats: int = 10,
    schedule_times: str = "",
) -> str:
    """设置任务调度。

    Args:
        task_name: 任务标识
        mode: 调度模式 heartbeat（每 N 次心跳）/ scheduled（每日定时）/
            idle（连续 N 次心跳空闲后执行，全局仅允许一条，任何思考活动都会重置计数）/
            manual（仅手动，移除调度）
        every_n_beats: heartbeat/idle 模式的间隔心跳数（heartbeat 默认 10；
            idle 建议 3-6，且须短于所有 heartbeat 任务的循环拍数）
        schedule_times: scheduled 模式的触发时间，逗号分隔 HH:MM（如 "09:00,21:30"）
    """
    try:
        mode = (mode or "").strip().lower()
        if mode not in _SCHEDULE_MODES:
            return tool_error(
                f"mode 须为 {sorted(_SCHEDULE_MODES)} 之一",
                cause=ErrorCause.PARAM, retryable=False,
            )
        if _load_task_data(_task_path(task_name)) is None:
            return tool_error(
                f"任务 [{task_name}] 不存在，先用 create_task 创建",
                cause=ErrorCause.NOT_FOUND, retryable=False,
            )

        from agent.heartbeat.config import (
            ScheduleMode,
            TaskSchedule,
            get_heartbeat_config,
            validate_schedules,
        )
        cfg = get_heartbeat_config()
        if mode == "manual":
            removed = cfg.remove_schedule(task_name)
            if removed:
                cfg.save()
                _reload_engine()
            return json.dumps({
                "ok": True, "task": task_name, "mode": "manual",
                "message": "已切换为仅手动触发" if removed else "该任务本就无自动调度",
            }, ensure_ascii=False)

        times = _split_csv(schedule_times)
        if mode == "scheduled" and not times:
            return tool_error(
                "scheduled 模式需要提供 schedule_times（如 09:00,21:30）",
                cause=ErrorCause.PARAM, retryable=False,
            )
        schedule = TaskSchedule(
            task_name=task_name,
            mode=ScheduleMode(mode),
            every_n_beats=max(1, every_n_beats),
            schedule_times=times,
        )
        # idle 单例校验：替换视角模拟写入后的调度列表（set_schedule 为 upsert）
        next_schedules = [
            schedule if s.task_name == task_name else s
            for s in cfg.task_schedules
        ]
        if schedule not in next_schedules:
            next_schedules.append(schedule)
        if err := validate_schedules(next_schedules):
            return tool_error(err, cause=ErrorCause.PARAM, retryable=False)
        cfg.set_schedule(schedule)
        cfg.save()
        _reload_engine()
        log(f"🛠 AI 调整任务调度: {task_name} -> {mode}", tag="任务")
        return json.dumps({
            "ok": True, "task": task_name, "mode": mode,
            "every_n_beats": every_n_beats if mode in ("heartbeat", "idle") else None,
            "schedule_times": times if mode == "scheduled" else None,
        }, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="设置任务调度")


@deferred_tool(
    group="memory",
    tags=["core", "heartbeat"],
    source="mind.memory",
    description=(
        "列出所有可执行的任务（含每个任务最近一次执行概况：时间/时长/状态/触发来源）。"
        "任务是预定义的流程化工作，可按名称触发执行；需要历次执行明细用 task_history。"
    ),
)
async def list_tasks() -> str:
    """列出所有可执行的任务。"""
    try:
        engine = task_engine_port.get()
        tasks = engine.task_registry.list_info()
        from agent.task.history import get_summary

        summary = await asyncio.to_thread(get_summary)
        for item in tasks:
            name = str(item["name"])
            if waiting := engine.overdue_beats(name):
                item["overdue_beats"] = waiting
            last = summary.get(name)
            if last is not None:
                item["last_run"] = _with_readable_time(last)
        return json.dumps({"total": len(tasks), "tasks": tasks}, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="列出任务")


def _with_readable_time(record: Dict[str, Any]) -> Dict[str, Any]:
    """执行概况副本附可读时间文本（epoch 保留，模型直接读文本）。"""
    readable = dict(record)
    started_at = float(record.get("started_at") or 0.0)
    if started_at > 0:
        readable["started_at_text"] = time.strftime("%Y-%m-%d %H:%M", time.localtime(started_at))
    return readable


@deferred_tool(
    group="memory",
    tags=["core", "heartbeat"],
    source="mind.task",
    description=(
        "查看指定任务最近几次的执行记录（每次的开始时间/耗时/状态/触发来源/"
        "产物版本/已确认的送达回执/错误）。核对产物是否改写或通知是否送达时先查此处。"
    ),
)
async def task_history(task_name: str) -> str:
    """查看任务执行历史（新→旧）。

    Args:
        task_name: 任务名称（通过 list_tasks 获取）
    """
    try:
        from agent.artifacts import describe_artifacts, history_for_scope
        from agent.memory.note_references import Reference
        from agent.task.history import format_duration_ms, get_history
        from core.conversation_scope import current_scope

        rows = await asyncio.to_thread(get_history, task_name, with_ids=True)
        records = [history_for_scope(row, current_scope()) for row in rows]
        await asyncio.to_thread(describe_artifacts, records)
        if not records:
            return json.dumps(
                {
                    "ok": True,
                    "task": task_name,
                    "count": 0,
                    "records": [],
                    "message": "该任务暂无执行记录（可能从未执行过，或记录已被任务删除清理）",
                },
                ensure_ascii=False,
            )
        rendered = []
        for rec in records:
            item = _with_readable_time(rec)
            if record_id := item.pop("record_id", ""):
                item["reference"] = Reference("task", (task_name, record_id)).key
            item["duration_text"] = format_duration_ms(int(rec.get("duration_ms") or 0))
            rendered.append(item)
        return json.dumps(
            {
                "ok": True,
                "task": task_name,
                "count": len(rendered),
                "records": rendered,
            },
            ensure_ascii=False,
        )
    except Exception as e:
        return error_from_exception(e, action="查询任务执行历史")


@deferred_tool(
    group="memory",
    tags=["core", "heartbeat"],
    source="mind.memory",
    description=(
        "按名称执行指定任务。任务在后台异步执行，可通过 list_tasks 查看可用任务。"
        "任务执行期间会调用工具完成具体工作（如整理画像、清理记忆等）。"
    ),
)
async def execute_task(task_name: str) -> str:
    """按名称执行指定任务（后台异步，立即返回受理结果）。

    Args:
        task_name: 任务名称（通过 list_tasks 获取）
    """
    try:
        engine = task_engine_port.get()
        ok, message = engine.start_task_background(task_name)
        return json.dumps({"ok": ok, "task": task_name, "message": message}, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="执行任务")
