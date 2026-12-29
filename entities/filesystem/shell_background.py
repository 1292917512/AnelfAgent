"""后台 shell 执行 — run_shell_command 的 run_in_background 实现。

设计语义：
- 立即返回任务 ID 与输出文件路径，不阻塞当前轮
- stdout/stderr 合并写入 .tool-results/ 输出文件（可用 read_file 随时查看）
- 完成时经 BackgroundTaskRegistry 通知（轮内会合 / 轮外注入，复用委派同款机制）
- 超时是提醒不是击杀：超过预期时长仍运行时向 AI 报告进度（elapsed + 输出
  尾部），去留由 AI 决策——系统为 AI 服务，终止权在 AI（terminate_background_
  task，经注册表 killer 句柄整组击杀进程组）

线程模型：同步工具经 asyncio.to_thread 执行（无事件循环），
因此用 Popen + threading 等待线程；完成/提醒通知由注册表的
call_soon_threadsafe 桥回到主循环（见 background_tasks.bind_loop）。

Model Experience：启动返回 message / 超时提醒 / 完成 summary 均为工具结果
或一次性历史通知（尾部动态区与水位线后追加），不触碰前缀缓存层。
"""

from __future__ import annotations

import json
import subprocess
import tempfile
import threading
import time
from typing import TYPE_CHECKING, Any, Dict

from core.command_output import read_output
from core.config import get_config_int
from core.log import log
from core.process import OwnedProcess
from core.shell_env import Shell, resolve_shell, shell_environment
from core.tool_errors import ErrorCause, error_from_exception, tool_error
from entities._command import exit_matches
from entities._sdk import get_background_registry, get_owner_scope

from .child_guard import register_child, unregister_child
from .shell_state import output_directory

if TYPE_CHECKING:
    from entities._sdk import BackgroundTaskRegistry

# 完成通知摘要的最大长度（输出文件尾部摘录）
_SUMMARY_TAIL_CHARS = 2000
# 超时提醒携带的输出尾部长度
_ALERT_TAIL_CHARS = 800


def launch_background(command: str, cwd: str, workspace: str,
                      description: str = "", timeout_sec: float = 0.0, *, interpreter: Shell | None = None,
                      expected: tuple[int, ...] = ()) -> Dict[str, Any]:
    """启动后台 shell 任务。

    Args:
        timeout_sec: 预期时长（秒，0 = 读 background_shell_alert_after 配置，
            配置为 0 则不提醒）；超过后向 AI 发送超时提醒并附最新输出，
            不终止进程——终止由 AI 经 terminate_background_task 决策。

    Returns:
        {ok, background, task_id, output_file, message} 或 {error}
    """
    registry = get_background_registry()
    if registry is None:
        return json.loads(tool_error("后台任务系统未就绪", cause=ErrorCause.STATE, outcome="not_started"))
    scope = get_owner_scope()

    if timeout_sec <= 0:
        timeout_sec = float(max(0, get_config_int("background_shell_alert_after", 1800)))
    desc = description or command[:60]
    task_id = ""
    killed = threading.Event()
    child: OwnedProcess | None = None
    proc_lock = threading.Lock()

    def _kill() -> bool:
        with proc_lock:
            killed.set()
            if child is not None:
                child.close()
        return True

    try:
        task_id = registry.register(scope, "shell", desc, expected_seconds=timeout_sec)
        # Popen 可能阻塞；取消句柄必须先就位，进程交接与取消共用一把锁。
        registry.attach_killer(task_id, _kill)
        out_dir = output_directory(workspace)
        with tempfile.NamedTemporaryFile("wb", delete=False, prefix="shell-bg-", suffix=".log", dir=out_dir) as out_fp:
            output_file = out_fp.name
            owned = OwnedProcess(
                (interpreter or resolve_shell()).command(command), stdout=out_fp, stderr=subprocess.STDOUT,
                cwd=cwd, env=shell_environment(),
            )
            with proc_lock:
                child = owned
                proc = child.proc
                if killed.is_set():
                    child.close()
        registry.attach_output_file(task_id, output_file)
        register_child(proc.pid, "shell")
        threading.Thread(
            target=_wait_and_complete,
            args=(child, output_file, task_id, registry, timeout_sec, killed, expected),
            name=f"shell-bg-{task_id}",
            daemon=True,
        ).start()
    except Exception as exc:
        if child is not None:
            try:
                child.close()
                unregister_child(child.proc.pid)
            except Exception as cleanup_error:
                log(f"后台任务交接失败，回收异常: {cleanup_error}", "WARNING", tag="后台")
        error = error_from_exception(exc, action="启动后台任务")
        if task_id:
            registry.complete(task_id, False, error, claimed=True)
        result = json.loads(error)
        if child is not None:
            result.update(outcome="unknown", output_file=output_file, retryable=False)
        else:
            result["outcome"] = "not_started"
        return result

    log(f"后台 shell 任务已启动: {task_id} (pid={proc.pid}, 预期={timeout_sec or '不限'}) {desc}", tag="后台")

    expect_note = (
        f"预计 {timeout_sec:.0f}s 内完成，超时会收到一份进度报告"
        "（不会自动终止，去留由你判断）；"
        if timeout_sec > 0 else ""
    )
    return {
        "ok": True,
        "background": True,
        "status": "accepted",
        "task_id": task_id,
        "pid": proc.pid,
        "output_file": output_file,
        "timeout_seconds": int(timeout_sec) if timeout_sec > 0 else 0,
        "message": "命令已在后台执行。完成后系统会自动通知你；"
                   f"{expect_note}"
                   "期间用 check_background_tasks(task_id=...) 可增量查看新输出"
                   "（只返回新增，不重复）；不再需要时 terminate_background_task"
                   "(task_id=...) 随时可用。",
    }


def _wait_and_complete(child: OwnedProcess, output_file: str,
                       task_id: str, registry: BackgroundTaskRegistry, expected_sec: float, killed: threading.Event,
                       expected: tuple[int, ...]) -> None:
    """等待进程结束并通知注册表（等待线程，经注册表桥回主循环）。"""
    proc = child.proc
    started_at = time.monotonic()
    try:
        try:
            returncode = proc.wait(timeout=expected_sec if expected_sec > 0 else None)
        except subprocess.TimeoutExpired:
            detail = (
                f"已运行 {time.monotonic() - started_at:.1f}s（预期 {expected_sec:g}s），还在勤勤恳恳地跑。最近输出：\n"
                f"{_tail(output_file, _ALERT_TAIL_CHARS, complete=False) or '（暂无输出）'}"
            )
            try:
                registry.alert_timeout(task_id, detail)
            except Exception as exc:
                log(f"后台任务提醒失败: {task_id} - {exc}", "WARNING", tag="后台")
            returncode = proc.wait()
    except Exception as exc:
        head, success = f"等待失败，执行结果未知: {exc}", False
    else:
        head = f"退出码 {returncode}"
        success = exit_matches(returncode, expected) and not killed.is_set()
        if killed.is_set():
            head = f"已被 AI 终止（{head}）"
        elif success and returncode:
            head += "（符合声明的预期状态）"
    finally:
        try:
            child.close()
            unregister_child(proc.pid)
        except Exception as exc:
            log(f"后台任务回收异常: {task_id} - {exc}", "WARNING", tag="后台")
    summary = _tail(output_file, _SUMMARY_TAIL_CHARS)
    full_summary = f"{head}\n{summary}" if summary else head
    registry.complete(task_id, success, full_summary)
    log(f"后台 shell 任务结束: {task_id} ({head})", tag="后台")


def _tail(path: str, max_chars: int, *, complete: bool = True) -> str:
    """读取最近的完整字符，日志消失不影响退出状态上报。"""
    try:
        return read_output(path, max_chars, tail=True, complete=complete).text.strip()
    except OSError:
        return ""


# ------------------------------------------------------------------
# 配置注册
# ------------------------------------------------------------------

_BG_SHELL_CONFIGS = {
    "entity/os": {
        "background_shell_alert_after": {
            "description": "后台 shell 任务的预期时长（秒）：run_shell_command 未显式传 "
                           "timeout 时生效，超过后向 AI 发送进度报告（附最新输出；不终止"
                           "进程，是确实需要更久还是卡住、要不要终止均由 AI 判断）；"
                           "0 = 关闭报告",
            "default": 1800,
            "advanced": True,
            "unit": "秒",
        },
    },
}

from core.config import register_configs_safe  # noqa: E402

register_configs_safe(_BG_SHELL_CONFIGS)
