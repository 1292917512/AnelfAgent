"""环境工具的命令回执保真。"""

import json
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from core.command import CommandResult
from core.shell_env import DEFAULT_SHELL, Shell
from core.tool_results import extract_error_text
from entities.system import info_service, python_service, tools


def test_host_shell_does_not_override_command_and_terminal_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SHELL", "/usr/bin/fish")
    choose = Mock(return_value=Shell("zsh", "/bin/zsh"))
    monkeypatch.setattr(info_service, "resolve_shell", choose)
    system = info_service.get_system_info()
    agent = json.loads(tools.get_system_info())
    assert system["shell"] == "fish"
    assert system["command_shell"] == agent["command_shell"] == DEFAULT_SHELL
    assert system["terminal_shell"] == agent["terminal_shell"] == "zsh"
    choose.assert_called_with(interactive=True)
    choose.side_effect = FileNotFoundError("zsh")
    assert json.loads(tools.get_system_info())["terminal_shell"] is None


@pytest.mark.asyncio
async def test_dev_tool_versions_keep_discovery_order_and_partial_results(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    entries = {"Slow": "slow", "Not installed": "missing", "Usable": "ok"}
    monkeypatch.setattr(info_service, "_DEV_TOOLS", entries)
    monkeypatch.setattr(info_service, "which_tool", lambda key: None if key == "missing" else str(tmp_path / key))

    def version(path: str) -> str:
        if path == str(tmp_path / "slow"):
            raise TimeoutError
        return "1.2" if path == str(tmp_path / "ok") else ""

    monkeypatch.setattr(info_service, "get_tool_version", version)
    result = await info_service.get_dev_tools()
    assert [entry["name"] for entry in result] == list(entries)
    assert result[0]["installed"] and "version" not in result[0]
    assert not result[1]["installed"] and "path" not in result[1]
    assert result[2]["version"] == "1.2" and result[2]["path"] == str(tmp_path / "ok")


@pytest.mark.parametrize("action", ["install", "uninstall"])
def test_package_failure_retains_exit_code_and_stdout(monkeypatch: pytest.MonkeyPatch, action: str) -> None:
    monkeypatch.setattr(python_service, f"{action}_packages", lambda packages: CommandResult(False, "resolver failed", "", 3))
    payload = json.loads(getattr(tools, f"{action}_python_packages")("example-package"))
    assert payload["returncode"] == 3 and payload["ok"] is False
    assert "resolver failed" in extract_error_text(payload)


def test_uv_operations_pin_the_requested_python(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "target venv"
    python = root / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.touch()
    (root / "pyvenv.cfg").write_text("uv = 0.12", encoding="utf-8")
    monkeypatch.setenv("VIRTUAL_ENV", str(tmp_path / "other"))
    monkeypatch.setattr(python_service, "which_tool", lambda name: "/tools/uv")
    run = Mock(return_value=CommandResult(True, "[]", "", 0))
    monkeypatch.setattr(python_service, "run_command", run)
    assert python_service.get_installed_packages(str(python)) == []
    assert python_service.install_packages(["pkg"], str(python)).ok
    assert python_service.uninstall_packages(["pkg"], str(python)).ok
    assert [call.args[0][:5] for call in run.call_args_list] == [
        ["/tools/uv", "pip", action, "--python", str(python)] for action in ("list", "install", "uninstall")
    ]
    monkeypatch.setattr(python_service, "which_tool", lambda name: None)
    monkeypatch.setattr(python_service, "is_pip_available", lambda _: True)
    assert not python_service.install_packages(["pkg"], str(python)).ok
    assert run.call_count == 3


def test_conda_packages_use_the_exact_prefix_without_pip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "named env"
    (root / "conda-meta").mkdir(parents=True)
    exe = root / "python.exe"
    exe.touch()
    monkeypatch.setattr(python_service, "which_tool", lambda name: "conda")
    packages = [{"name": "some-tool", "version": "1.0"}]
    run = Mock(side_effect=[
        CommandResult(True, json.dumps(packages), "", 0),
        CommandResult(True, json.dumps({"envs": [str(root)], "active_prefix": str(root)}), "", 0),
    ])
    monkeypatch.setattr(python_service, "run_command", run)
    monkeypatch.setattr(python_service, "get_python_version_info", lambda _: None)
    assert python_service.get_installed_packages(str(exe)) == packages
    assert run.call_args.args[0] == ["conda", "list", "--prefix", str(root), "--json"]
    env, = python_service.list_conda_environments()
    assert env["is_active"] and env["path"] == str(root)


def test_host_without_pip_keeps_package_location_and_unknown_mirror(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(python_service.importlib.util, "find_spec", lambda _: None)
    run = Mock()
    monkeypatch.setattr(python_service, "run_command", run)
    info = python_service.get_python_info()
    assert info["site_packages"] and not info["pip_available"]
    assert python_service.get_pip_config()["current_mirror"] is None
    assert python_service.is_pip_available(sys.executable) is False
    run.assert_not_called()


def test_global_uv_does_not_imply_pipx(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(python_service, "which_tool", lambda name: f"/user/.local/bin/{name}")
    run = Mock(side_effect=[CommandResult(True, "uv 0.12.0", "", 0), CommandResult(True, "uvicorn 1.0", "", 0)])
    monkeypatch.setattr(python_service, "run_command", run)
    info = python_service.get_comprehensive_uv_info()
    assert info["installed"] and info["version"] == "0.12.0" and info["global_available"]
    assert not info["pipx_installed"] and info["installed_via"] is None


def test_pip_index_respects_install_overrides_and_strips_url_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(python_service, "is_pip_available", lambda _: True)
    config = "install.index-url='https://private:example@index.invalid:9000/simple?token=fake#fragment'\n" \
             "global.index-url='https://pypi.org/simple'\nglobal.trusted-host='one.invalid\\ntwo.invalid'\n"
    run = Mock(return_value=CommandResult(True, config, "", 0))
    monkeypatch.setattr(python_service, "run_command", run)
    info = json.loads(tools.get_pip_mirror_info())
    assert info["index_source"] == "install" and info["current_mirror"] == "自定义源"
    assert info["index_url"] == "https://index.invalid:9000/simple"
    assert info["trusted_hosts"] == ["one.invalid", "two.invalid"]
    assert "private" not in str(info) and "fake" not in str(info)
    run.return_value = CommandResult(True, ":env:.index-url='https://pypi.tuna.tsinghua.edu.cn/simple'\n" + config, "", 0)
    info = python_service.get_pip_config()
    assert info["index_source"] == "environment" and info["current_mirror"] == "清华大学"


def test_pip_disabled_default_and_unverified_indexes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(python_service, "is_pip_available", lambda _: True)
    run = Mock(return_value=CommandResult(True, "global.no-index='on'\n", "", 0))
    monkeypatch.setattr(python_service, "run_command", run)
    info = python_service.get_pip_config()
    assert info["index_disabled"] and info["current_mirror"] is None
    run.return_value = CommandResult(True, "global.no-index='1'\n:env:.no-index='false'\n", "", 0)
    default = python_service.get_pip_config()
    assert default["current_mirror"] == "官方源" and default["index_source"] == "default"
    for output in ("global.index-url='unclosed", "global.no-index='typo'", "global.index-url='https://['"):
        run.return_value = CommandResult(True, output, "", 0)
        assert python_service.get_pip_config()["current_mirror"] is None
    run.return_value = CommandResult(False, "", "unavailable", 1)
    assert python_service.get_pip_config()["current_mirror"] is None


def test_pip_writes_report_overrides_and_failed_resets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(python_service, "is_pip_available", lambda _: True)
    configured = CommandResult(True, "global.index-url='https://index.invalid/simple'\n", "", 0)
    empty = CommandResult(True, "", "", 0)
    failed = CommandResult(False, "", "read-only", 3)
    override = CommandResult(True, ":env:.index-url='https://index.invalid/simple'\n", "", 0)
    run = Mock(side_effect=[empty, override])
    monkeypatch.setattr(python_service, "run_command", run)
    changed = python_service.set_pip_mirror("官方源")
    assert not changed.ok and "PIP_INDEX_URL" in changed.stderr
    run.side_effect = [configured, failed]
    assert python_service.reset_pip_mirror() == failed
    run.side_effect = [configured, empty, empty]
    assert python_service.reset_pip_mirror().ok
    run.side_effect = [empty, failed]
    partial = python_service.set_pip_mirror("中科大")
    assert not partial.ok and partial.returncode == 3 and "trusted-host" in partial.stderr


def test_package_search_filters_before_pagination(monkeypatch: pytest.MonkeyPatch) -> None:
    packages = [{"name": f"other-{i}", "version": "0.1"} for i in range(100)]
    packages += [{"name": name, "version": "1.0"} for name in ("my.package", "My_Package-extra")]
    monkeypatch.setattr(python_service, "get_installed_packages", lambda: packages)
    page = json.loads(tools.list_python_packages())
    assert page["total"] == 102 and page["next_offset"] == 100
    assert json.loads(tools.list_python_packages(offset=page["next_offset"]))["packages"] == packages[-2:]
    match = json.loads(tools.list_python_packages("my-package", limit=1))
    assert match == {"packages": [packages[-2]], "total": 2, "next_offset": 1}
    assert json.loads(tools.list_python_packages("missing")) == {"packages": [], "total": 0}
    assert "error" in json.loads(tools.list_python_packages(limit=0))
