"""代码编排沙箱（父进程侧）：子进程生命周期 + JSON 行协议 + 工具桥。

设计要点（对照 pi codemode，按 Anelf 信任模型裁剪，见 AGENTS.md 否决录 #4）：
- 一次性执行环境：每次运行一个新子进程，跑完/超时即杀，失控脚本不污染后续
- 资源上限在子进程内自设（rlimit，见 runner.py）；墙钟超时由本侧强杀
- 工具桥：每次子调用过统一审批门（channel=None 语义，同 workflow 引擎样板）
  + EntityRegistry.execute_tool；输出/编排/交互类工具在脚本内不可用
- 子调用完整返回或明确拒绝超限数据；交付给脚本后提交展示回执，分页由脚本控制。

模型可见：打印输出保留首尾，异常与超时附已打印的进度、按顺序的子调用状态和未决句柄。
Token 影响：仅异常时增加最近十二条回执和汇总，按名称查询声明只在子进程内使用。
缓存影响：只处理工具响应，不修改稳定前缀。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import uuid
from io import StringIO
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.cancellation import ToolCancelled
from core.config import get_config_int
from core.log import log
from core.process import managed_process
from core.sanitizer import truncate_middle
from core.tool_errors import ErrorCause, tool_error
from core.tool_results import PresentedToolResult, error_brief

from .bridge import dispatch, failure_evidence, pending_handles

_CHILD_ENV_KEYS = (
    "PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "TMPDIR",
    "SYSTEMROOT", "COMSPEC", "PATHEXT",
)

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _child_env() -> Dict[str, str]:
    """子进程环境：白名单继承（防敏感变量泄露）+ 资源上限参数。"""
    env = {k: os.environ[k] for k in _CHILD_ENV_KEYS if k in os.environ}
    env["PYTHONIOENCODING"] = "utf-8"
    env["ANELF_CODEBOX_MEM_MB"] = str(get_config_int("codebox_memory_limit_mb", 1024))
    return env


class _ScriptOutput:
    """按字符预算收集脚本输出。周期性压缩中间内容，避免反复复制长输出。"""

    def __init__(self, limit: int) -> None:
        self.limit = max(0, limit)
        self._buffer = StringIO()

    def write(self, piece: str) -> None:
        if not self.limit:
            return
        self._buffer.write(piece)
        if self._buffer.tell() > self.limit * 2:
            # 多保留一个字符让最终渲染识别省略，只在最终输出中插入一次标记。
            ends = truncate_middle(self._buffer.getvalue(), self.limit + 1, head_ratio=0.5, marker="")
            self._buffer = StringIO()
            self._buffer.write(ends)

    def render(self, limit: int | None = None) -> str:
        size = self.limit if limit is None else min(self.limit, limit)
        return truncate_middle(self._buffer.getvalue(), size, head_ratio=0.5, marker="\n…（中间输出已截断）…\n").strip()


async def run_script(code: str, *, timeout: int = 0, workspace_root: str = "") -> str:
    """在一次性子进程中运行编排脚本，返回结果文本（成功）或统一错误 JSON。

    成功结果形如「[代码编排] 完成：N 次工具调用（M 次失败），耗时 Xs\\n<打印输出>」；
    失败为 tool_error JSON（顶层 error 键是框架各处的失败判定信号）。
    """
    if not code.strip():
        return tool_error("脚本为空", cause=ErrorCause.PARAM,
                          hint="传入 Python 脚本源码；脚本内用 tools.<工具名>(参数=值) 调用工具")
    default_timeout = get_config_int("codebox_default_timeout", 120)
    max_timeout = get_config_int("codebox_max_timeout", 600)
    try:
        timeout = int(timeout) if timeout else default_timeout
    except (TypeError, ValueError):
        timeout = default_timeout
    timeout = max(1, min(timeout, max_timeout))

    if not workspace_root:
        from entities.filesystem.paths import get_workspace_root
        workspace_root = get_workspace_root()
    work_dir = Path(workspace_root) / ".codebox"
    work_dir.mkdir(parents=True, exist_ok=True)
    script_path = work_dir / f"script-{uuid.uuid4().hex[:8]}.py"
    script_path.write_text(code, encoding="utf-8")

    env = _child_env()
    env["ANELF_CODEBOX_CPU_S"] = str(timeout + 60)
    output = _ScriptOutput(get_config_int("codebox_output_chars", 20000))
    max_calls = get_config_int("codebox_max_tool_calls", 100)
    result_cap = max(1024, get_config_int("codebox_max_result_chars", 2_000_000))

    started = time.monotonic()
    budget = asyncio.timeout(timeout)
    ledger: List[Dict[str, Any]] = []
    pending_tool = ""
    stderr_tail = bytearray()
    done_info: Optional[Dict[str, Any]] = None

    def interrupted() -> dict[str, Any]:
        return dict(pending_tool=pending_tool, output_so_far=output.render(4000),
                    **failure_evidence(ledger, pending_tool, uncertain=True))

    try:
        async with budget, managed_process(
            sys.executable,
            str(_REPO_ROOT / "entities" / "codebox" / "runner.py"),
            str(script_path),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=workspace_root,
            env=env,
            limit=1024 * 1024,
        ) as proc:
            await _reply(proc, {"f": "start"})
            assert proc.stdout is not None  # stdout=PIPE 必然存在（mypy 收窄）

            async def _pump_stderr() -> None:
                assert proc.stderr is not None
                while chunk := await proc.stderr.read(8192):
                    stderr_tail.extend(chunk)
                    del stderr_tail[:-4000]

            stderr_task = asyncio.create_task(_pump_stderr())
            try:
                while raw := await proc.stdout.readline():
                    line = raw.decode("utf-8", "replace").strip()
                    if not line:
                        continue
                    try:
                        frame = json.loads(line)
                    except ValueError:
                        frame = None
                    # 绕过协议的原始输出与正常打印共用一份容量，避免无界缓存。
                    kind = frame.get("f") if isinstance(frame, dict) else None
                    if kind not in ("call", "done"):
                        text = str(frame.get("text", "")) if kind in ("out", "err") else line + "\n"
                        output.write(("[stderr] " if kind == "err" else "") + text)
                    elif kind == "call":
                        if len(ledger) >= max_calls:
                            await _reply(proc, {
                                "f": "ret", "id": frame.get("id"), "ok": False,
                                "error": f"单次运行工具调用上限 {max_calls} 次已达；"
                                         "请缩小本次任务范围，剩余工作拆到下一次 run_python",
                            })
                            continue
                        pending_tool = str(frame.get("tool") or "")
                        result = await dispatch(pending_tool, frame.get("args") or {}, result_cap)
                        ledger.append(result["ledger"])
                        pending_tool = ""
                        payload: Dict[str, Any] = {"f": "ret", "id": frame.get("id"), "ok": result["ok"]}
                        if result["ok"]:
                            payload["result"] = result["result"]
                        else:
                            payload["error"] = result["error"]
                        await _reply(proc, payload)
                    elif kind == "done":
                        done_info = frame
                        break
            finally:
                stderr_task.cancel()
                await asyncio.gather(stderr_task, return_exceptions=True)

    except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
        if not budget.expired():
            if isinstance(exc, asyncio.TimeoutError):
                raise
            raise ToolCancelled(tool_error(
                "脚本已停止，先核验已有操作，勿整批重做", cause=ErrorCause.USER_CANCEL, retryable=False,
                cancelled=True, **interrupted(),
            )) from exc
    except (OSError, ValueError) as exc:
        return tool_error(
            f"脚本进程通信中断: {error_brief(str(exc), 300)}", cause=ErrorCause.INTERNAL, retryable=False,
            hint="先核验已发生的操作，勿整批重做", **interrupted(),
        )
    finally:
        try:
            script_path.unlink(missing_ok=True)
        except OSError as exc:
            log(f"清理临时脚本失败: {exc}", "WARNING", tag="代码编排")

    elapsed = time.monotonic() - started
    failed_calls = sum(1 for c in ledger if not c["ok"])

    if budget.expired():
        return tool_error(
            f"脚本运行超时（{timeout}s），进程已强制终止",
            cause=ErrorCause.TIMEOUT, retryable=False,
            hint="已调用的工具可能生效；先只读核验状态或产物，保留已完成部分，再决定续做范围。",
            timed_out=True, timeout_seconds=timeout, **interrupted(),
        )
    if done_info is None:
        diag = stderr_tail.decode("utf-8", "replace").strip()[-1000:]
        return tool_error(
            "脚本进程异常退出（未收到收尾帧）",
            cause=ErrorCause.INTERNAL, retryable=False,
            hint=diag or "请先核验已发生的操作",
            **interrupted(),
        )
    if not done_info.get("ok"):
        tb = str(done_info.get("error") or "")
        last_line = tb.strip().splitlines()[-1] if tb.strip() else "未知异常"
        return tool_error(
            f"脚本执行异常: {error_brief(last_line, 500)}",
            cause=ErrorCause.INTERNAL, retryable=False,
            hint="先核对 receipts 和实际状态，已完成或受理的步骤勿重复。异常见 output_so_far。",
            **failure_evidence(ledger, failed_call=done_info.get("failed_call", 0)),
            output_so_far=truncate_middle(output.render(4000) + "\n" + tb, 4000, head_ratio=0.35),
        )

    handles = pending_handles(ledger)
    untracked = any(c["status"] == "accepted" and not c.get("task_ids") for c in ledger)
    state = "已受理，等待子任务" if handles or untracked else "完成"
    header = f"[代码编排] {state}：{len(ledger)} 次工具调用"
    if failed_calls:
        header += f"（{failed_calls} 次失败，见输出中的 ToolError 处理）"
    header += f"，耗时 {elapsed:.1f}s"
    text = f"{header}\n{output.render() or '（脚本无输出）'}"
    if handles or untracked:
        return json.dumps({
            "status": "accepted", "pending_ids": handles, "output": text,
            **({"untracked": True} if untracked else {}),
        }, ensure_ascii=False)
    return text


async def _reply(proc: asyncio.subprocess.Process, payload: Dict[str, Any]) -> None:
    """向子进程写入一帧响应（stdin 是 parent→child 唯一通道）。"""
    assert proc.stdin is not None
    proc.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode())
    await proc.stdin.drain()
    result = payload.get("result")
    if isinstance(result, PresentedToolResult):
        result.acknowledge(str(result))
