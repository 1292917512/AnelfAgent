"""scripts/launch_agent.sh 的 plist 渲染与平台限制：launchd 登记内容按机器生成，不进仓库。"""

from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name == "nt" or not shutil.which("bash"), reason="需要 bash")

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "launch_agent.sh"


def _run(action: str, tmp_path: Path, environ: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT), action], env={**environ, "HOME": str(tmp_path)},
        capture_output=True, text=True, timeout=20, check=False,
    )


def test_print_renders_launch_agent_contract(tmp_path: Path) -> None:
    path = "/opt/a&b/bin:/x<y/bin:/usr/bin:/bin"
    result = _run("print", tmp_path, {**os.environ, "PATH": path, "LANG": "zh_CN.UTF-8"})
    assert result.returncode == 0, result.stderr
    data = plistlib.loads(result.stdout.encode("utf-8"))
    root = str(SCRIPT.parents[1])
    assert data["Label"] == "com.anelf.agent"
    assert data["ProgramArguments"] == ["/bin/bash", f"{root}/start.sh"]
    assert data["WorkingDirectory"] == root
    assert data["EnvironmentVariables"] == {"PATH": path, "LANG": "zh_CN.UTF-8"}
    assert data["RunAtLoad"] is True
    assert data["KeepAlive"] == {"SuccessfulExit": False}
    assert data["ThrottleInterval"] == 30
    assert data["ExitTimeOut"] == 120
    assert data["StandardOutPath"] == f"{root}/logs/startup.log"
    assert data["StandardErrorPath"] == f"{root}/logs/startup.log"


def test_lang_falls_back_to_utf8(tmp_path: Path) -> None:
    environ = {key: value for key, value in os.environ.items() if key != "LANG"}
    result = _run("print", tmp_path, environ)
    assert result.returncode == 0, result.stderr
    assert plistlib.loads(result.stdout.encode("utf-8"))["EnvironmentVariables"]["LANG"] == "en_US.UTF-8"


def test_unknown_action_prints_usage(tmp_path: Path) -> None:
    result = _run("nonsense", tmp_path, dict(os.environ))
    assert result.returncode == 2
    assert "install|uninstall|status|print" in result.stderr


@pytest.mark.skipif(sys.platform == "darwin", reason="macOS 上 install 会真正登记启动项")
def test_install_refuses_platforms_without_launchd(tmp_path: Path) -> None:
    result = _run("install", tmp_path, dict(os.environ))
    assert result.returncode == 1
    assert "macOS" in result.stderr
