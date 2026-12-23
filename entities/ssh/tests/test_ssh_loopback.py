"""本地 SSH 协议回归：临时端口、内存主机密钥，服务端只返回固定测试数据。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import asyncssh
import pytest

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
        if "wait-for-eof" in command:
            await process.stdin.read()
            process.stdout.write(b"eof")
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
        process_factory=respond, encoding=None,
    ) as server:
        store = SshConfigStore(str(tmp_path / "ssh.json"))
        await store.save({"name": "local", "host": "127.0.0.1", "port": server.get_port(),
                          "username": "test", "password": "unused"})
        manager = SshConnectionManager(store)
        try:
            yield manager, calls
        finally:
            await manager.close_all()


async def test_ssh_bounded_output_retains_tail_and_directory(local_ssh) -> None:
    manager, calls = local_ssh
    result = await manager.execute("build")
    assert len(calls) == 1 and result["exit_code"] == 17 and result["work_dir"] == "/project"
    assert result["truncated"] and len(result["stdout"]) <= 8000 and len(result["stderr"]) <= 4000
    assert result["stdout"].startswith("begin") and result["stdout"].endswith("end")
    assert "音频🍊" in result["stdout"] and "�" not in result["stdout"]
    assert result["stderr"].startswith("warning") and result["stderr"].endswith("最终错误")


async def test_ssh_closes_unused_stdin(local_ssh) -> None:
    manager, _ = local_ssh
    result = await manager.execute("wait-for-eof", timeout=1)
    assert result["ok"] and result["stdout"] == "eof"


async def test_ssh_timeout_preserves_facts_and_does_not_replay(local_ssh) -> None:
    manager, calls = local_ssh
    result = await manager.execute("slow-job", timeout=.3)
    assert len(calls) == 1 and not result["ok"] and result["outcome"] == "unknown"
    assert result["cause"] == "timeout" and not result["retryable"] and result.get("exit_code") is None
    assert "已处理 3 项" in result["stdout"] and "partial warning" in result["stderr"]
    assert (await asyncio.wait_for(manager.execute("wait-for-eof"), 3))["ok"]
    assert len(calls) == 2
