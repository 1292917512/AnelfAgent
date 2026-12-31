"""SshConnectionManager 连接池与执行链路测试（mock asyncssh）。

覆盖：名称解析、连接复用、结构化执行、两阶段断线路由
（打开失败/打开超时重连重试 / 执行中断立即抛错）、TCP 预探测
（不可达快速失败并精确归因）、连接失败异常语义、SFTP 传输、状态快照。
"""

from __future__ import annotations

import asyncio
import socket
from pathlib import Path
from typing import Any, List
from unittest.mock import AsyncMock, MagicMock, patch

import asyncssh
import pytest

import entities.ssh.manager as manager_module
from core.config import ConfigManager
from entities.ssh.key_store import KeyStorageError
from entities.ssh.manager import (
    STATUS_CONNECTED,
    STATUS_DISCONNECTED,
    STATUS_ERROR,
    SshCommandInterrupted,
    SshConnectionManager,
    _probe_tcp,
    compose_exec_command,
    extract_captured_pwd,
)
from entities.ssh.output import decode_remote_text
from entities.ssh.store import SshConfigStore

# 探测专项用例需要真实 _probe_tcp（autouse fixture 会替换模块属性）
_real_probe_tcp = _probe_tcp


class FakeResult:
    """模拟 asyncssh.SSHCompletedProcess。"""

    def __init__(self, returncode: int = 0, stdout: str | bytes = "", stderr: str | bytes = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class OpenError:
    """会话打开阶段抛出的异常（命令未开始）。"""

    def __init__(self, exc: Exception) -> None:
        self.exc = exc


class HangOpen:
    """会话打开阶段挂起（模拟无 RST 的静默死链）。"""


class WaitError:
    """命令执行阶段抛出的异常（命令已在远端启动）。"""

    def __init__(self, exc: BaseException, stdout: str = "", stderr: str = "") -> None:
        self.exc = exc
        self.stdout = stdout
        self.stderr = stderr


class FakeProcess:
    """模拟 asyncssh.SSHClientProcess。"""

    def __init__(self, outcome: Any) -> None:
        self._outcome = outcome
        self.closed = False
        self.returncode = getattr(outcome, "returncode", None)
        self.stdout, self.stderr = asyncio.StreamReader(), asyncio.StreamReader()
        for stream, field in ((self.stdout, "stdout"), (self.stderr, "stderr")):
            data = getattr(outcome, field, b"")
            stream.feed_data(data.encode() if isinstance(data, str) else data)
            stream.feed_eof()

    async def wait_closed(self) -> None:
        if isinstance(self._outcome, WaitError):
            raise self._outcome.exc

    def close(self) -> None:
        self.closed = True


class FakeSftp:
    def __init__(self) -> None:
        self.put_calls: List[Any] = []
        self.get_calls: List[Any] = []
        self.exited = False

    async def put(self, local: str, remote: str) -> None:
        self.put_calls.append((local, remote))

    async def get(self, remote: str, local: str, *, sparse: bool) -> None:
        assert not sparse
        self.get_calls.append((remote, local))
        Path(local).write_bytes(b"data")

    def exit(self) -> None:
        self.exited = True


class FakeConn:
    """模拟 asyncssh.SSHClientConnection 的会话创建与字节流。"""

    def __init__(self, run_outcomes: List[Any]) -> None:
        # 每个元素：FakeResult（成功）/ OpenError（打开失败）/ WaitError（执行中失败）
        self._run_outcomes = list(run_outcomes)
        self.run_commands: List[str] = []
        self.processes: List[FakeProcess] = []
        self.sftp = FakeSftp()
        self.closed = False

    async def create_session(self, factory: Any, command: str, **kwargs: Any) -> tuple[MagicMock, FakeProcess]:
        self.run_commands.append(command)
        outcome = self._run_outcomes.pop(0)
        if isinstance(outcome, OpenError):
            raise outcome.exc
        if isinstance(outcome, HangOpen):
            await asyncio.sleep(30)
        process = FakeProcess(outcome)
        self.processes.append(process)
        return MagicMock(), process

    async def start_sftp_client(self) -> FakeSftp:
        return self.sftp

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        pass


@pytest.fixture
def store(tmp_path):
    return SshConfigStore(str(tmp_path / "connections.json"))


@pytest.fixture
async def seeded_store(store: SshConfigStore):
    await store.save({
        "name": "web", "host": "192.168.1.10", "port": 22,
        "username": "root", "password": "secret", "description": "生产",
    })
    return store


@pytest.fixture
def manager(seeded_store: SshConfigStore):
    return SshConnectionManager(seeded_store)


@pytest.fixture(autouse=True)
def _probe_noop(monkeypatch):
    """默认跳过 TCP 探测（避免单测真实联网），探测行为由 TestTcpProbe 专项覆盖。"""

    async def _noop(host: str, port: int) -> None:
        return None

    monkeypatch.setattr(manager_module, "_probe_tcp", _noop)


class TestResolveName:
    def test_empty_uses_default(self, manager: SshConnectionManager) -> None:
        assert manager.resolve_name("") == "web"

    def test_explicit_name(self, manager: SshConnectionManager) -> None:
        assert manager.resolve_name("web") == "web"

    def test_no_config_raises(self, store: SshConfigStore) -> None:
        empty_mgr = SshConnectionManager(store)
        with pytest.raises(ValueError):
            empty_mgr.resolve_name("")


class TestProxyPolicy:
    @pytest.fixture
    def settings(self, monkeypatch):
        values = {"proxy_enabled": True, "http_proxy": "http://proxy.test:7890",
                  "proxy_rules": "IP-CIDR,192.168.0.0/16,PROXY"}
        monkeypatch.setattr(ConfigManager, "get", staticmethod(lambda key, default=None: values.get(key, default)))
        return values

    async def test_default_direct_ignores_global_proxy_and_system_ssh_config(self, manager, settings):
        fake = FakeConn([FakeResult()])
        with patch.object(manager_module.asyncssh, "connect", AsyncMock(return_value=fake)) as connect, \
                patch.object(manager_module, "open_proxy_socket", AsyncMock()) as proxy:
            await manager.execute("true")
        proxy.assert_not_called()
        kwargs = connect.call_args.kwargs
        assert kwargs["sock"] is None
        assert kwargs["config"] is None and kwargs["proxy_command"] is None and kwargs["tunnel"] is None

    async def test_per_call_override_and_hot_default_keep_routes_separate(self, manager, settings):
        direct = FakeConn([FakeResult(), FakeResult()])
        proxied = FakeConn([FakeResult(), FakeResult()])
        sock = MagicMock()
        with patch.object(manager_module.asyncssh, "connect", AsyncMock(side_effect=[direct, proxied])) as connect, \
                patch.object(manager_module, "open_proxy_socket", AsyncMock(return_value=sock)) as proxy:
            await manager.execute("first")
            await manager.execute("second", proxy_mode="proxy")
            settings["ssh_proxy_mode"] = "proxy"
            await manager.execute("third")
            await manager.execute("fourth", proxy_mode="direct")
        assert connect.await_count == 2
        proxy.assert_awaited_once_with("192.168.1.10", 22, settings["http_proxy"], timeout=15)
        assert len(direct.run_commands) == len(proxied.run_commands) == 2
        assert not sock.close.called
        await manager.disconnect("web")
        assert direct.closed and proxied.closed

    async def test_fallback_only_retries_connection_not_auth_or_commands(self, manager, settings):
        settings["proxy_rules"] = "IP-CIDR,192.168.0.0/16,FALLBACK"
        fake = FakeConn([FakeResult()])
        sock = MagicMock()
        with patch.object(manager_module, "_probe_tcp", AsyncMock(side_effect=ConnectionError("unreachable"))), \
                patch.object(manager_module, "open_proxy_socket", AsyncMock(return_value=sock)), \
                patch.object(manager_module.asyncssh, "connect", AsyncMock(return_value=fake)) as connect:
            await manager.execute("one command", proxy_mode="system")
        assert len(fake.run_commands) == 1
        connect.assert_awaited_once()
        await manager.disconnect("web")
        with patch.object(manager_module.asyncssh, "connect", AsyncMock(side_effect=asyncssh.PermissionDenied("denied"))), \
                patch.object(manager_module, "open_proxy_socket", AsyncMock()) as proxy:
            with pytest.raises(PermissionError):
                await manager.execute("never", proxy_mode="system")
        proxy.assert_not_called()

    @pytest.mark.parametrize("cancel", [False, True])
    async def test_failed_or_cancelled_handshake_closes_proxy_socket(self, manager, settings, cancel):
        sock = MagicMock()
        error = asyncio.CancelledError() if cancel else OSError("offline")
        with patch.object(manager_module, "open_proxy_socket", AsyncMock(return_value=sock)), \
                patch.object(manager_module.asyncssh, "connect", AsyncMock(side_effect=error)):
            with pytest.raises(asyncio.CancelledError if cancel else ConnectionError):
                await manager.connect("web", proxy_mode="proxy")
        sock.close.assert_called_once()
        assert manager.get_snapshot("web")["status"] == (STATUS_DISCONNECTED if cancel else STATUS_ERROR)


class TestExecute:
    @pytest.mark.parametrize("failure", [asyncssh.ConnectionLost("lost ack"), TimeoutError()])
    async def test_lost_exec_ack_never_replays(self, manager, failure):
        class LostAck(FakeConn):
            async def create_session(self, factory, command, **kwargs):
                channel = MagicMock()
                channel.get_encoding.return_value = (None, "strict")
                factory().connection_made(channel)
                self.run_commands.append(command)
                raise failure

        connection = LostAck([])
        with patch("entities.ssh.manager.asyncssh.connect", AsyncMock(return_value=connection)) as connect:
            with pytest.raises(SshCommandInterrupted, match="可能已提交"):
                await manager.execute("deploy")
        assert len(connection.run_commands) == 1 and connect.await_count == 1

    async def test_raw_call_uses_login_shell_without_mutating_posix_directory(self, manager):
        connection = FakeConn([FakeResult(0, "__ANELF_PWD_BEGIN__/project__ANELF_PWD_END__\n"),
                               FakeResult(0, "C:\\Users\\demo"), FakeResult()])
        with patch("entities.ssh.manager.asyncssh.connect", AsyncMock(return_value=connection)):
            await manager.execute("cd /project")
            result = await manager.execute("echo %CD%", raw=True)
            assert result["work_dir"] == result["requested_work_dir"] == "" and not result["work_dir_tracking"]
            assert manager.get_snapshot("web")["work_dir"] == "/project"
            with pytest.raises(ValueError, match="work_dir"):
                await manager.execute("dir", raw=True, work_dir="other")
            await manager.execute("ls")
        assert connection.run_commands[1:] == ["echo %CD%", compose_exec_command("ls", "/project", True)]

    async def test_structured_result(self, manager: SshConnectionManager) -> None:
        fake = FakeConn([FakeResult(0, "hello\n", "")])
        with patch("entities.ssh.manager.asyncssh.connect", AsyncMock(return_value=fake)):
            result = await manager.execute("echo hi")
        assert result["ok"] is True
        assert result["exit_code"] == 0
        assert result["stdout"] == "hello\n"
        assert result["connection"] == "web"
        assert fake.run_commands == [compose_exec_command("echo hi", "", True)]

    async def test_nonzero_exit_code(self, manager: SshConnectionManager) -> None:
        fake = FakeConn([FakeResult(127, "", "not found")])
        with patch("entities.ssh.manager.asyncssh.connect", AsyncMock(return_value=fake)):
            result = await manager.execute("badcmd")
        assert result["ok"] is False
        assert result["exit_code"] == 127
        assert result["stderr"] == "not found"
        assert "127" in result["error"] and "not found" in result["error"]
        snapshot = manager.get_snapshot("web")
        assert snapshot is not None and snapshot["status"] == STATUS_CONNECTED

    async def test_stdout_failure_keeps_execution_facts(self, manager: SshConnectionManager) -> None:
        from entities.ssh.schemas import ExecResult

        stdout = "NO_SUDO\n/mihomo \n__ANELF_PWD_BEGIN__/home/test__ANELF_PWD_END__\n"
        fake = FakeConn([FakeResult(1, stdout, "")])
        with patch("entities.ssh.manager.asyncssh.connect", AsyncMock(return_value=fake)):
            result = await manager.execute("check", work_dir="/home/test")
        assert "NO_SUDO" in result["error"] and "1" in result["error"]
        assert "部分生效" in result["hint"]
        assert "cause" not in result and "retryable" not in result
        assert result["work_dir"] == result["requested_work_dir"] == "/home/test"
        assert result["login_user"] == "root" and result["host"] == "192.168.1.10"
        assert result["elapsed_ms"] >= 0
        assert "password" not in result
        assert ExecResult(**result).model_dump() == result

    async def test_stderr_truncation_is_reported(self, manager: SshConnectionManager) -> None:
        fake = FakeConn([FakeResult(1, "", "x" * 5000)])
        with patch("entities.ssh.manager.asyncssh.connect", AsyncMock(return_value=fake)):
            result = await manager.execute("check")
        assert len(result["stderr"]) == 4000
        assert result["truncated"] is True

    async def test_work_dir_prefix(self, manager: SshConnectionManager) -> None:
        fake = FakeConn([FakeResult(0, "", "")])
        with patch("entities.ssh.manager.asyncssh.connect", AsyncMock(return_value=fake)):
            await manager.execute("ls", work_dir="/var/log")
        assert fake.run_commands == [compose_exec_command("ls", "/var/log", True)]

    async def test_connection_reused(self, manager: SshConnectionManager) -> None:
        """连续两次执行复用同一连接（connect 只调用一次）。"""
        fake = FakeConn([FakeResult(0, "a", ""), FakeResult(0, "b", "")])
        connect_mock = AsyncMock(return_value=fake)
        with patch("entities.ssh.manager.asyncssh.connect", connect_mock):
            await manager.execute("cmd1")
            await manager.execute("cmd2")
        assert connect_mock.call_count == 1
        assert len(fake.run_commands) == 2

    async def test_open_failure_reconnects_and_retries(self, manager: SshConnectionManager) -> None:
        """会话打开失败（命令未开始，如池内失效连接）→ 重连并完整重试一次。"""
        broken = FakeConn([OpenError(asyncssh.ConnectionLost("网络中断"))])
        healthy = FakeConn([FakeResult(0, "recovered", "")])
        with patch(
            "entities.ssh.manager.asyncssh.connect",
            AsyncMock(side_effect=[broken, healthy]),
        ):
            result = await manager.execute("cmd")
        assert result["ok"] is True
        assert result["stdout"] == "recovered"

    async def test_open_failure_twice_raises_connection_error(
        self, manager: SshConnectionManager,
    ) -> None:
        """重连后打开仍失败 → ConnectionError（归因 network），不再无限重试。"""
        broken = FakeConn([OpenError(asyncssh.ConnectionLost("网络中断"))])
        broken2 = FakeConn([OpenError(asyncssh.ConnectionLost("仍失败"))])
        with patch(
            "entities.ssh.manager.asyncssh.connect",
            AsyncMock(side_effect=[broken, broken2]),
        ):
            with pytest.raises(ConnectionError):
                await manager.execute("cmd")

    async def test_open_timeout_reconnects_and_retries(
        self, manager: SshConnectionManager,
    ) -> None:
        """会话打开超时（无 RST 静默死链）→ 关闭旧句柄、重连重试一次成功。"""
        dead = FakeConn([HangOpen()])
        healthy = FakeConn([FakeResult(0, "recovered", "")])
        with patch(
            "entities.ssh.manager.asyncssh.connect",
            AsyncMock(side_effect=[dead, healthy]),
        ), patch("entities.ssh.manager.get_config_int", return_value=1):
            result = await manager.execute("cmd")
        assert result["ok"] is True
        assert result["stdout"] == "recovered"
        assert dead.closed is True

    async def test_open_timeout_twice_raises_connection_error(
        self, manager: SshConnectionManager,
    ) -> None:
        """重连后打开仍超时 → ConnectionError，不再等 keepalive 长周期判死。"""
        dead1 = FakeConn([HangOpen()])
        dead2 = FakeConn([HangOpen()])
        with patch(
            "entities.ssh.manager.asyncssh.connect",
            AsyncMock(side_effect=[dead1, dead2]),
        ), patch("entities.ssh.manager.get_config_int", return_value=1):
            with pytest.raises(ConnectionError, match="重连后仍无法建立会话"):
                await manager.execute("cmd")
        assert dead1.closed is True
        assert dead2.closed is True

    async def test_interrupted_mid_command_fails_fast(
        self, manager: SshConnectionManager,
    ) -> None:
        """命令执行中断开（对端关机等）→ 立即抛 SshCommandInterrupted，不重连。"""
        fake = FakeConn([WaitError(asyncssh.ConnectionLost("Connection reset by peer"), "完成 2 项", "warning")])
        connect_mock = AsyncMock(return_value=fake)
        with patch("entities.ssh.manager.asyncssh.connect", connect_mock):
            with pytest.raises(SshCommandInterrupted) as excinfo:
                await manager.execute("sleep 60")
        err = excinfo.value
        assert err.connection == "web"
        assert "reset" in err.reason
        assert err.elapsed_ms >= 0
        assert err.stdout == "完成 2 项" and err.stderr == "warning"
        # 关键断言：未做任何重连尝试
        assert connect_mock.call_count == 1
        snapshot = manager.get_snapshot("web")
        assert snapshot is not None
        assert snapshot["status"] == STATUS_DISCONNECTED

    async def test_command_timeout_closes_process(self, manager: SshConnectionManager) -> None:
        """命令超时关闭执行通道，并与 Web 共用结果未知的回执。"""
        fake = FakeConn([WaitError(asyncio.TimeoutError())])
        with patch("entities.ssh.manager.asyncssh.connect", AsyncMock(return_value=fake)):
            result = await manager.execute("sleep 999")
            assert result["timed_out"] and result["outcome"] == "unknown"
            assert result["retryable"] is False
        assert fake.processes[0].closed is True

    async def test_cancellation_closes_process(self, manager: SshConnectionManager) -> None:
        fake = FakeConn([WaitError(asyncio.CancelledError())])
        with patch("entities.ssh.manager.asyncssh.connect", AsyncMock(return_value=fake)):
            with pytest.raises(asyncio.CancelledError):
                await manager.execute("sleep 60")
        assert fake.processes[0].closed
        assert len(fake.run_commands) == 1


class TestConnectDisconnect:
    async def test_connect_sets_status(self, manager: SshConnectionManager) -> None:
        fake = FakeConn([])
        with patch("entities.ssh.manager.asyncssh.connect", AsyncMock(return_value=fake)):
            snapshot = await manager.connect("web")
        assert snapshot["status"] == STATUS_CONNECTED
        assert snapshot["is_default"] is True

    async def test_connect_missing_raises(self, manager: SshConnectionManager) -> None:
        with pytest.raises(ValueError):
            await manager.connect("ghost")

    async def test_disconnect_resets_status(self, manager: SshConnectionManager) -> None:
        fake = FakeConn([])
        with patch("entities.ssh.manager.asyncssh.connect", AsyncMock(return_value=fake)):
            await manager.connect("web")
        await manager.disconnect("web")
        snapshot = manager.get_snapshot("web")
        assert snapshot is not None
        assert snapshot["status"] == STATUS_DISCONNECTED
        assert fake.closed is True

    async def test_first_connection_requires_success_before_remembering(
        self, manager: SshConnectionManager, seeded_store: SshConfigStore,
    ) -> None:
        with patch.object(asyncssh, "connect", side_effect=ConnectionError("offline")):
            with pytest.raises(ConnectionError):
                await manager.connect("web")
        assert not manager.list_statuses()[0]["auto_connect"]
        fake = FakeConn([])
        with patch.object(asyncssh, "connect", AsyncMock(return_value=fake)), \
                patch.object(seeded_store, "_write", side_effect=OSError("write failed")):
            with pytest.raises(KeyStorageError):
                await manager.connect("web")
        assert fake.closed and not manager.list_statuses()[0]["auto_connect"]

    async def test_startup_isolates_failures_and_allows_disabling_an_offline_host(
        self, manager: SshConnectionManager, seeded_store: SshConfigStore,
    ) -> None:
        await seeded_store.save({"name": "offline", "host": "offline", "username": "u", "password": "pw"})
        await seeded_store.set_auto_connect("web", True)
        await seeded_store.set_auto_connect("offline", True)
        fake = FakeConn([])

        async def dial(host: str, *args: Any, **kwargs: Any) -> FakeConn:
            if host == "offline":
                raise ConnectionError("offline")
            return fake

        with patch.object(asyncssh, "connect", side_effect=dial) as connect:
            manager.start()
            manager.start()
            await asyncio.gather(*manager._restoring.values())
            assert connect.call_count == 2
        offline, web = manager.list_statuses()
        assert offline["status"] == STATUS_ERROR and offline["auto_connect"]
        assert web["status"] == STATUS_CONNECTED and web["auto_connect"]
        await manager.disconnect("offline")
        await manager.close_all()
        assert fake.closed and not manager._restoring
        assert [item["auto_connect"] for item in manager.list_statuses()] == [False, True]
        renamed = await manager.save_profile({"name": "renamed"}, update_name="web")
        assert renamed["auto_connect"]
        changed = await manager.save_profile({"host": "other"}, update_name="renamed")
        assert not changed["auto_connect"]

    @pytest.mark.parametrize("manual", [True, False])
    async def test_shutdown_cancels_handshake_but_only_manual_disconnect_clears_startup(
        self, manager: SshConnectionManager, seeded_store: SshConfigStore, manual: bool,
    ) -> None:
        await seeded_store.set_auto_connect("web", True)
        started = asyncio.Event()

        async def dial(*args: Any, **kwargs: Any) -> None:
            started.set()
            await asyncio.Future()

        with patch.object(asyncssh, "connect", side_effect=dial):
            manager.start()
            async with asyncio.timeout(3):
                await started.wait()
                if manual:
                    await manager.disconnect("web")
                else:
                    await manager.close_all()
        assert not manager._restoring
        snapshot = manager.list_statuses()[0]
        assert snapshot["status"] == STATUS_DISCONNECTED and snapshot["auto_connect"] is not manual


class TestTcpProbe:
    """_probe_tcp 直接覆盖：失败形态与精确归因的映射。"""

    async def test_ok_closes_probe_connection(self) -> None:
        writer = MagicMock()
        writer.wait_closed = AsyncMock()
        open_conn = AsyncMock(return_value=(MagicMock(), writer))
        with patch("entities.ssh.manager.asyncio.open_connection", open_conn):
            await _real_probe_tcp("10.0.0.1", 22)
        writer.close.assert_called_once()

    async def test_timeout_unreachable(self) -> None:
        async def hang(host: str, port: int) -> None:
            await asyncio.sleep(30)

        with patch("entities.ssh.manager.asyncio.open_connection", hang), \
                patch("entities.ssh.manager.get_config_int", return_value=1):
            with pytest.raises(ConnectionError, match="探测超时"):
                await _real_probe_tcp("10.0.0.1", 22)

    async def test_refused_port_closed(self) -> None:
        open_conn = AsyncMock(side_effect=ConnectionRefusedError())
        with patch("entities.ssh.manager.asyncio.open_connection", open_conn):
            with pytest.raises(ConnectionError, match="端口未开放"):
                await _real_probe_tcp("10.0.0.1", 22)

    async def test_dns_failure(self) -> None:
        open_conn = AsyncMock(side_effect=socket.gaierror("Name or service not known"))
        with patch("entities.ssh.manager.asyncio.open_connection", open_conn):
            with pytest.raises(ConnectionError, match="域名解析失败"):
                await _real_probe_tcp("invalid.invalid", 22)

    async def test_disabled_by_zero(self) -> None:
        open_conn = AsyncMock()
        with patch("entities.ssh.manager.asyncio.open_connection", open_conn), \
                patch("entities.ssh.manager.get_config_int", return_value=0):
            await _real_probe_tcp("10.0.0.1", 22)
        open_conn.assert_not_called()


class TestConnectFailureAttribution:
    """连接失败按语义保留异常类型，且探测失败不触发握手。"""

    async def test_probe_failure_skips_handshake(self, manager: SshConnectionManager) -> None:
        async def unreachable(host: str, port: int) -> None:
            raise ConnectionError(
                f"TCP 探测超时: {host}:{port} 无响应，主机不可达或端口被防火墙丢弃"
            )

        connect_mock = AsyncMock()
        with patch("entities.ssh.manager._probe_tcp", unreachable), \
                patch("entities.ssh.manager.asyncssh.connect", connect_mock):
            with pytest.raises(ConnectionError, match="探测超时"):
                await manager.connect("web")
        connect_mock.assert_not_called()
        snapshot = manager.get_snapshot("web")
        assert snapshot is not None
        assert snapshot["status"] == STATUS_ERROR
        assert "探测超时" in snapshot["last_error"]

    async def test_handshake_timeout_message(self, manager: SshConnectionManager) -> None:
        """TCP 通但握手超时 → 带明确指引的 ConnectionError（不再丢失超时细节）。"""
        async def hang_connect(*args: Any, **kwargs: Any) -> None:
            await asyncio.sleep(30)

        with patch("entities.ssh.manager.asyncssh.connect", hang_connect), \
                patch("entities.ssh.manager.get_config_int", return_value=1):
            with pytest.raises(ConnectionError, match="握手超时"):
                await manager.connect("web")

    async def test_auth_failure_maps_permission_error(self, manager: SshConnectionManager) -> None:
        denied = AsyncMock(side_effect=asyncssh.PermissionDenied("Permission denied"))
        with patch("entities.ssh.manager.asyncssh.connect", denied):
            with pytest.raises(PermissionError, match="认证失败"):
                await manager.connect("web")
        snapshot = manager.get_snapshot("web")
        assert snapshot is not None
        assert snapshot["status"] == STATUS_ERROR

    async def test_missing_key_file_passthrough(
        self, manager: SshConnectionManager, seeded_store: SshConfigStore,
    ) -> None:
        """本地私钥缺失保留 FileNotFoundError 语义（不误归因为网络）。"""
        await seeded_store.save({
            "name": "keyhost", "host": "10.0.0.9", "port": 22,
            "username": "root", "password": "", "key_path": "/nonexistent/key",
        })
        connect_mock = AsyncMock()
        with patch("entities.ssh.manager.asyncssh.connect", connect_mock):
            with pytest.raises(FileNotFoundError, match="私钥文件不存在"):
                await manager.connect("keyhost")
        connect_mock.assert_not_called()


class TestSftp:
    async def test_upload(self, manager: SshConnectionManager, tmp_path) -> None:
        local = tmp_path / "up.txt"
        local.write_text("data")
        fake = FakeConn([])
        with patch("entities.ssh.manager.asyncssh.connect", AsyncMock(return_value=fake)):
            result = await manager.upload(str(local), "/remote/up.txt")
        assert result["ok"] is True
        assert result["size"] == 4
        assert fake.sftp.put_calls == [(str(local), "/remote/up.txt")]
        assert fake.sftp.exited is True

    async def test_upload_missing_local_raises(self, manager: SshConnectionManager) -> None:
        with pytest.raises(FileNotFoundError):
            await manager.upload("/nonexistent/file.txt", "/remote/x")

    async def test_download(self, manager: SshConnectionManager, tmp_path) -> None:
        local = tmp_path / "down.txt"
        fake = FakeConn([])
        with patch("entities.ssh.manager.asyncssh.connect", AsyncMock(return_value=fake)):
            result = await manager.download("/remote/down.txt", str(local))
        assert result["ok"] is True
        assert result["size"] == 4 and local.read_bytes() == b"data"
        assert fake.sftp.exited and len(fake.sftp.get_calls) == 1

    @pytest.mark.parametrize("error", [asyncssh.SFTPFailure("short read"), asyncio.CancelledError()])
    async def test_interrupted_download_preserves_original(self, manager, tmp_path, error, monkeypatch) -> None:
        local = tmp_path / "files" / "saved"
        local.parent.mkdir()
        local.write_bytes(b"original")
        fake = FakeConn([])

        async def fail(remote: str, path: str, **kwargs) -> None:
            Path(path).write_bytes(b"partial")
            assert local.read_bytes() == b"original"
            raise error

        monkeypatch.setattr(fake.sftp, "get", fail)
        with patch("entities.ssh.manager.asyncssh.connect", AsyncMock(return_value=fake)):
            with pytest.raises(type(error)):
                await manager.download("/remote/file", str(local))
        assert fake.sftp.exited and list(local.parent.iterdir()) == [local]
        assert local.read_bytes() == b"original"


class TestStatusSnapshot:
    async def test_list_statuses_masks_nothing_but_state(self, manager: SshConnectionManager) -> None:
        statuses = manager.list_statuses()
        assert len(statuses) == 1
        entry = statuses[0]
        assert entry["name"] == "web"
        assert entry["status"] == STATUS_DISCONNECTED
        # 快照不含凭据字段
        assert "password" not in entry
        assert "key_path" not in entry

    async def test_remove_profile_clears_pool(self, manager: SshConnectionManager) -> None:
        fake = FakeConn([])
        with patch("entities.ssh.manager.asyncssh.connect", AsyncMock(return_value=fake)):
            await manager.connect("web")
        assert await manager.remove_profile("web") is True
        assert manager.get_snapshot("web") is None
        assert fake.closed is True


class TestComposeExecCommand:
    """命令组装纯函数：cd 前缀 + pwd 捕获尾块（保留原退出码）。"""

    def test_plain_command_gets_capture_tail(self) -> None:
        composed = compose_exec_command("echo hi", "", True)
        assert composed.startswith("echo hi\n")
        assert "__anelf_ec=$?" in composed
        assert "$PWD" in composed
        assert composed.endswith("exit $__anelf_ec")

    def test_work_dir_wraps_brace_group(self) -> None:
        composed = compose_exec_command("ls", "/var/log", True)
        assert composed.startswith("cd /var/log && {\nls\n")
        # 捕获尾块在组内：cd 失败时整组跳过（无标记、退出码为 cd 的）
        assert composed.rstrip().endswith("}")

    def test_work_dir_quoted(self) -> None:
        composed = compose_exec_command("ls", "/my dir/app", True)
        assert composed.startswith("cd '/my dir/app' && {")

    def test_tracking_disabled_legacy_concat(self) -> None:
        assert compose_exec_command("ls; whoami", "/var/log", False) == "cd /var/log && {\nls; whoami\n}"
        assert compose_exec_command("ls", "", False) == "ls"


class TestExtractCapturedPwd:
    def test_extract_and_strip(self) -> None:
        stdout = "file1\nfile2\n\n__ANELF_PWD_BEGIN__/var/log__ANELF_PWD_END__\n"
        path, cleaned = extract_captured_pwd(stdout)
        assert path == "/var/log"
        assert cleaned == "file1\nfile2"

    def test_no_marker_passthrough(self) -> None:
        assert extract_captured_pwd("plain output\n") == (None, "plain output\n")

    def test_last_marker_wins(self) -> None:
        stdout = (
            "__ANELF_PWD_BEGIN__/fake__ANELF_PWD_END__\n"
            "real output\n__ANELF_PWD_BEGIN__/real__ANELF_PWD_END__\n"
        )
        path, cleaned = extract_captured_pwd(stdout)
        assert path == "/real"
        assert "__ANELF_PWD_BEGIN__/fake__ANELF_PWD_END__" in cleaned


class TestWorkDirTracking:
    """execute 的远程工作目录捕获与持久化（POSIX pwd 捕获）。"""

    async def test_disabling_tracking_drops_stale_directory(self, manager: SshConnectionManager) -> None:
        fake = FakeConn([FakeResult(0, "__ANELF_PWD_BEGIN__/old__ANELF_PWD_END__\n"), FakeResult()])
        with patch("entities.ssh.manager.asyncssh.connect", AsyncMock(return_value=fake)):
            await manager.execute("cd /old")
            with patch.object(manager_module, "get_config_bool", return_value=False):
                result = await manager.execute("pwd")
        assert fake.run_commands[-1] == "pwd"
        assert result["work_dir"] == result["requested_work_dir"] == ""
        snapshot = manager.get_snapshot("web")
        assert snapshot is not None and snapshot["work_dir"] == ""

    @staticmethod
    def _stdout_with_marker(body: str, path: str) -> str:
        return f"{body}\n__ANELF_PWD_BEGIN__{path}__ANELF_PWD_END__\n"

    async def test_captured_dir_persists_and_applies_next(
        self, manager: SshConnectionManager,
    ) -> None:
        fake = FakeConn([
            FakeResult(0, self._stdout_with_marker("ok", "/var/www"), ""),
            FakeResult(0, self._stdout_with_marker("ok2", "/var/www"), ""),
        ])
        with patch("entities.ssh.manager.asyncssh.connect", AsyncMock(return_value=fake)):
            first = await manager.execute("cd /var/www && ls")
            second = await manager.execute("ls")
        assert first["work_dir"] == "/var/www"
        assert first["stdout"] == "ok"
        # 第二次执行自动带上持久目录前缀
        assert fake.run_commands[1].startswith("cd /var/www && {")
        assert second["work_dir"] == "/var/www"

    async def test_late_success_cannot_overwrite_the_next_directory(self, manager, monkeypatch):
        entered, release = asyncio.Event(), asyncio.Event()
        drain = manager_module.drain_output

        async def staggered(process, out, err):
            if process is fake.processes[0]:
                entered.set()
                await release.wait()
            await drain(process, out, err)

        fake = FakeConn([FakeResult(0, self._stdout_with_marker("ok", path))
                         for path in ("/older", "/newer", "/newer")])
        monkeypatch.setattr(manager_module, "drain_output", staggered)
        with patch("entities.ssh.manager.asyncssh.connect", AsyncMock(return_value=fake)):
            slow = asyncio.create_task(manager.execute("cd /older"))
            try:
                await asyncio.wait_for(entered.wait(), 3)
                second = await manager.execute("cd /newer")
            finally:
                release.set()
            first = await slow
            next_call = await manager.execute("pwd")
        assert first["work_dir"] == "/older"
        assert second["work_dir"] == next_call["requested_work_dir"] == "/newer"

    async def test_explicit_work_dir_overrides_persisted(
        self, manager: SshConnectionManager,
    ) -> None:
        fake = FakeConn([
            FakeResult(0, self._stdout_with_marker("", "/a"), ""),
            FakeResult(0, self._stdout_with_marker("", "/b"), ""),
        ])
        with patch("entities.ssh.manager.asyncssh.connect", AsyncMock(return_value=fake)):
            await manager.execute("true")
            result = await manager.execute("true", work_dir="/b")
        assert fake.run_commands[1].startswith("cd /b && {")
        assert result["work_dir"] == "/b"

    async def test_missing_marker_with_dir_self_heals(
        self, manager: SshConnectionManager,
    ) -> None:
        """cd 失败（无捕获标记、非零码）→ 清除持久目录偏好，下条命令回归登录目录。"""
        fake = FakeConn([
            FakeResult(0, self._stdout_with_marker("", "/gone"), ""),
            FakeResult(1, "", "bash: cd: /gone: No such file or directory"),
            FakeResult(0, self._stdout_with_marker("home", "/root"), ""),
        ])
        with patch("entities.ssh.manager.asyncssh.connect", AsyncMock(return_value=fake)):
            await manager.execute("true")
            failed = await manager.execute("ls")
            third = await manager.execute("pwd")
        assert failed["ok"] is False
        assert failed["work_dir"] == ""
        assert not fake.run_commands[2].startswith("cd ")
        assert third["work_dir"] == "/root"

    async def test_tracking_disabled_no_wrap(
        self, manager: SshConnectionManager, monkeypatch,
    ) -> None:
        monkeypatch.setattr(
            manager_module, "get_config_bool",
            lambda key, default=False: False if key == "ssh_work_dir_tracking" else default,
        )
        fake = FakeConn([FakeResult(0, "x", "")])
        with patch("entities.ssh.manager.asyncssh.connect", AsyncMock(return_value=fake)):
            result = await manager.execute("ls", work_dir="/var/log")
        assert fake.run_commands == ["cd /var/log && {\nls\n}"]
        assert result["work_dir"] == ""

    async def test_disconnect_resets_work_dir(
        self, manager: SshConnectionManager,
    ) -> None:
        fake = FakeConn([FakeResult(0, self._stdout_with_marker("", "/var/www"), "")])
        with patch("entities.ssh.manager.asyncssh.connect", AsyncMock(return_value=fake)):
            await manager.execute("cd /var/www")
            await manager.disconnect("web")
        snapshot = manager.get_snapshot("web")
        assert snapshot is not None and snapshot["work_dir"] == ""


class TestChdirBanner:
    """sshd 登录目录缺失横幅：从 stderr 剥离并记为连接状态（防掩盖真实错误）。"""

    _BANNER = "Could not chdir to home directory /home/u1: No such file or directory\n"

    async def test_banner_stripped_and_recorded(
        self, manager: SshConnectionManager,
    ) -> None:
        fake = FakeConn([FakeResult(1, "", self._BANNER + "mkdir: 无法创建目录")])
        with patch("entities.ssh.manager.asyncssh.connect", AsyncMock(return_value=fake)):
            result = await manager.execute("mkdir /x")
        assert result["stderr"] == "mkdir: 无法创建目录"
        snapshot = manager.get_snapshot("web")
        assert snapshot is not None
        assert snapshot["home_missing"] == "/home/u1"

    async def test_absent_banner_clears_flag(self, manager: SshConnectionManager) -> None:
        """横幅消失（远端已修复登录目录）→ 状态自愈清除。"""
        fake = FakeConn([
            FakeResult(0, "", self._BANNER),
            FakeResult(0, "ok", ""),
        ])
        with patch("entities.ssh.manager.asyncssh.connect", AsyncMock(return_value=fake)):
            first = await manager.execute("true")
            await manager.execute("true")
        assert first["stderr"] == ""
        snapshot = manager.get_snapshot("web")
        assert snapshot is not None
        assert snapshot["home_missing"] == ""

    async def test_no_banner_untouched(self, manager: SshConnectionManager) -> None:
        fake = FakeConn([FakeResult(1, "", "boom")])
        with patch("entities.ssh.manager.asyncssh.connect", AsyncMock(return_value=fake)):
            result = await manager.execute("bad")
        assert result["stderr"] == "boom"
        snapshot = manager.get_snapshot("web")
        assert snapshot is not None
        assert snapshot["home_missing"] == ""

    async def test_reconnect_resets_flag(self, manager: SshConnectionManager) -> None:
        fake = FakeConn([FakeResult(0, "", self._BANNER)])
        with patch("entities.ssh.manager.asyncssh.connect", AsyncMock(return_value=fake)):
            await manager.execute("true")
        assert (manager.get_snapshot("web") or {})["home_missing"] == "/home/u1"
        await manager.disconnect("web")
        fresh = FakeConn([])
        with patch("entities.ssh.manager.asyncssh.connect", AsyncMock(return_value=fresh)):
            await manager.connect("web")
        assert (manager.get_snapshot("web") or {})["home_missing"] == ""


class TestRunCapture:
    async def test_returns_stdout_when_connected(
        self, manager: SshConnectionManager,
    ) -> None:
        fake = FakeConn([FakeResult(0, "captured", ""), FakeResult(0, "文档" * 200000, "")])
        with patch("entities.ssh.manager.asyncssh.connect", AsyncMock(return_value=fake)):
            await manager.connect("web")
            out = await manager.run_capture("web", "cat AGENTS.md")
            assert await manager.run_capture("web", "cat README.md") is None
        assert out == "captured"

    async def test_returns_none_when_not_connected(
        self, manager: SshConnectionManager,
    ) -> None:
        assert await manager.run_capture("web", "pwd") is None

    async def test_failure_returns_none(
        self, manager: SshConnectionManager,
    ) -> None:
        fake = FakeConn([OpenError(OSError("链路抖动"))])
        with patch("entities.ssh.manager.asyncssh.connect", AsyncMock(return_value=fake)):
            await manager.connect("web")
            assert await manager.run_capture("web", "pwd") is None


class TestDecodeRemoteText:
    """远端输出智能解码：Windows GBK 代码页中文不再乱码，UTF-8 路径不受影响。"""

    def test_gbk_chinese_corrected(self) -> None:
        """GBK 编码的 Windows 中文错误（GBK 字节对常为合法 UTF-8 双字节
        序列，utf-8/replace 会静默产出希腊字母乱码）经矫正还原。"""
        data = "系统找不到指定的路径。\r\n".encode("gbk")
        assert decode_remote_text(data) == "系统找不到指定的路径。\r\n"

    def test_gbk_mixed_content(self) -> None:
        data = "素材包（pmx 同目录贴图是否在）".encode("gbk")
        assert decode_remote_text(data) == "素材包（pmx 同目录贴图是否在）"

    def test_utf8_chinese_untouched(self) -> None:
        data = "文件不存在\n".encode("utf-8")
        assert decode_remote_text(data) == "文件不存在\n"

    def test_utf8_emoji_untouched(self) -> None:
        data = "done ✅🐾\n".encode("utf-8")
        assert decode_remote_text(data) == "done ✅🐾\n"

    def test_ascii_passthrough(self) -> None:
        assert decode_remote_text(b"total 42\n") == "total 42\n"

    def test_binary_falls_back_to_replace(self) -> None:
        """真二进制：GB18030 结果无 CJK 不采信，回退 utf-8/replace。"""
        out = decode_remote_text(bytes([0x00, 0xFF, 0xFE, 0x01, 0x99, 0x88, 0x77]))
        assert isinstance(out, str)

    def test_str_and_none_passthrough(self) -> None:
        assert decode_remote_text("abc") == "abc"
        assert decode_remote_text(None) == ""
        assert decode_remote_text(b"") == ""

    async def test_execute_decodes_gbk_stdout(
        self, manager: SshConnectionManager,
    ) -> None:
        """execute 链路：bytes 形态的 GBK stdout 经智能解码后进入结构化结果。"""
        gbk_stdout = "系统找不到指定的路径。\r\n".encode("gbk")
        fake = FakeConn([FakeResult(1, gbk_stdout, b"")])
        with patch("entities.ssh.manager.asyncssh.connect", AsyncMock(return_value=fake)):
            result = await manager.execute("dir C:\\nothing", name="web")
        assert result["stdout"] == "系统找不到指定的路径。\r\n"
