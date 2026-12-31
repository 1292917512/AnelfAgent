"""本地 SSH 协议回归：临时端口、内存主机密钥，服务端只返回固定测试数据。"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import asyncssh
import httpx
import pytest
from fastapi import FastAPI

from core.entity import EntityRegistry
from core.lifecycle import Lifecycle
from entities import _terminal
from entities.ssh import register_lifecycle, router, tools
from entities.ssh.manager import SshConnectionManager
from entities.ssh.store import SshConfigStore


class _LocalServer(asyncssh.SSHServer):
    def begin_auth(self, username: str) -> bool:
        return False


@pytest.fixture
async def local_ssh(tmp_path: Path):
    calls: list[str] = []
    if sys.platform == "win32":
        sftp_root = str(tmp_path)
    else:
        sftp_root = bytes(tmp_path)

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
        sftp_factory=lambda chan: asyncssh.SFTPServer(chan, chroot=sftp_root),
    ) as server:
        store = SshConfigStore(str(tmp_path / "ssh.json"))
        await store.save({"name": "local", "host": "127.0.0.1", "port": server.get_port(),
                          "username": "test", "password": "unused"})
        manager = SshConnectionManager(store)
        try:
            yield manager, calls
        finally:
            await manager.close_all()


async def test_lifecycle_restores_only_open_connections_without_replaying_commands(
    local_ssh: tuple[SshConnectionManager, list[str]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager, calls = local_ssh
    config = str(tmp_path / "ssh.json")
    port = manager.list_statuses()[0]["port"]
    await manager.save_profile({"name": "unused", "host": "127.0.0.1", "port": port, "username": "test", "password": "unused"})
    await manager.execute("once", name="local")
    await manager.close_all()
    restored = SshConnectionManager(SshConfigStore(config))
    monkeypatch.setattr("entities.ssh.manager.get_ssh_manager", lambda: restored)
    monkeypatch.setattr(tools, "get_ssh_manager", lambda: restored)
    Lifecycle.reset()
    try:
        register_lifecycle()
        with monkeypatch.context() as patch:
            patch.setattr(EntityRegistry, "group_has_enabled_tools", lambda group: False)
            assert await Lifecycle.start_one("ssh_manager")
            assert not restored._restoring
        monkeypatch.setattr(EntityRegistry, "group_has_enabled_tools", lambda group: group == "ssh")
        assert await Lifecycle.start_one("ssh_manager")
        assert set(restored._restoring) == {"local"}
        await asyncio.gather(*restored._restoring.values())
        assert [item["status"] for item in restored.list_statuses()] == ["connected", "disconnected"]
        assert len(calls) == 1
        assert json.loads(await tools.ssh_disconnect("local"))["ok"]
    finally:
        await Lifecycle.shutdown_all()
        Lifecycle.reset()
    reopened = SshConnectionManager(SshConfigStore(config))
    reopened.start()
    assert not reopened._restoring
    assert not any(item["auto_connect"] for item in reopened.list_statuses())


async def test_imported_key_and_path_authenticate_after_profile_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """仅接受测试公钥，覆盖导入、保留、替换以及切回文件路径后的真实握手。"""
    key = asyncssh.generate_private_key("ssh-ed25519")
    private = key.export_private_key("pkcs8-pem", passphrase="local test phrase").decode()
    key_path = tmp_path / "id_ed25519"
    key.write_private_key(key_path)
    monkeypatch.setenv("SSH_TEST_PHRASE", "local test phrase")
    config = str(tmp_path / "connections.json")
    user_dir = tmp_path / "local-user"
    store = SshConfigStore(config, user_dir=user_dir)
    manager = SshConnectionManager(store)
    monkeypatch.setattr(router, "get_ssh_store", lambda: store)
    monkeypatch.setattr(router, "get_ssh_manager", lambda: manager)
    monkeypatch.setattr(tools, "get_ssh_store", lambda: store)
    monkeypatch.setattr(tools, "get_ssh_manager", lambda: manager)
    app = FastAPI()
    app.include_router(router.build_router())
    async with await asyncssh.create_server(
        asyncssh.SSHServer, "127.0.0.1", 0, server_host_keys=[asyncssh.generate_private_key("ssh-ed25519")],
        authorized_client_keys=asyncssh.import_authorized_keys(key.export_public_key().decode()),
    ) as server, httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
        path = "/connections/test"
        try:
            incomplete = await api.post("/connections", json={"private_key": private, "passphrase": "test phrase"})
            assert incomplete.status_code == 422 and "test phrase" not in incomplete.text
            created = await api.post("/connections", json={
                "name": "test", "host": "127.0.0.1", "port": server.get_port(), "username": "test",
                "private_key": "\ufeff" + private.replace("\n", "\r\n"), "passphrase": "${SSH_TEST_PHRASE}",
            })
            assert created.status_code == 200 and created.json()["has_key"] and not created.json()["has_password"]
            reloaded = SshConfigStore(config, user_dir=user_dir)
            saved = reloaded.get("test")
            assert saved and "private_key" not in saved and "passphrase" not in saved
            assert (await reloaded.load_private_key(saved["key_ref"])).public_data == key.public_data
            assert "SSH_TEST_PHRASE" not in Path(config).read_text(encoding="utf-8")
            connected = await api.post(f"{path}/connect")
            assert connected.json()["status"] == "connected" and connected.json()["auto_connect"]
            await manager.close_all()
            store = SshConfigStore(config, user_dir=user_dir)
            manager = SshConnectionManager(store)
            manager.start()
            await asyncio.gather(*manager._restoring.values())
            assert manager.list_statuses()[0]["status"] == "connected"
            other_host = {"name": "test", "host": "other", "username": "test", "password": "attempt"}
            duplicate = await api.post("/connections", json=other_host)
            tool_duplicate = json.loads(await tools.ssh_add("test", "other", "test", password="attempt"))
            assert duplicate.status_code == 409 and duplicate.json()["detail"] == tool_duplicate["error"]
            assert store.get("test") == {**saved, "auto_connect": True}
            assert (await store.load_private_key(saved["key_ref"])).public_data == key.public_data
            edited = await api.put(path, json={"description": "edited", "private_key": None, "key_path": None})
            assert edited.json()["status"] == "connected"
            invalid = await api.put(path, json={"passphrase": "wrong test phrase"})
            assert invalid.status_code == 400 and "wrong test phrase" not in invalid.text
            before_failure = store.get("test")
            with monkeypatch.context() as patch:
                patch.setattr(store, "_write", Mock(side_effect=OSError("local write failed")))
                failed = await api.put(path, json={"private_key": private, "passphrase": "local test phrase"})
                assert failed.status_code == 503 and "local test phrase" not in failed.text
                assert store.get("test") == before_failure
            snapshot = manager.get_snapshot("test")
            assert snapshot and snapshot["status"] == "connected"
            for response in (incomplete, created, connected, edited, invalid, failed, await api.get("/connections")):
                assert private.splitlines()[1] not in response.text
                assert not any(field in response.text for field in ('"private_key"', '"passphrase"', '"key_path"', '"key_ref"'))

            updated = await api.put(path, json={"key_path": str(key_path), "passphrase": ""})
            assert updated.json()["status"] == "disconnected" and updated.json()["has_key"]
            by_path = store.get("test")
            assert by_path and "key_ref" not in by_path and not list((user_dir / "ssh").glob("*.bin"))
            assert (await manager.connect("test"))["status"] == "connected"
            other = asyncssh.generate_private_key("ssh-ed25519").export_private_key().decode().strip()
            replaced = await api.put(path, json={"private_key": other})
            by_content = store.get("test")
            assert replaced.json()["status"] == "disconnected" and by_content and not by_content["key_path"]
            with pytest.raises(PermissionError):
                await manager.connect("test")
            removed = await api.put(path, json={"private_key": "", "password": "test password"})
            assert removed.json()["has_password"] and not removed.json()["has_key"]
            assert key_path.is_file() and not list((user_dir / "ssh").glob("*.bin"))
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
        first_view, second_view = await provider.provide(first), await provider.provide(second)
        assert first_view and first_view.content and "/project" in first_view.content
        assert second_view and second_view.content and "/project" not in second_view.content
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

    async def call(action: _terminal.Action, key: str = "", **args: Any) -> dict[str, Any]:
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
        assert permit.await_args and permit.await_args.args[1]["name"] == "local"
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
