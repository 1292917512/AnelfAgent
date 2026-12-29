"""真实脚本、文件工具与 SQLite 回复日志之间的续做契约。"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import psutil
import pytest
from shell_helpers import python_command

from agent.approval import ApprovalGate
from agent.approval.rules import PermissionRuleSet
from agent.messages import build_entity_scope
from agent.mind.execution.reply_journal import ReplyToolJournal
from agent.mind.execution.result_pipeline import ToolResultPipeline
from agent.storage.sqlite_backend import SqliteBackend
from core.cancellation import ExecutionSignal, execution_signal
from core.config import ConfigManager
from core.conversation_scope import bind_scope, reset_scope
from core.entity import EntityRegistry


@pytest.fixture(autouse=True)
def local_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ConfigManager.set("workspace_root", str(tmp_path))
    gate = ApprovalGate(PermissionRuleSet())
    monkeypatch.setattr("agent.approval.get_approval_gate", lambda: gate)


async def test_deadline_reclaims_nested_shell_without_stopping_owner(tmp_path: Path) -> None:
    from entities.codebox.tools import run_python
    from entities.filesystem.tools import run_shell_command

    command = python_command(
        "import os,time;open('pid.txt','w').write(str(os.getpid()));time.sleep(10)"
    )
    code = f"tools.{run_shell_command.__name__}(command={command!r},work_dir='.')"
    owner = ExecutionSignal(build_entity_scope("user", "webui", "nested"))
    with execution_signal(owner):
        result = json.loads(await run_python(code, timeout=2))
    assert result["cause"] == "timeout" and result["outcome"] == "unknown"
    assert result["pending_tool"] == run_shell_command.__name__ and not owner.cancelled
    pid = int((tmp_path / "pid.txt").read_text())
    async with asyncio.timeout(1):
        while True:
            try:
                if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                    break
            except psutil.NoSuchProcess:
                break
            await asyncio.sleep(0.02)


async def test_script_fails_after_append_and_recovers_from_real_journal(tmp_path: Path) -> None:
    from entities.codebox.tools import run_python
    from entities.filesystem.tools import append_file

    scope = build_entity_scope("user", "webui", "receipt")
    db = str(tmp_path / "test.sqlite3")
    sqlite = SqliteBackend(db)
    journal = ReplyToolJournal(sqlite, scope)
    token = bind_scope(scope)
    args = json.dumps({"code": (
        "import json\n"
        f"result = json.loads(tools.{append_file.__name__}(path='note.txt', content='once'))\n"
        "assert result['ok'] is True\n"
        "raise AssertionError('append failed')"
    )})
    name = run_python.__name__
    try:
        row_id = await journal.mark_dispatched(name, args)
        result = await EntityRegistry.execute_tool(name, args)
        pipeline = ToolResultPipeline(8000)
        pipeline._turn_used_chars = 16000
        result = pipeline.process(name, args, result)
        assert json.loads(result)["call_counts"] == {"ok": 1}
        await journal.record(name, args, result, row_id=row_id)
    finally:
        reset_scope(token)
        await sqlite.close()
    sqlite = SqliteBackend(db)
    try:
        recovery = await ReplyToolJournal(sqlite, scope).render()
        assert "incomplete" in recovery and "append_file=ok" in recovery
        assert (tmp_path / "note.txt").read_text(encoding="utf-8") == "once"
    finally:
        await sqlite.close()
