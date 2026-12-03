"""构建与重启测试共用的项目锁与重启状态隔离。"""

from pathlib import Path

import pytest

from core.host_protocol import HostLock
from entities.devops import service


@pytest.fixture(autouse=True)
def isolated_project_operations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service, "_project_lock", HostLock(tmp_path / "project-operation.lock"))
    monkeypatch.setattr(service, "_restart_pending", False)
