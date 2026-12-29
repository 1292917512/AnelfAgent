"""本地 SSH 协议回归：临时端口、内存主机密钥，服务端只返回固定测试数据。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import asyncssh
import pytest

from core.lifecycle import Lifecycle
from entities import _terminal
from entities.ssh import tools
from entities.ssh.manager import SshConnectionManager
from entities.ssh.store import SshConfigStore


class _LocalServer(asyncssh.SSHServer):
    def begin_auth(self, username: str) -> bool:
        return False


@pytest.fixture
async def local_ssh(tmp_path: Path):
    calls: list[str] = []

    async def respond(process: asyncssh.SSHServerProcess[bytes]) -> None:
        command = process.command or ""
        calls.append(command)
        if process.term_type:
            process.stdout.write(b"ready> ")
            while data := await process.stdin.read(8192):
                if data == b"exit\r":
                    process.exit(9)
                    return
                process.stderr.write(b"ack:")
                process.stdout.write(data.replace(b"\x03", b"interrupt").strip() + b"\n")
            return
        if "wait-for-eof" in command:
            await process.stdin.read()
            process.stdout.write(b"eof")
        elif "probe-no-match" in command:
            process.stdout.write(b"no match")
            process.exit(1)
            return
        elif "slow-job" in command:
            process.stdout.write("已处理 3 项".encode())
            process.stderr.write(b"partial warning")
            await process.wait_closed()
            return
        else:
            process.stdout.write(("begin\n" + "音频🍊" * 30000 + "\nend\n").encode())
            process.stdout.write(b"__ANELF_PWD_BEGIN__/project__ANELF_PWD_END__\n")
            process.stderr.write(b"warning\n" + b"x" * 100000 + "\n最终错误".encode())
            process.exit(17)
            return
        process.exit(0)

    async with await asyncssh.create_server(
        _LocalServer, "127.0.0.1", 0, server_host_keys=[asyncssh.generate_private_key("ssh-ed25519")],
        process_factory=respond, encoding=None, line_editor=False,
        sftp_factory=lambda chan: asyncssh.SFTPServer(chan, chroot=tmp_path),
    ) as server:
        store = SshConfigStore(str(tmp_path / "ssh.json"))
        await store.save({"name": "local", "host": "127.0.0.1", "port": server.get_port(),
                          "username": "test", "password": "unused"})
        manager = SshConnectionManager(store)
        try:
            yield manager, calls
        finally:
            await manager.close_all()


async def test_sftp_paths_and_transfer(local_ssh, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manager, _ = local_ssh
    monkeypatch.setattr(tools, "get_ssh_manager", lambda: manager)
    source = tmp_path / "source"
    source.write_bytes(b"payload" + bytes(65536))
    dest = tmp_path / "output"
    dest.mkdir()
    for response in (
        await tools.ssh_upload(str(source), "/missing/file"),
        await tools.ssh_download("/missing/file", str(dest)),
    ):
        failure = json.loads(response)
        assert failure["cause"] == "not_found" and failure["retryable"] is False
    assert not list(dest.iterdir())
    assert json.loads(await tools.ssh_upload(str(source), "/file"))["ok"]
    result = json.loads(await tools.ssh_download("/file", str(dest)))
    assert Path(result["local_path"]) == dest / "file"
    assert result["size"] == source.stat().st_size
    assert (dest / "file").read_bytes() == source.read_bytes()


def test_sftp_errors_preserve_file_and_transport_causes() -> None:
    for error, cause in (
        (asyncssh.SFTPNoSuchPath("missing"), "not_found"),
        (asyncssh.SFTPPermissionDenied("no access"), "permission"),
        (PermissionError("read-only"), "permission"),
        (asyncssh.SFTPConnectionLost("disconnected"), "network"),
    ):
        result = json.loads(tools._conn_error(error, "SSH 上传文件"))
        assert result["cause"] == cause and result["retryable"] is False
        assert "密码" not in result.get("hint", "")
        if cause == "network":
            assert result["outcome"] == "unknown"


async def test_ssh_bounded_output_retains_tail_and_directory(local_ssh) -> None:
    manager, calls = local_ssh
    result = await manager.execute("build")
    assert len(calls) == 1 and result["exit_code"] == 17 and result["work_dir"] == "/project"
    assert result["truncated"] and len(result["stdout"]) <= 8000 and len(result["stderr"]) <= 4000
    assert result["stdout"].startswith("begin") and result["stdout"].endswith("end")
    assert "音频🍊" in result["stdout"] and "�" not in result["stdout"]
    assert result["stderr"].startswith("warning") and result["stderr"].endswith("最终错误")


async def test_background_ssh_uses_one_connection_and_one_completion(local_ssh, monkeypatch) -> None:
    from agent.messages import build_entity_scope
    from agent.mind.background.tasks import BackgroundTaskRegistry
    from entities import _sdk

    manager, calls = local_ssh
    scope = build_entity_scope("user", "webui", "loopback")
    registry = BackgroundTaskRegistry()
    notices = []
    registry.set_unclaimed_callback(lambda *args: notices.append(args))
    monkeypatch.setattr(_sdk, "get_background_registry", lambda: registry)
    monkeypatch.setattr(_sdk, "get_owner_scope", lambda: scope)
    monkeypatch.setattr(tools, "get_ssh_manager", lambda: manager)
    try:
        accepted = json.loads(await tools.ssh_exec("wait-for-eof", run_in_background=True))
        assert accepted["status"] == "accepted"
        task_id = accepted["task_id"]
        item, = (await registry.wait_any(scope, 5, task_id=task_id)).completions
        assert item.completion_ready and json.loads(item.summary)["stdout"] == "eof"
        assert len(calls) == 1 and not notices
        assert (await registry.read_task_output(scope, task_id))["task_success"]
    finally:
        await registry.close()


async def test_shared_transport_uses_the_directory_of_the_requested_scope(local_ssh, monkeypatch):
    from agent.messages import build_entity_scope
    from core.conversation_scope import bind_scope, reset_scope
    from entities.ssh import context

    manager, calls = local_ssh
    monkeypatch.setattr(context, "get_ssh_manager", lambda: manager)
    provider = context.SshStatusProvider()
    first, second = (build_entity_scope("user", "webui", "test", key) for key in ("a", "b"))
    token = bind_scope(first)
    try:
        await manager.execute("build")
        assert "/project" in (await provider.provide(first)).content
        assert "/project" not in (await provider.provide(second)).content
        assert manager.get_snapshot("local")["work_dir"] == "/project"
    finally:
        reset_scope(token)
    token = bind_scope(second)
    try:
        result = await manager.execute("wait-for-eof")
        assert result["requested_work_dir"] == "" and not calls[-1].startswith("cd ")
        assert manager.get_snapshot("local", scope=first)["work_dir"] == "/project"
        assert manager.get_snapshot("local")["work_dir"] == ""
        await manager.disconnect("local")
        assert manager.get_snapshot("local", scope=first)["work_dir"] == ""
    finally:
        reset_scope(token)


async def test_ssh_closes_unused_stdin(local_ssh) -> None:
    manager, _ = local_ssh
    result = await manager.execute("wait-for-eof", timeout=1)
    assert result["ok"] and result["stdout"] == "eof"


async def test_interactive_ssh_reuses_only_its_channel_and_never_replays(local_ssh, monkeypatch) -> None:
    manager, calls = local_ssh
    pool = _terminal.TerminalPool(manager.open_terminal, tools.authorize_terminal)
    permit = AsyncMock(return_value={"allowed": True})
    monkeypatch.setattr(_terminal, "check_tool_permission", permit)
    monkeypatch.setattr(tools, "get_ssh_manager", lambda: manager)
    monkeypatch.setitem(Lifecycle._instances, "ssh_terminal", pool)

    async def call(action: str, key: str = "", **args):
        return json.loads(await tools.ssh_terminal(action, key, **args))

    try:
        opened = await call("open", name="local")
        assert "ready>" in opened["output"]
        key = opened["terminal_id"]
        reply = await call("send", key, command="第一行")
        assert "第一行" in reply["output"] and "ack:" in reply["output"]
        assert (await call("read", key, wait_ms=0))["output"] == ""
        assert "interrupt" in (await call("interrupt", key))["output"]
        assert (await call("send", key, command="exit"))["shell_exit_code"] == 9
        assert permit.await_args.args[1]["name"] == "local"
        assert (await call("close", key))["ok"]
        assert (await manager.execute("wait-for-eof"))["ok"]

        key = (await call("open", name="local"))["terminal_id"]
        await manager.disconnect("local")
        result = await call("read", key)
        assert result["outcome"] == "unknown" and result["state"] == "lost"
        assert (await call("send", key, command="no"))["cause"] == "state"
        assert len(calls) == 3
    finally:
        await pool.close()


async def test_ssh_expected_status_requires_explicit_evidence(local_ssh, monkeypatch) -> None:
    manager, calls = local_ssh
    monkeypatch.setattr(tools, "get_ssh_manager", lambda: manager)
    bad = json.loads(await tools.ssh_exec("probe-no-match", expected_exit_codes=[-1], run_in_background=True))
    assert bad["outcome"] == "not_started" and not calls
    default = json.loads(await tools.ssh_exec("probe-no-match"))
    assert not default["ok"] and default["exit_code"] == 1 and "no match" in default["error"]
    explicit = json.loads(await tools.ssh_exec("probe-no-match", expected_exit_codes=[1]))
    assert explicit["ok"] and explicit["exit_code"] == 1 and explicit["expected_exit"]
    assert "error" not in explicit and len(calls) == 2


async def test_ssh_cancel_preserves_received_output_and_connection(local_ssh, monkeypatch) -> None:
    from core.cancellation import ToolCancelled
    from entities.ssh import manager as ssh

    manager, calls = local_ssh
    original = ssh.drain_output
    streams = []

    async def observe(process, out, err):
        streams.extend([out, err])
        await original(process, out, err)

    monkeypatch.setattr(ssh, "drain_output", observe)
    task = asyncio.create_task(manager.execute("slow-job"))
    try:
        async with asyncio.timeout(5):
            while not streams or not all(stream.decode() for stream in streams):
                await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(ToolCancelled) as stopped:
            await task
        result = json.loads(stopped.value.result)
        assert result["cancelled"] and result["outcome"] == "unknown" and not result["retryable"]
        assert "已处理 3 项" in result["stdout"] and "partial warning" in result["stderr"]
        assert (await manager.execute("wait-for-eof"))["ok"] and len(calls) == 2
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_ssh_timeout_preserves_facts_and_does_not_replay(local_ssh) -> None:
    manager, calls = local_ssh
    result = await manager.execute("slow-job", timeout=.3)
    assert len(calls) == 1 and not result["ok"] and result["outcome"] == "unknown"
    assert result["cause"] == "timeout" and not result["retryable"] and result.get("exit_code") is None
    assert "已处理 3 项" in result["stdout"] and "partial warning" in result["stderr"]
    assert (await asyncio.wait_for(manager.execute("wait-for-eof"), 3))["ok"]
    assert len(calls) == 2
