"""A4 run_in_background 后台 shell 执行测试。"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time

import pytest
from shell_helpers import python_command

from agent.mind.background.tasks import BackgroundTaskRegistry
from entities.filesystem import shell_background, tools


def test_summary_limits_characters_not_bytes_and_waits_for_split_utf8(tmp_path):
    path = tmp_path / "output.log"
    text = "构建通过🌍" * 610
    path.write_bytes(text.encode("utf-8") + b"\xf0\x9f")
    assert shell_background._tail(str(path), 2000, complete=False) == text[-2000:]
    assert shell_background._tail(str(path), 2000) == text[-1999:] + "�"


@pytest.fixture()
def workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(tools, "_load_config", lambda: None)
    monkeypatch.setattr(tools, "_ws_root", lambda: str(tmp_path))
    monkeypatch.setattr(tools, "_SANDBOX", True)
    from entities.filesystem import shell_state
    monkeypatch.setattr(shell_state, "_cwds", shell_state.WorkingDirectories())
    return tmp_path


@pytest.fixture()
def registry(monkeypatch):
    reg = BackgroundTaskRegistry()
    monkeypatch.setattr(shell_background, "get_background_registry", lambda: reg)
    return reg


class TestLaunchBackground:
    def test_missing_registry_never_returns_unmanageable_process(self, workspace, monkeypatch):
        monkeypatch.setattr(shell_background, "get_background_registry", lambda: None)
        result = json.loads(tools.run_shell_command(
            python_command("open('orphan','w').close()"), run_in_background=True))
        assert result["outcome"] == "not_started" and "task_id" not in result
        assert not (workspace / "orphan").exists() and not (workspace / ".tool-results").exists()

    async def test_background_retains_declared_probe_status(self, workspace, monkeypatch):
        registry = BackgroundTaskRegistry(loop=asyncio.get_running_loop())
        monkeypatch.setattr(shell_background, "get_background_registry", lambda: registry)
        try:
            result = json.loads(await asyncio.to_thread(
                tools.run_shell_command, python_command("import sys;sys.exit(1)"),
                run_in_background=True, expected_exit_codes=[1]))
            assert result["status"] == "accepted"
            completion, = (await registry.wait_any("_global", 5, task_id=result["task_id"])).completions
            assert completion.success and "退出码 1" in completion.summary and "预期" in completion.summary
        finally:
            await registry.close()

    def test_monitor_failure_reclaims_started_process(self, workspace, registry, monkeypatch):
        from unittest.mock import Mock

        from core.process import OwnedProcess

        started: list[OwnedProcess] = []
        registered, unregistered = Mock(), Mock()

        def spawn(command: str | list[str], **kwargs: object) -> OwnedProcess:
            child = OwnedProcess(command, **kwargs)
            started.append(child)
            return child

        monkeypatch.setattr(shell_background, "OwnedProcess", spawn)
        monkeypatch.setattr(shell_background, "register_child", registered)
        monkeypatch.setattr(shell_background, "unregister_child", unregistered)
        monkeypatch.setattr(threading.Thread, "start", Mock(side_effect=RuntimeError("thread limit")))
        result = shell_background.launch_background(
            python_command("import time; time.sleep(30)"), str(workspace), str(workspace))
        assert result["outcome"] == "unknown" and not result["retryable"]
        assert not registry.running("_global")
        child, = started
        registered.assert_called_once_with(child.proc.pid, "shell")
        # 直接核对拥有的进程已完成 wait，避免按可能复用的 PID 推断存活。
        assert child.proc.returncode is not None
        unregistered.assert_called_once_with(child.proc.pid)

    async def test_shutdown_rejects_launch_before_process_or_output_creation(self, workspace, registry, monkeypatch):
        from unittest.mock import Mock

        await registry.close()
        spawn = Mock()
        monkeypatch.setattr(shell_background.subprocess, "Popen", spawn)
        result = shell_background.launch_background("must not execute", str(workspace), str(workspace))
        assert result.get("error")
        spawn.assert_not_called()
        assert not (workspace / ".tool-results").exists()

    def test_failed_launch_settles_admitted_task_without_unclaimed_notification(self, workspace, registry, monkeypatch):
        from unittest.mock import Mock

        notify = Mock()
        registry.set_unclaimed_callback(notify)
        monkeypatch.setattr(shell_background.subprocess, "Popen", Mock(side_effect=OSError("spawn failed")))
        result = shell_background.launch_background("cannot start", str(workspace), str(workspace))
        assert result.get("error")
        assert not registry.running("_global")
        assert len(registry.completed("_global")) == 1 and not registry.completed("_global")[0].success
        notify.assert_not_called()

    def test_returns_task_info_immediately(self, workspace, registry):
        result = shell_background.launch_background(python_command("import time; time.sleep(0.2); print('done')"), str(workspace), str(workspace))
        assert result["ok"] and result["background"]
        assert result["task_id"]
        assert os.path.isfile(result["output_file"])  # 文件由 Popen 创建
        # 等待完成
        deadline = time.time() + 5
        while time.time() < deadline:
            if not registry.running("_global"):
                break
            time.sleep(0.05)
        completed = registry.completed("_global")
        assert len(completed) == 1
        assert completed[0].success
        assert "done" in completed[0].summary

    def test_failure_exit_code_reported(self, workspace, registry):
        shell_background.launch_background("exit 7", str(workspace), str(workspace))
        deadline = time.time() + 5
        while time.time() < deadline:
            if not registry.running("_global"):
                break
            time.sleep(0.05)
        completed = registry.completed("_global")
        assert completed and not completed[0].success
        assert "退出码 7" in completed[0].summary

    def test_output_written_to_file(self, workspace, registry):
        result = shell_background.launch_background(python_command("print('line1'); print('line2')"), str(workspace), str(workspace))
        deadline = time.time() + 5
        while time.time() < deadline:
            if not registry.running("_global"):
                break
            time.sleep(0.05)
        with open(result["output_file"]) as f:
            content = f.read()
        assert "line1" in content and "line2" in content

    def test_bad_command_start_failure(self, workspace, registry):
        result = shell_background.launch_background("cd /nonexistent_dir_xyz_123", "/nonexistent_dir_xyz_123", str(workspace))
        assert "error" in result

    def test_timeout_alerts_without_killing(self, workspace, registry):
        """超时是提醒不是击杀：到预期时长向 AI 报告进度，任务继续运行至自然结束。"""
        alerts: list = []
        registry.set_alert_callback(
            lambda scope, desc, detail, tid: alerts.append((scope, desc, detail, tid)))
        release = workspace / "release"
        shell_background.launch_background(
            python_command("import time; from pathlib import Path; print('start'); "
                           "exec(\"while not Path('release').exists(): time.sleep(0.01)\")"),
            str(workspace), str(workspace), timeout_sec=0.3)
        try:
            deadline = time.time() + 5
            while time.time() < deadline and not alerts:
                time.sleep(0.05)
            # 提醒可能早于解释器输出；进程在测试放行前不会自行完成。
            assert alerts and alerts[0][0] == "_global"
            assert "已运行" in alerts[0][2] and "勤勤恳恳" in alerts[0][2]
            assert alerts[0][3]  # task_id 已随提醒带出，AI 无需再查
            assert len(registry.running("_global")) == 1
        finally:
            release.touch()
        # 继续等待自然结束：正常完成（成功），不因超时失败
        deadline = time.time() + 8
        while time.time() < deadline:
            if not registry.running("_global"):
                break
            time.sleep(0.05)
        completed = registry.completed("_global")
        assert completed and completed[0].success
        assert "退出码 0" in completed[0].summary
        assert "start" in completed[0].summary

    def test_terminate_while_process_is_starting(self, workspace, registry, monkeypatch):
        """进程创建期间也可取消：启动完成后立即击杀，并按终止态结算。"""
        real_popen = shell_background.subprocess.Popen
        popen_entered = threading.Event()
        allow_popen = threading.Event()
        launch_result = {}

        def gated_popen(*args, **kwargs):
            popen_entered.set()
            assert allow_popen.wait(5), "测试门控未及时放行"
            return real_popen(*args, **kwargs)

        monkeypatch.setattr(shell_background.subprocess, "Popen", gated_popen)
        launcher = threading.Thread(target=lambda: launch_result.update(shell_background.launch_background(
            python_command("import time; time.sleep(0.2)"), str(workspace), str(workspace))))
        launcher.start()
        try:
            assert popen_entered.wait(5)
            task_id = registry.running("_global")[0].task_id
            termination = registry.terminate("_global", task_id)
        finally:
            allow_popen.set()
            launcher.join(5)

        assert not launcher.is_alive()
        deadline = time.time() + 5
        while registry.running("_global") and time.time() < deadline:
            time.sleep(0.02)
        completed = registry.completed("_global")
        assert termination["ok"] and termination["terminated"]
        assert launch_result["ok"]
        assert completed and not completed[0].success
        assert "已被 AI 终止" in completed[0].summary

    def test_terminate_kills_process(self, workspace, registry):
        """AI 决策终止：terminate 发整组击杀信号，任务以终止态完成并通知。"""
        shell_background.launch_background(python_command("import time; time.sleep(30)"), str(workspace), str(workspace))
        task_id = registry.running("_global")[0].task_id
        result = registry.terminate("_global", task_id)
        assert result["ok"] and result["terminated"]
        deadline = time.time() + 8
        while time.time() < deadline:
            if not registry.running("_global"):
                break
            time.sleep(0.05)
        completed = registry.completed("_global")
        assert completed and not completed[0].success
        assert "已被 AI 终止" in completed[0].summary

    async def test_owner_scope_registration(self, workspace, monkeypatch):
        """与运行时一致，在所属会话的事件循环中确认登记和结算。"""
        registry = BackgroundTaskRegistry(loop=asyncio.get_running_loop())
        monkeypatch.setattr(shell_background, "get_background_registry", lambda: registry)
        monkeypatch.setattr(shell_background, "get_owner_scope", lambda: "user_test:1")
        result = shell_background.launch_background("echo scoped", str(workspace), str(workspace))
        assert [info.task_id for info in registry.running("user_test:1")] == [result["task_id"]]
        assert registry.running("_global") == []
        async with asyncio.timeout(5):
            completed = await registry.wait_for_results("user_test:1", [result["task_id"]])
        assert len(completed) == 1 and completed[0].success and "scoped" in completed[0].summary
        await registry.close()


class TestToolIntegration:
    @pytest.mark.parametrize("background", [True, "true"])
    def test_run_shell_command_background(self, workspace, registry, monkeypatch, background):
        monkeypatch.setattr(shell_background, "get_owner_scope", lambda: "_global")
        out = json.loads(tools.run_shell_command("echo bg_test", run_in_background=background))
        assert out["background"] is True
        assert "task_id" in out
        deadline = time.time() + 5
        while time.time() < deadline:
            if not registry.running("_global"):
                break
            time.sleep(0.05)
        completed = registry.completed("_global")
        assert completed and "bg_test" in completed[0].summary

    def test_run_shell_command_background_explicit_timeout_alerts(self, workspace, registry, monkeypatch):
        """模型显式传 timeout 时后台生效为预期时长：超过发提醒、不终止，
        终止由 AI 用 terminate 决策（参数不再被后台分支丢弃）。"""
        monkeypatch.setattr(shell_background, "get_owner_scope", lambda: "_global")
        alerts: list = []
        registry.set_alert_callback(
            lambda scope, desc, detail, tid: alerts.append(detail))
        out = json.loads(tools.run_shell_command(
            python_command("import time; time.sleep(30)"), timeout=1, run_in_background=True))
        assert out["timeout_seconds"] == 1
        deadline = time.time() + 5
        while time.time() < deadline and not alerts:
            time.sleep(0.05)
        assert alerts  # 收到超时提醒
        assert len(registry.running("_global")) == 1  # 仍在运行，未被击杀
        task_id = out["task_id"]
        assert registry.terminate("_global", task_id)["ok"]  # 清场 = AI 终止
        deadline = time.time() + 8
        while time.time() < deadline:
            if not registry.running("_global"):
                break
            time.sleep(0.05)
        assert not registry.running("_global")


async def test_simultaneous_shells_keep_independent_output_files(workspace, registry):
    first = shell_background.launch_background(python_command("print('FIRST_UNIQUE_OUTPUT')"), str(workspace), str(workspace))
    second = shell_background.launch_background(python_command("print('SECOND_UNIQUE_OUTPUT')"), str(workspace), str(workspace))
    assert first["output_file"] != second["output_file"]
    deadline = asyncio.get_running_loop().time() + 5
    while registry.running("_global") and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(.02)
    assert not registry.running("_global")
    with open(first["output_file"], encoding="utf-8") as stream:
        assert stream.read().strip() == "FIRST_UNIQUE_OUTPUT"
    with open(second["output_file"], encoding="utf-8") as stream:
        assert stream.read().strip() == "SECOND_UNIQUE_OUTPUT"
    await registry.close()
