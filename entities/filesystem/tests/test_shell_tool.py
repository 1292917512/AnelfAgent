"""run_shell_command 语义测试（cwd 持久/输出落盘/超时）。"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest
from shell_helpers import python_command

from entities.filesystem import shell_state, tools


@pytest.fixture()
def workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(tools, "_load_config", lambda: None)
    monkeypatch.setattr(tools, "_ws_root", lambda: str(tmp_path))
    monkeypatch.setattr(tools, "_SANDBOX", True)
    monkeypatch.setattr(shell_state, "_cwds", shell_state.WorkingDirectories())
    return tmp_path


def _run(command: str, timeout: int = 30):
    return json.loads(tools.run_shell_command(command, timeout=timeout))


def test_project_directory_and_status_across_native_shells(workspace: Path) -> None:
    project = workspace / "示例 project & docs"
    project.mkdir()
    (project / "pyproject.toml").write_text('[project]\nname="anelf-check"\n', encoding="utf-8")
    first = _run(f'cd "{project.name}"')
    result = _run(python_command("import tomllib; print(tomllib.load(open('pyproject.toml','rb'))['project']['name'])"))
    assert first["ok"] and Path(first["shell_cwd"]).samefile(project)
    assert result["ok"] and result["stdout"] == "anelf-check"
    assert result["shell"] == ("cmd" if os.name == "nt" else "sh")
    assert _run(python_command("import sys; sys.exit(17)"))["returncode"] == 17
    assert not _run("cd nowhere")["ok"]
    assert Path(_run("echo ok")["cwd"]).samefile(project)
    reset = _run("cd ../..")
    assert Path(reset["shell_cwd"]).samefile(workspace) and "重置" in str(reset["notes"])


def test_old_foreground_result_cannot_undo_newer_directory(workspace, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from entities.filesystem import foreground

    entered, release = threading.Event(), threading.Event()
    for name in ("older", "newer"):
        (workspace / name).mkdir()
    original = foreground.run_foreground

    def delayed(*args, **kwargs):
        result = original(*args, **kwargs)
        if not entered.is_set():
            entered.set()
            assert release.wait(10)
        return result

    monkeypatch.setattr(foreground, "run_foreground", delayed)
    with ThreadPoolExecutor(max_workers=1) as workers:
        slow = workers.submit(_run, "cd older")
        try:
            assert entered.wait(5)
            assert _run("cd newer")["ok"]
        finally:
            release.set()
        assert slow.result()["ok"]
    assert Path(_run("echo ok")["cwd"]).samefile(workspace / "newer")


def test_directory_ledger_eviction_and_reset_invalidate_pending_receipts():
    directories = shell_state.WorkingDirectories(limit=1)
    first = directories.begin("a")
    second = directories.begin("b")
    assert not directories.confirm(first, "/old")
    assert directories.current("a").path == ""
    directories.clear()
    assert not directories.confirm(second, "/also-old")
    assert directories.current("b").path == ""


@pytest.mark.parametrize("arguments", [{"timeout": 1}, {"timeout": 20, "_timeout": 1}])
async def test_shell_timeout_reaps_descendant_and_keeps_progress(workspace: Path, arguments: dict[str, int]) -> None:
    import time

    import psutil

    from core.entity import EntityRegistry

    command = python_command("import os,time; print(os.getpid(),flush=True); time.sleep(5)")
    started = time.monotonic()
    receipt = json.loads(await EntityRegistry.execute_tool("run_shell_command", json.dumps({"command": command, **arguments})))
    elapsed = time.monotonic() - started
    assert receipt["timed_out"] and receipt["outcome"] == "unknown"
    assert receipt["timeout_seconds"] == 1 and not receipt["retryable"]
    assert elapsed < 4, elapsed
    pid = int(receipt["stdout"])
    try:
        proc = psutil.Process(pid)
        until = time.monotonic() + 2
        while proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE:
            assert time.monotonic() < until, f"子进程 {pid} 未回收"
            time.sleep(.02)
    except psutil.NoSuchProcess:
        return


async def test_default_shell_deadline_leaves_time_for_partial_receipt(workspace, monkeypatch) -> None:
    from time import monotonic

    from core.cancellation import current_tool_deadline
    from core.command import CommandResult
    from core.entity import EntityRegistry

    deadlines: list[float] = []

    def timeout(command: str, *, timeout_sec: int, keep_partial_output: bool, **kwargs: object) -> CommandResult:
        assert timeout_sec == 120 and keep_partial_output
        deadlines.append((current_tool_deadline.get() or 0) - monotonic())
        return CommandResult(False, "已扫描 3 项", "命令超时 (120s)\n中断", timed_out=True)

    monkeypatch.setattr("core.command.run_command", timeout)
    receipt = json.loads(await EntityRegistry.execute_tool("run_shell_command", '{"command":"echo progress"}'))
    assert len(deadlines) == 1 and deadlines[0] > 120
    assert not receipt["ok"] and receipt["cause"] == "timeout"
    assert receipt["timed_out"] and receipt["timeout_seconds"] == 120 and "returncode" not in receipt
    assert receipt["retryable"] is False and receipt["outcome"] == "unknown"
    assert "已扫描 3 项" in receipt["stdout"] and "中断" in receipt["stderr"]
    assert "run_in_background" in receipt["hint"]


def test_python_timeout_does_not_claim_safe_retry(workspace, monkeypatch):
    from unittest.mock import Mock

    from core.command import CommandResult

    run = Mock(return_value=CommandResult(False, "stage 1", "命令超时", timed_out=True))
    monkeypatch.setattr("core.command.run_command", run)
    result = json.loads(tools.python_exec("write_then_wait()", timeout=1))
    assert result["cause"] == "timeout"
    assert result["retryable"] is False and result["outcome"] == "unknown"
    assert result["stdout"] == "stage 1"
    run.assert_called_once()


def test_explicit_interpreter_and_directory_are_scoped_to_one_command(workspace: Path) -> None:
    nested = workspace / "nested"
    nested.mkdir()
    engine = "powershell" if os.name == "nt" else "bash"
    command = "Write-Output $PWD.ProviderPath" if os.name == "nt" else "pwd"
    result = json.loads(tools.run_shell_command(command, shell=engine, work_dir="nested"))
    assert result["ok"] and result["shell"] == engine
    assert Path(result["stdout"]).samefile(nested)
    assert Path(result["shell_cwd"]).samefile(workspace)
    for bad in ({"work_dir": ".."}, {"work_dir": "missing"}, {"shell": "unknown"}):
        assert "error" in json.loads(tools.run_shell_command("echo unexpected", **bad))


@pytest.mark.skipif(not shutil.which("pwsh"), reason="需要 PowerShell Core")
def test_powershell_retains_directory_and_reports_failures(workspace: Path) -> None:
    child = workspace / "demo"
    child.mkdir()
    result = json.loads(tools.run_shell_command("Set-Location -LiteralPath demo", shell="pwsh"))
    assert result["ok"] and Path(result["shell_cwd"]).samefile(child)
    failure = json.loads(tools.run_shell_command("Get-Item -LiteralPath missing-item", shell="pwsh"))
    assert not failure["ok"] and failure["returncode"] != 0 and "missing-item" in failure["stderr"]


async def test_execution_signal_stops_shell_and_keeps_progress(workspace: Path) -> None:
    import asyncio

    from core.cancellation import ExecutionSignal, execution_signal

    signal = ExecutionSignal("test", "run")
    command = python_command("import time; print('started',flush=True); open('ready','w').close(); time.sleep(15)")
    with execution_signal(signal):
        task = asyncio.create_task(asyncio.to_thread(_run, command))
        async with asyncio.timeout(8):
            while not (workspace / "ready").exists():
                await asyncio.sleep(.02)
            signal.request("stop")
            result = await task
    assert result["cancelled"] and result["outcome"] == "unknown" and result["retryable"] is False
    assert result["stdout"] == "started"


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell 语义")
class TestShellCwd:
    def test_cwd_persists_across_commands(self, workspace):
        (workspace / "subdir").mkdir()
        assert _run("cd subdir")["ok"]
        result = _run("pwd -P")
        assert result["ok"]
        assert result["stdout"].endswith("subdir")

    def test_receipt_distinguishes_start_and_next_directory(self, workspace: Path) -> None:
        (workspace / "subdir").mkdir()
        result = _run("cd subdir")
        assert result["cwd"] == str(workspace)
        assert result["shell_cwd"] == str(workspace / "subdir")
        assert result["workspace_root"] == str(workspace)
        assert _run("pwd -P")["cwd"] == result["shell_cwd"]

    def test_drift_outside_workspace_resets(self, workspace):
        _run("cd /tmp")
        result = _run("pwd -P")
        assert os.path.abspath(result["stdout"]) == os.path.abspath(str(workspace))

    def test_reset_note_reported(self, workspace):
        result = _run("cd /tmp")
        assert any("重置" in n for n in result.get("notes", []))

    def test_sandbox_disabled_allows_drift(self, workspace, monkeypatch):
        monkeypatch.setattr(tools, "_SANDBOX", False)
        _run("cd /tmp")
        result = _run("pwd -P")
        assert result["stdout"] == "/tmp" or result["stdout"].startswith("/private/tmp")

    def test_exit_code_preserved(self, workspace):
        result = _run("exit 3")
        assert result["ok"] is False

    def test_stderr_captured(self, workspace):
        result = _run("echo oops 1>&2")
        assert "oops" in result["stderr"]


class TestOutputPersistence:
    def test_incomplete_codepoint_and_binary_tail_keep_status(self, workspace: Path) -> None:
        result = _run(python_command("import sys; sys.stdout.buffer.write(b'a'*180000 + bytes([255,240,159]))"))
        assert result["returncode"] == 0
        assert Path(result["persisted"]).read_text(encoding="utf-8").endswith("��")

    @pytest.mark.parametrize("writable", [True, False])
    def test_failed_command_retains_stderr_cause_and_exit_status(self, workspace, writable):
        if not writable:
            (workspace / ".tool-results").write_text("occupied")
        result = _run(python_command("import sys; sys.stderr.write('  start' + 'x'*3000 + 'root cause' + chr(10)); sys.exit(3)"))
        assert not result["ok"] and result["returncode"] == 3
        assert "start" in result["stderr"] and "root cause" in result["stderr"]
        assert "start" in result["error"] and result["error"].endswith("root cause")
        assert "persisted-output" not in result["error"] and "未能保存" not in result["error"]
        assert "persisted" not in result
        if writable:
            assert Path(result["persisted_stderr"]).read_text(encoding="utf-8") == "  start" + "x"*3000 + "root cause\n"
        else:
            assert "persisted_stderr" not in result and "未能保存" in result["stderr"]

    def test_small_output_inline(self, workspace):
        result = _run("echo hello")
        assert result["stdout"] == "hello"
        assert "persisted" not in result
        assert result["returncode"] == 0
        assert result["cwd"] == result["shell_cwd"] == str(workspace)

    def test_large_output_persisted(self, workspace):
        result = _run(python_command("print(*range(1, 200001), sep=chr(10))"))
        assert "persisted" in result
        assert "<persisted-output>" in result["stdout"]
        path = result["persisted"]
        assert os.path.isfile(path)
        with open(path) as f:
            full = f.read()
        assert "200000" in full
        assert len(result["stdout"]) < shell_state.MAX_OUTPUT_CHARS + 500

    def test_timeout_clamped(self, workspace):
        # 不真正触发超时，只验证钳制不报错
        result = _run("echo ok", timeout=99999)
        assert result["ok"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell 语义")
class TestRedundantWorkspacePrefix:
    def test_note_on_redundant_prefix(self, workspace):
        result = _run(f"ls {workspace.name}/nope")
        assert result["ok"] is False
        assert any("前缀多余" in n for n in result.get("notes", []))

    def test_no_note_without_prefix(self, workspace):
        result = _run("ls nope_such_dir")
        assert result["ok"] is False
        assert not any("前缀多余" in n for n in result.get("notes", []))


class TestRedundantWorkspacePrefixHelper:
    def test_real_nested_path_and_changed_cwd_are_not_misdiagnosed(self, workspace: Path) -> None:
        nested = workspace / workspace.name
        nested.mkdir()
        (nested / "x").write_text("x", encoding="utf-8")
        assert tools._redundant_workspace_prefix(f"cat {workspace.name}/x") is None
        assert tools._redundant_workspace_prefix(f"cat {workspace.name}/missing", str(nested)) is None

    def test_hit(self, workspace):
        assert tools._redundant_workspace_prefix(f"ls {workspace.name}/x") == f"{workspace.name}/x"

    def test_quoted_path(self, workspace):
        cmd = f"ls '{workspace.name}/a b'"
        assert tools._redundant_workspace_prefix(cmd) == f"{workspace.name}/a b"

    def test_miss(self, workspace):
        assert tools._redundant_workspace_prefix("ls x") is None
        # 同名前缀但非路径（无斜杠）不误报
        assert tools._redundant_workspace_prefix(f"cat {workspace.name}_notes.md") is None

    def test_double_prefix_suggests_dot(self, workspace):
        result = _run(f"ls {workspace.name}/{workspace.name}/")
        assert result["ok"] is False
        assert any("直接写 . 即可" in n for n in result.get("notes", []))


class TestMemoryKeyNote:
    """便签索引键（memory/*.md）触碰 shell：事前拦截（键误用/便签树直访）+ 事后键空间归因。"""

    @staticmethod
    def _notes_root(workspace, monkeypatch, files=()):
        from core import path as core_path

        data_dir = workspace / "dataroot" / "memory"
        data_dir.mkdir(parents=True)
        for name in files:
            (data_dir / name).write_text("hb\n", encoding="utf-8")
        monkeypatch.setitem(core_path._PATH_OVERRIDES, "MEMORY_DIR", str(data_dir))
        return data_dir

    def test_key_misuse_blocked_before_execution(self, workspace, monkeypatch):
        """便签树内存在的键在执行前拦截（事故命令 tail -n 50 memory/xxx.md 同款）。"""
        self._notes_root(workspace, monkeypatch, files=["heartbeat.md"])
        result = _run("tail -n 50 memory/heartbeat.md")
        assert result["guard"] == "memory_notes"
        assert result["cause"] == "param" and result["retryable"] is False
        assert "read_memory_file" in result["hint"]
        assert "stdout" not in result  # 未消耗一次执行

    def test_absolute_path_into_notes_root_blocked(self, workspace, monkeypatch):
        data_dir = self._notes_root(workspace, monkeypatch, files=["heartbeat.md"])
        result = _run(f"cat {data_dir / 'heartbeat.md'}")
        assert result["guard"] == "memory_notes"

    def test_background_command_blocked_too(self, workspace, monkeypatch):
        self._notes_root(workspace, monkeypatch, files=["heartbeat.md"])
        result = json.loads(
            tools.run_shell_command("tail memory/heartbeat.md", run_in_background=True)
        )
        assert result["guard"] == "memory_notes"

    def test_note_without_real_file_still_states_namespace(self, workspace, monkeypatch):
        self._notes_root(workspace, monkeypatch)
        result = _run("cat memory/gone.md")
        assert result["ok"] is False
        assert any("便签索引键" in n for n in result.get("notes", []))

    def test_no_note_when_file_exists_in_cwd(self, workspace):
        (workspace / "memory").mkdir()
        (workspace / "memory" / "local.md").write_text("x\n", encoding="utf-8")
        result = _run("cat memory/local.md no_such_file")
        assert result["ok"] is False
        assert not any("便签索引键" in n for n in result.get("notes", []))


class TestMissingModuleHint:
    """uv venv 缺失模块错误（No module named pip/xxx）的环境事实提示。"""

    @staticmethod
    def _uv_managed(monkeypatch):
        monkeypatch.setattr(tools, "shell_python", lambda: ("python", "/project/bin/python"))
        monkeypatch.setattr(
            tools, "detect_env_manager",
            lambda p: {"manager": "uv", "uv_managed": True, "uv_version": "0.9"},
        )

    def test_fact_hint_no_commands(self, monkeypatch):
        self._uv_managed(monkeypatch)
        hint = tools._missing_module_hint("x: No module named pip", "")
        assert hint and "不含 pip" in hint
        # 只陈述事实：不出现操作命令
        assert "uv pip install" not in hint and "uv add" not in hint

    def test_quoted_module_variant(self, monkeypatch):
        self._uv_managed(monkeypatch)
        hint = tools._missing_module_hint("", "ModuleNotFoundError: No module named 'paramiko'")
        assert hint and "uv" in hint and "pip" not in hint

    def test_no_hint_for_non_uv(self, monkeypatch):
        monkeypatch.setattr(
            tools, "detect_env_manager",
            lambda p: {"manager": "pip", "uv_managed": False, "uv_version": None},
        )
        assert tools._missing_module_hint("", "No module named 'x'") is None

    def test_no_hint_without_match(self):
        assert tools._missing_module_hint("all good", "") is None

    def test_note_in_failure_result(self, workspace, monkeypatch):
        self._uv_managed(monkeypatch)
        result = _run(python_command("import sys; print('No module named pip', file=sys.stderr); sys.exit(1)"))
        assert result["ok"] is False
        assert any("不含 pip" in n for n in result.get("notes", []))


class TestShellFailureFeedback:
    async def test_expected_status_is_opt_in_and_validated_before_launch(self, workspace: Path) -> None:
        from core.entity import EntityRegistry

        command = python_command("import sys;open('probe','a').write('x');print('none');sys.exit(1)")
        params = {"command": command, "expected_exit_codes": [1]}
        result = json.loads(await EntityRegistry.execute_tool("run_shell_command", json.dumps(params)))
        assert result["ok"] and result["expected_exit"] and result["returncode"] == 1
        assert "none" in result["stdout"] and "error" not in result
        for invalid in ([True], [-1], [256]):
            params["expected_exit_codes"] = invalid
            invalid_result = json.loads(await EntityRegistry.execute_tool("run_shell_command", json.dumps(params)))
            assert invalid_result["outcome"] == "not_started" and invalid_result["cause"] == "param"
        assert (workspace / "probe").read_text() == "x"
        default = _run(command)
        assert not default["ok"] and "退出码 1" in default["error"]
        assert "none" in default["error"] and (workspace / "probe").read_text() == "xx"

    def test_stderr_kept_when_final_command_returns_zero(self, workspace: Path) -> None:
        result = _run(python_command("import sys;print('Permission denied',file=sys.stderr);print('written')"))
        assert result["ok"] and result["returncode"] == 0 and "error" not in result
        assert "written" in result["stdout"] and "Permission denied" in result["stderr"]
        assert "stderr" in result["hint"]

    @pytest.mark.parametrize("stderr,has_path_hint", [
        ("ls: agent/graph: No such file or directory", True),
        ("cd: target: Not a directory", True),
        ("IsADirectoryError: [Errno 21] Is a directory: 'dir'", True),
        ("系统找不到指定的路径。", True),
        ("Permission denied", False),
        ("", False),
    ])
    def test_failed_command_keeps_exit_status_and_targeted_hint(
        self, workspace: Path, monkeypatch: pytest.MonkeyPatch,
        stderr: str, has_path_hint: bool,
    ) -> None:
        from core.command import CommandResult

        monkeypatch.setattr("core.command.run_command",
                            lambda *args, **kwargs: CommandResult(False, "", stderr, 1))
        result = _run("echo probe")
        assert result["ok"] is False and result["returncode"] == 1
        assert result["stderr"] == stderr
        assert ("hint" in result) is has_path_hint
        assert result["cwd"] == result["shell_cwd"] == str(workspace)
        if has_path_hint:
            assert "search_files" in result["hint"]
        if not stderr:
            assert any("不足以判定原因" in note for note in result["notes"])
