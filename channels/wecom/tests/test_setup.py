"""安装、扫码和错误边界。仅使用内存归档、临时目录和模拟官方进程。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import tarfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI

from channels.wecom import cli, package
from channels.wecom.login import Login
from channels.wecom.router import build_router
from core.lifecycle import Lifecycle


@pytest.fixture
def isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(package, "channel_data_dir", lambda _: str(tmp_path))
    monkeypatch.setattr(cli, "channel_data_dir", lambda _: str(tmp_path))
    monkeypatch.setattr(package.shutil, "which", lambda _: None)
    monkeypatch.setattr(package, "target", lambda: "fixture")
    return tmp_path


def archive(name: str, content: bytes) -> bytes:
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as tar:
        entry = tarfile.TarInfo(name)
        entry.size = len(content)
        tar.addfile(entry, io.BytesIO(content))
    return stream.getvalue()


def pin(monkeypatch: pytest.MonkeyPatch, data: bytes, payload: bytes) -> None:
    monkeypatch.setitem(
        package._DIGESTS,
        "fixture",
        (
            base64.b64encode(hashlib.sha512(data).digest()).decode(),
            hashlib.sha256(payload).hexdigest(),
        ),
    )


async def test_install_checks_source_digest_and_version_before_replace(
    isolated: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = b"offline binary"
    data = archive("package/bin/" + package.NAME, payload)
    pin(monkeypatch, data, payload)
    dest = package.local_binary()
    dest.parent.mkdir()
    dest.write_bytes(b"previous version")
    profile = isolated / "profile"
    profile.mkdir()
    credential = profile / "credentials.enc"
    credential.write_bytes(b"untouched")
    responses = iter([b"modified", data, data])

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "registry.npmjs.org"
        assert request.url.path.endswith(f"cli-fixture-{package.VERSION}.tgz")
        return httpx.Response(200, content=next(responses))

    monkeypatch.setattr(
        package, "async_network_client", lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(respond))
    )
    run = AsyncMock(
        side_effect=[(0, b"wecom-cli 0.1.0"), (0, b"wecom-cli 1.3.4"), (0, b"wecom-cli 1.3.4"), (0, b"authorized")]
    )
    monkeypatch.setattr(cli, "run", run)
    with pytest.raises(cli.CliError, match="校验"):
        await cli.install()
    assert dest.read_bytes() == b"previous version" and not run.await_count
    with pytest.raises(cli.CliError, match="不匹配"):
        await cli.install()
    assert dest.read_bytes() == b"previous version"
    state = await cli.install()
    assert state["ready"] and state["authorized"] and state["source"] == "channel"
    assert credential.read_bytes() == b"untouched" and dest.read_bytes() == payload
    dest.write_bytes(b"replaced binary")
    assert "校验失败" in (await cli.inspect())["issue"]
    assert run.await_count == 4


async def test_web_setup_permissions_and_isolated_status(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = FastAPI()
    app.include_router(build_router())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        state = (await client.get("/setup")).json()
        assert not state["installed"] and not state["authorized"] and not state["ready"]
        assert "安装" in state["issue"]
        run = AsyncMock(
            side_effect=[
                (0, b"authorized"),
                (0, b'{"extra_identity_context":"userid: employee"}'),
                (1, b'{"errcode":853006,"errmsg":"internal token"}'),
            ]
        )
        monkeypatch.setattr(cli, "run", run)
        result = await client.post("/check", json={"groups": True})
        assert result.status_code == 409 and "853006" in result.text and "internal token" not in result.text
        assert run.await_count == 3
        assert all("send" not in call.args for call in run.await_args_list)


async def test_identity_returns_only_employee_fields_without_reading_chats(monkeypatch: pytest.MonkeyPatch) -> None:
    app = FastAPI()
    app.include_router(build_router())
    run = AsyncMock(
        side_effect=[
            (0, b"authorized"),
            (
                0,
                '{"extra_identity_context":"机器人身份：\\n名字：private\\nID：bot\\n授权真人用户身份：\\n姓名: 安 青\\nID: Wo_a-9=\\nprivate"}'.encode(),
            ),
            (0, b"authorized"),
            (0, b'{"extra_identity_context":"userid: employee"}'),
            (0, b"unauthorized"),
        ]
    )
    monkeypatch.setattr(cli, "run", run)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.post("/identity")).json() == {"name": "安 青", "userid": "Wo_a-9="}
        assert (await client.post("/identity")).json() == {"name": "", "userid": "employee"}
        assert (await client.post("/identity")).status_code == 409
    assert [call.args[:2] for call in run.await_args_list] == [
        ("auth", "show"),
        ("identity", "whoami"),
        ("auth", "show"),
        ("identity", "whoami"),
        ("auth", "show"),
    ]


async def test_qr_cancel_confirmation_and_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    login = Login()
    confirmed = asyncio.Event()
    terminated = asyncio.Event()
    files: list[Path] = []

    async def run(*args: str, **kwargs: Any) -> tuple[int, bytes]:
        if args == ("auth", "show", "--status"):
            return 0, b"authorized"
        assert args[:5] == ("auth", "init", "--noninteractive", "--no-browser", "--output-qrcode")
        assert args[-1] == "login.png"
        path = kwargs["cwd"] / args[-1]
        files.append(path)
        path.write_bytes(b"\x89PNG\r\n\x1a\nfakeIEND\xaeB\x60\x82")
        try:
            await confirmed.wait()
            return 0, b"private bot binding"
        finally:
            terminated.set()

    monkeypatch.setattr(cli, "run", run)
    monkeypatch.setattr("channels.wecom.login.get_channel_manager", lambda: SimpleNamespace(get=lambda _: None))
    try:
        first = await login.start()
        assert first["qr_png"].startswith("data:image/png;base64,") and "binding" not in str(first)
        with pytest.raises(cli.CliError, match="等待"):
            await login.install()
        await login.close("unknown")
        assert login.busy
        await login.close(first["session_id"])
        assert terminated.is_set() and not files[0].exists()
        assert login.status(first["session_id"])["status"] == "timeout"
        second = await login.start()
        confirmed.set()
        assert login._task
        await asyncio.wait_for(login._task, 2)
        assert login.status(second["session_id"])["status"] == "confirmed"
        assert files[0].parent != files[1].parent and not files[1].parent.exists()
    finally:
        await login.close()
        await Lifecycle.unregister("channel.wecom.qr_login")


@pytest.mark.parametrize(
    ("exit_code", "output", "expected", "attempts"),
    [
        (1, b'{"error":{"code":893006,"message":"private"}}', "893006.*临时目录", 1),
        (1, b'progress\r\n{\n  "error": {"code":893101, "source":"private"}\n}', "893101.*网络", 2),
        (1, b'{"errcode":853004,"errmsg":"private"}', "853004", 1),
        (1, b"private", "CLI 退出码 1", 1),
        (0, b"private", "未生成有效二维码", 1),
    ],
)
async def test_pre_qr_failure_is_actionable_and_redacted(
    monkeypatch: pytest.MonkeyPatch, exit_code: int, output: bytes, expected: str, attempts: int
) -> None:
    login = Login()
    run = AsyncMock(return_value=(exit_code, output))
    warning = Mock()
    monkeypatch.setattr(cli, "run", run)
    monkeypatch.setattr("channels.wecom.login.log", warning)
    monkeypatch.setattr("channels.wecom.login.get_channel_manager", lambda: SimpleNamespace(get=lambda _: None))
    try:
        with pytest.raises(cli.CliError, match=expected) as failure:
            await login.start()
        assert "二维码" in str(failure.value) and "过期" not in str(failure.value)
        assert "private" not in str(failure.value) + str(warning.call_args)
        assert run.await_count == attempts and not login.busy
        assert all(not call.kwargs["cwd"].exists() for call in run.await_args_list)
    finally:
        await Lifecycle.unregister("channel.wecom.qr_login")


@pytest.mark.parametrize(("code", "expected"), [(893101, "error"), (893202, "timeout")])
async def test_qr_retry_before_display_only(
    isolated: Path, monkeypatch: pytest.MonkeyPatch, code: int, expected: str
) -> None:
    login = Login()
    paths: list[Path] = []
    finish = asyncio.Event()
    monkeypatch.setattr(package, "executable", lambda: isolated / "wecom-cli")
    monkeypatch.setattr("channels.wecom.login.get_channel_manager", lambda: SimpleNamespace(get=lambda _: None))

    @asynccontextmanager
    async def launch(*args: str, **kwargs: Any) -> AsyncIterator[SimpleNamespace]:
        cwd = kwargs["cwd"]
        assert kwargs["env"]["WECOM_CLI_CONFIG_DIR"] == str(isolated / "profile")
        assert cwd != isolated / "profile" and args[-1] == "login.png"
        assert all(not previous.exists() for previous in paths)
        paths.append(cwd)
        if len(paths) == 1:
            output = b'progress\n{"error":{"code":893101}}'
        else:
            (cwd / args[-1]).write_bytes(b"\x89PNG\r\n\x1a\nfakeIEND\xaeB\x60\x82")
            await finish.wait()
            output = b'https://private.invalid/\n{"error":{"code":%d}}' % code
        yield SimpleNamespace(returncode=1, communicate=AsyncMock(return_value=(output, None)))

    monkeypatch.setattr(cli, "managed_process", launch)
    try:
        result = await login.start()
        assert login.status(result["session_id"])["status"] == "wait"
        finish.set()
        assert login._task
        await asyncio.wait_for(login._task, 2)
        state = login.status(result["session_id"])
        assert state["status"] == expected and str(code) in state["error"] and "private" not in str(state)
        assert len(paths) == 2 and not paths[-1].exists()
    finally:
        await Lifecycle.unregister("channel.wecom.qr_login")


async def test_only_channel_profile_and_no_shell(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    binary = isolated / "wecom-cli"
    monkeypatch.setattr(package, "executable", lambda: binary)
    monkeypatch.setenv("WECOM_CLI_ACCESS_TOKEN", "other-account")
    monkeypatch.setenv("WECOM_CLI_BASE_URL", "https://other.invalid")
    text = '$(echo secret) & "test"'

    @asynccontextmanager
    async def launch(*args: str, **kwargs: Any) -> AsyncIterator[SimpleNamespace]:
        assert args[0] == str(binary) and args[1:4] == ("message", "send", "--json")
        assert args[4].startswith("{") and len(args) == 5
        assert not kwargs.get("shell") and kwargs["cwd"] == isolated / "profile"
        env = kwargs["env"]
        assert env["WECOM_CLI_CONFIG_DIR"] == str(isolated / "profile")
        assert "WECOM_CLI_ACCESS_TOKEN" not in env and "WECOM_CLI_BASE_URL" not in env
        yield SimpleNamespace(
            returncode=1, communicate=AsyncMock(return_value=(b'{"error":{"code":893201,"message":"private"}}', None))
        )

    monkeypatch.setattr(cli, "managed_process", launch)
    with pytest.raises(cli.PermissionDenied, match="重新扫码") as failure:
        await cli.call("message", "send", text={"content": text})
    assert "private" not in str(failure.value) and "secret" not in str(failure.value)


async def test_no_replay_when_send_times_out(isolated: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(package, "executable", lambda: isolated / "wecom-cli")
    ended = asyncio.Event()
    calls = 0

    @asynccontextmanager
    async def launch(*args: str, **kwargs: Any) -> AsyncIterator[SimpleNamespace]:
        nonlocal calls
        calls += 1
        try:
            yield SimpleNamespace(communicate=asyncio.Event().wait)
        finally:
            ended.set()

    monkeypatch.setattr(cli, "managed_process", launch)
    with pytest.raises(cli.CliError, match="勿自动重发"):
        await cli.run("message", "send", timeout=0.1)
    assert ended.is_set() and calls == 1
