"""日志输出与执行主体归因。"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from typing import List

from core import log as log_mod
from core.log import bind_log_actor, current_log_actor, query_log_buffer, reset_log_actor


def test_import_and_service_logging_when_process_queues_are_unavailable(tmp_path: Path) -> None:
    script = """
import errno
import multiprocessing
import sys
from unittest.mock import patch

with patch.object(multiprocessing, "SimpleQueue", side_effect=OSError(errno.ENOSPC, "queue unavailable")) as queue:
    from core import log
    queue.assert_not_called()
    log.set_log_level("INFO")
    queue.assert_called_once()
    log._FILE_PATH = sys.argv[1]
    with patch("core.config.ConfigManager.get", return_value=True):
        assert log.enable_file_logging()
    log.log("service log delivered")
    log.logger.remove()
    print("stdout after logger shutdown")
"""
    log_file = tmp_path / "service.log"
    run = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", script, str(log_file)],
        env={**os.environ, "PYTHONIOENCODING": "ascii", "ANELF_CONFIG_DIR": str(tmp_path), "ANELF_DATA_DIR": str(tmp_path)},
        capture_output=True, encoding="utf-8", timeout=30,
    )
    assert run.returncode == 0, run.stderr
    assert "service log delivered" in run.stdout + run.stderr
    assert "stdout after logger shutdown" in run.stdout
    assert "service log delivered" in log_file.read_text(encoding="utf-8")


def _recent_messages(limit: int = 10) -> List[str]:
    return [str(r["message"]) for r in query_log_buffer(limit=limit)]


class TestLogActor:
    def test_prefix_applied_and_reset(self) -> None:
        token = bind_log_actor("子代理@leaf#abc123")
        try:
            log_mod.log("actor冒烟-绑定中", tag="委托")
            assert current_log_actor() == "子代理@leaf#abc123"
        finally:
            reset_log_actor(token)
        log_mod.log("actor冒烟-复位后")
        msgs = _recent_messages()
        assert "[子代理@leaf#abc123] actor冒烟-绑定中" in msgs
        assert "actor冒烟-复位后" in msgs
        assert current_log_actor() == ""

    def test_nested_binding_innermost_wins(self) -> None:
        outer = bind_log_actor("外层actor")
        inner = bind_log_actor("内层actor")
        try:
            log_mod.log("actor冒烟-嵌套")
        finally:
            reset_log_actor(inner)
            reset_log_actor(outer)
        assert "[内层actor] actor冒烟-嵌套" in _recent_messages()
        assert current_log_actor() == ""

    def test_unbound_zero_prefix(self) -> None:
        log_mod.log("actor冒烟-无绑定")
        assert "actor冒烟-无绑定" in _recent_messages()

    async def test_contextvar_propagates_into_tasks(self) -> None:
        token = bind_log_actor("子代理@leaf#xyz999")
        try:
            async def work() -> None:
                log_mod.log("actor冒烟-任务内")

            await asyncio.create_task(work())
        finally:
            reset_log_actor(token)
        assert "[子代理@leaf#xyz999] actor冒烟-任务内" in _recent_messages()
