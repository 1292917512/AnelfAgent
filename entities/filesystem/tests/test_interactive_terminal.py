"""用真实本机终端和隔离的工作区验证交互工具。"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from shell_helpers import python_command

from core.cancellation import ToolCancelled
from core.entity import EntityRegistry
from core.lifecycle import Lifecycle
from core.terminal_output import TerminalOutput
from entities import _terminal
from entities.filesystem import local_terminal, ops_context, tools


@pytest.fixture
async def terminal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(tools, "_load_config", lambda: None)
    monkeypatch.setattr(tools, "_ws_root", lambda: str(tmp_path))
    monkeypatch.setattr(tools, "_SANDBOX", True)
    monkeypatch.setattr(_terminal, "get_current_scope", lambda: "fixture-a")
    permit = AsyncMock(return_value={"allowed": True})
    monkeypatch.setattr(_terminal, "check_tool_permission", permit)
    pool = _terminal.TerminalPool(local_terminal.open_local_terminal, tools.authorize_terminal)
    monkeypatch.setitem(Lifecycle._instances, "shell_terminal", pool)
    try:
        yield permit
    finally:
        await pool.close()


async def call(action: str, terminal_id: str = "", **kwargs):
    payload = json.dumps({"action": action, "terminal_id": terminal_id, **kwargs})
    return json.loads(await EntityRegistry.execute_tool("shell_terminal", payload))


async def until(session: str, receipt: dict, needle: str) -> str:
    text = receipt["output"]
    async with asyncio.timeout(10):
        while needle not in text:
            assert receipt["state"] == "running", text
            receipt = await call("read", session)
            text += receipt["output"]
    return text


async def test_native_terminal_interactive_program_and_shell_state(terminal, tmp_path: Path) -> None:
    shell = "cmd" if os.name == "nt" else "bash"
    (tmp_path / "project").mkdir()
    opened = await call("open", shell=shell, command="cd project")
    key = opened["terminal_id"]
    assert opened["state"] == "running"
    cmd = python_command("import os; print(os.path.basename(os.getcwd())+'-LIVE'); print(input('answer? ')[::-1])")
    sent = await call("send", key, command=cmd)
    prompt = await until(key, sent, "project-LIVE")
    assert sent["input_sent"] and "\x1b" not in prompt
    reply = await call("send", key, command="hello42")
    await until(key, reply, "24olleh")
    assert (await call("read", key, wait_ms=100))["output"] == ""
    assert key in (await ops_context.fs_ops_provider("fixture-a") or "")
    assert "hello42" not in (await ops_context.fs_ops_provider("fixture-a") or "")
    assert key not in (await ops_context.fs_ops_provider("fixture-b") or "")
    done = await call("send", key, command="exit 7")
    async with asyncio.timeout(6):
        while done["state"] == "running":
            done = await call("read", key)
    assert done["shell_exit_code"] == 7 and done["state"] == "exited"
    assert "error" in await call("send", key, command="echo no")
    assert (await call("close", key))["state"] == "closed"
    assert not (await call("list"))["terminals"]
    assert [c.args[1]["command"] for c in terminal.await_args_list] == [shell, "cd project", cmd, "hello42", "exit 7"]


async def test_scope_and_permissions_on_each_line(terminal, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    assert "error" in await call("open", work_dir="..")
    assert "error" in await call("open", command="a\nb")
    opened = await call("open", shell="cmd" if os.name == "nt" else "sh")
    key = opened["terminal_id"]
    terminal.return_value = {"allowed": False, "reason": "blocked"}
    assert (await call("send", key, command="echo denied"))["cause"] == "permission"
    assert "error" in await call("send", key, command="echo x", work_dir="other")
    assert (await call("send", key, command="echo x > /etc/denied.txt"))["sandbox_violation"]
    assert (await call("open", command="echo failed"))["cause"] == "permission"
    assert len((await call("list"))["terminals"]) == 1
    with monkeypatch.context() as other:
        other.setattr(_terminal, "get_current_scope", lambda: "fixture-b")
        assert not (await call("list"))["terminals"]
        for action in ("read", "send", "interrupt", "close"):
            assert (await call(action, key))["cause"] == "not_found"
    assert (await call("close", key))["ok"]


def test_stream_filter_preserves_split_prompts_and_bounds_output() -> None:
    stream = TerminalOutput(capacity=64)
    for chunk in ("\x1b[3", "2mOK\x1b[0m\r", "\n\x1b]title", "\x1b", "\\12%\r", "完成\r\n问", "题? "):
        stream.feed(chunk)
    assert stream.take(3) == ("OK\n", 0)
    assert stream.take(32) == ("完成\n问题? ", 0)
    stream.feed("x" * 1000 + "end")
    assert stream.take(100) == ("x" * 61 + "end", 939)
    assert stream.take(100) == ("", 0)
    stream.feed("\x1b[15\nresume\r\nnext")
    assert stream.take(30) == ("\nresume\nnext", 0)


async def test_interrupted_wait_preserves_input_ack_and_does_not_consume_unread_output() -> None:
    sent = asyncio.Event()
    remote = AsyncMock()
    remote.read.side_effect = asyncio.Queue().get
    remote.write.side_effect = lambda _line: sent.set()
    pool = _terminal.TerminalPool(AsyncMock(return_value=remote), AsyncMock(return_value=""))
    request = asyncio.create_task(
        pool.invoke("open", "", "query", 10000, 100, _terminal.Target("test")))
    try:
        await asyncio.wait_for(sent.wait(), 2)
        request.cancel()
        with pytest.raises(ToolCancelled) as result:
            await request
        receipt = json.loads(result.value.result)
        assert receipt["input_sent"] and receipt["outcome"] == "unknown" and not receipt["retryable"]
        key = receipt["terminal_id"]
        assert (await pool.invoke("list", "", "", 0, 1)).count(key) == 1
        remote.write.assert_awaited_once_with("query\r")
    finally:
        await pool.close()
    remote.close.assert_awaited_once()
    assert "error" in json.loads(await pool.invoke("open", "", "", 0, 100, _terminal.Target("test")))


async def test_native_terminal_shutdown_ends_foreground_child(terminal, tmp_path: Path):
    import psutil

    pid_file = tmp_path / "child.pid"
    command = python_command("import os,time; open('child.pid','w').write(str(os.getpid())); time.sleep(30)")
    opened = await call("open", shell="cmd" if os.name == "nt" else "bash", command=command)
    assert opened["state"] == "running"
    async with asyncio.timeout(10):
        while not pid_file.exists() or not pid_file.read_text():
            await asyncio.sleep(.025)
    child = psutil.Process(int(pid_file.read_text()))
    await Lifecycle.get("shell_terminal").close()
    try:
        async with asyncio.timeout(5):
            while child.is_running() and child.status() != psutil.STATUS_ZOMBIE:
                await asyncio.sleep(.025)
    except psutil.NoSuchProcess:
        return


@pytest.mark.skipif(os.name != "nt", reason="ConPTY 的进程退出与读流结束分离")
async def test_terminal_exit_waits_for_trailing_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from unittest.mock import Mock

    import winpty

    pty = Mock(pid=1)
    pty.isalive.return_value = False
    pty.read.side_effect = ["", "last line", ""]
    pty.iseof.side_effect = [False, True]
    pty.get_exitstatus.return_value = 7
    job = Mock()
    monkeypatch.setattr(winpty, "PTY", Mock(return_value=pty))
    monkeypatch.setattr(local_terminal, "WindowsProcessJob", Mock(return_value=job))
    transport = await local_terminal.open_local_terminal(_terminal.Target("cmd", str(tmp_path)))
    try:
        assert await transport.read() == "last line"
        assert await transport.read() == ""
        assert transport.returncode == 7
    finally:
        await transport.close()
    pty.cancel_io.assert_not_called()
    job.close.assert_called_once()
