"""MCP 启动清理只操作经确认的残留，所有进程与信号均隔离。"""

from __future__ import annotations

from unittest.mock import AsyncMock, Mock

import psutil
import pytest

from entities.mcp import orphan_sweep as sweep
from entities.mcp.config import MCPServerConfig, _parse_mcp_data

_COMMAND = ("sh", "-c", "node mind-map | grep pattern")


def _proc(pid: int, ppid: int = 1) -> Mock:
    proc = Mock(spec=psutil.Process, pid=pid)
    proc.ppid.return_value = ppid
    proc.status.return_value = psutil.STATUS_RUNNING
    proc.cmdline.return_value = list(_COMMAND)
    proc.environ.return_value = {"ANELF_MCP_STDIO": "1"}
    proc.is_running.return_value = True
    proc.children.return_value = []
    return proc


def test_signatures_keep_argument_boundaries_and_disabled_stdio() -> None:
    servers = [
        MCPServerConfig(name="pipe", command="sh", args=list(_COMMAND[1:]), enabled=True),
        MCPServerConfig(name="disabled", command="npx", args=["-y", "mcp@1"]),
        MCPServerConfig(name="http", command="unused", url="https://x", transport="streamable_http"),
        MCPServerConfig(name="sse", url="https://x", transport="sse"),
    ]
    servers.extend(_parse_mcp_data({"mcpServers": {
        "null": {"command": "ignored", "args": None},
        "nested": {"command": "ignored", "args": [["not", "argv"]]},
    }}))
    assert sweep.stdio_command_signatures(servers) == {_COMMAND, ("npx", "-y", "mcp@1")}


def test_only_inspects_reparented_processes_and_confirms_ownership() -> None:
    active, own, zombie, unrelated, unmarked, gone, denied, match = [_proc(pid) for pid in range(101, 109)]
    active.ppid.return_value = 122
    zombie.status.return_value = psutil.STATUS_ZOMBIE
    unrelated.cmdline.return_value = ["sh", "-c", "node", "mind-map | grep pattern"]
    unmarked.environ.return_value = {}
    gone.is_running.return_value = False
    denied.environ.side_effect = psutil.AccessDenied(denied.pid)
    procs = [active, own, zombie, unrelated, unmarked, gone, denied, match]
    assert sweep.select_orphan_roots(procs, {_COMMAND}, own.pid) == [match]
    for proc in active, own, zombie:
        proc.cmdline.assert_not_called()
    unrelated.environ.assert_not_called()
    assert sweep.select_orphan_roots([match], set(), own.pid) == []


@pytest.mark.parametrize(("posix", "signatures"), [(False, {_COMMAND}), (True, set())])
async def test_unsupported_or_empty_never_dispatches_scan(monkeypatch, posix, signatures) -> None:
    submit, scan = AsyncMock(), Mock()
    monkeypatch.setattr(sweep, "_POSIX", posix)
    monkeypatch.setattr(sweep.asyncio, "to_thread", submit)
    monkeypatch.setattr(psutil, "process_iter", scan)
    assert await sweep.sweep_orphans_async(signatures) == []
    assert sweep.sweep_orphaned_stdio_servers(signatures) == []
    submit.assert_not_called()
    scan.assert_not_called()


async def test_confirmed_trees_share_wait_and_skip_reused_pid_and_own_ancestor(monkeypatch) -> None:
    own = _proc(120)
    monkeypatch.setattr(sweep, "os", Mock(getpid=lambda: own.pid))
    one, child, two, reused, ancestor = [_proc(own.pid + offset) for offset in range(1, 6)]
    one.children.return_value = [child]
    reused.is_running.side_effect = [True, False]
    ancestor.children.return_value = [own]
    wait = Mock(return_value=([one, two], [child]))
    monkeypatch.setattr(sweep, "_POSIX", True)
    monkeypatch.setattr(psutil, "process_iter", lambda: iter([one, two, reused, ancestor]))
    monkeypatch.setattr(psutil, "wait_procs", wait)
    assert await sweep.sweep_orphans_async({_COMMAND}) == [one.pid, two.pid]
    wait.assert_called_once_with([one, child, two], timeout=1.5)
    for proc in one, child, two:
        proc.terminate.assert_called_once_with()
    for proc in reused, ancestor, own:
        proc.terminate.assert_not_called()
    one.kill.assert_not_called()
    child.kill.assert_called_once_with()


def test_failed_scan_does_not_block_connect(monkeypatch) -> None:
    monkeypatch.setattr(sweep, "_POSIX", True)
    monkeypatch.setattr(psutil, "process_iter", Mock(side_effect=OSError("unavailable")))
    assert sweep.sweep_orphaned_stdio_servers({_COMMAND}) == []


def test_pid_one_host_keeps_its_direct_children(monkeypatch) -> None:
    monkeypatch.setattr(sweep, "_POSIX", True)
    monkeypatch.setattr(sweep, "os", Mock(getpid=lambda: 1))
    scan = Mock()
    monkeypatch.setattr(psutil, "process_iter", scan)
    assert sweep.sweep_orphaned_stdio_servers({_COMMAND}) == []
    scan.assert_not_called()
