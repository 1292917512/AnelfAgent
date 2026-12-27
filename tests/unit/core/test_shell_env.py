"""shell_env 环境变量卫生测试：默认值表、core.command 的补缺注入（用户值优先）。"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from shell_helpers import python_command

from core.command import decode_command_output, get_tool_version, run_command
from core.shell_env import shell_env_defaults


def test_version_uses_the_located_executable_once_and_supports_stderr(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    folder = tmp_path / "tools with spaces"
    folder.mkdir()
    if os.name == "nt":
        cli = folder / "version.cmd"
        cli.write_bytes(b"@echo off\r\n@echo example 3.2 1>&2\r\n")
    else:
        cli = folder / "version"
        cli.write_bytes(b"#!/bin/sh\necho 'example 3.2' >&2\n")
        cli.chmod(0o700)
    locate = Mock(return_value=str(cli))
    monkeypatch.setattr("core.command.which_tool", locate)
    assert get_tool_version("example") == "example 3.2"
    assert get_tool_version(str(cli)) == "example 3.2"
    locate.assert_called_once_with("example")
    assert get_tool_version(sys.executable, ["-c", "print('ignored'); raise SystemExit(1)"]) == ""


def test_expected_exit_keeps_failure_semantics_without_warning_or_raw_output(monkeypatch):
    log = Mock()
    monkeypatch.setattr("core.command.log", log)
    command = [sys.executable, "-c", "import sys; sys.stderr.write('private-output'); sys.exit(3)"]
    result = run_command(command, shell=False, expected_returncodes=(3,))
    assert not result.ok and result.returncode == 3
    assert result.stderr == "private-output"
    assert all(call.args[1] == "DEBUG" for call in log.call_args_list)
    assert all("private-output" not in call.args[0] for call in log.call_args_list)
    log.reset_mock()
    result = run_command([sys.executable, "-c", "import sys; sys.stderr.write('failure'); sys.exit(4)"],
                         shell=False, expected_returncodes=(3,))
    assert not result.ok and result.returncode == 4
    assert any(call.args[1] == "WARNING" for call in log.call_args_list)


def test_timeout_returns_unfinished_output_only_when_requested(monkeypatch) -> None:
    expired = subprocess.TimeoutExpired("cmd", 2, output="  进度\n".encode(), stderr=b"warning\n")
    run = Mock(side_effect=expired)
    monkeypatch.setattr("core.command._run_with_group_kill", run)
    monkeypatch.setattr("core.command.subprocess.run", run)
    default = run_command("cmd", timeout_sec=2)
    assert default.timed_out and not default.ok and default.returncode is None
    assert default.stdout == "" and default.stderr == "命令超时 (2s)"
    partial = run_command("cmd", timeout_sec=2, keep_partial_output=True, strip_output=False)
    assert partial.timed_out and not partial.ok and partial.returncode is None
    assert partial.stdout == "  进度\n" and partial.stderr == "命令超时 (2s)\nwarning\n"
    assert run_command("cmd", timeout_sec=2, keep_partial_output=True).stdout == "进度"


def test_command_output_preserves_utf8_and_native_windows_errors(monkeypatch):
    monkeypatch.setattr("core.command.locale.getencoding", lambda: "cp936")
    error = "系统找不到指定的文件。"
    assert decode_command_output(error.encode("cp936")) == error
    assert decode_command_output(error.encode("utf-8")) == error
    assert decode_command_output(b"\xef\xbb\xbfBLUE-42") == "BLUE-42"


class TestShellEnvDefaults:
    def test_expected_keys(self):
        env = shell_env_defaults()
        assert env["NO_COLOR"] == "1"
        assert env["TERM"] == "dumb"
        assert env["PAGER"] == "cat"
        assert env["GIT_PAGER"] == "cat"
        assert env["GH_PAGER"] == "cat"
        expected = "en_US.UTF-8" if sys.platform == "darwin" else "C.UTF-8"
        assert env["LANG"] == env["LC_ALL"] == expected

    def test_returns_copy(self):
        a = shell_env_defaults()
        a["NO_COLOR"] = "0"
        assert shell_env_defaults()["NO_COLOR"] == "1"


class TestRunCommandHygiene:
    def test_defaults_injected(self, monkeypatch):
        monkeypatch.delenv("NO_COLOR", raising=False)
        # 卫生变量未被用户环境设置时，run_command 应注入默认值
        result = run_command(
            python_command("import os; print(os.environ.get('NO_COLOR', 'missing'), end='')"), shell=True, timeout_sec=10,
        )
        assert result.ok
        assert result.stdout == "1"

    def test_user_value_wins(self):
        # 用户显式设置的同名变量优先（补缺语义，不覆盖）
        result = run_command(
            python_command("import os; print(os.environ.get('NO_COLOR', 'missing'), end='')"), shell=True, timeout_sec=10,
            env_vars={"NO_COLOR": "user-set"},
        )
        assert result.ok
        assert result.stdout == "user-set"

    def test_locale_defaults(self, monkeypatch):
        monkeypatch.delenv("LC_ALL", raising=False)
        result = run_command(
            python_command("import os; print(os.environ.get('LC_ALL', 'missing'), end='')"), shell=True, timeout_sec=10,
        )
        assert result.ok
        assert result.stdout == shell_env_defaults()["LC_ALL"]
