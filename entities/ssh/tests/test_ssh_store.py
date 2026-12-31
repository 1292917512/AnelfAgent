"""SshConfigStore 连接配置持久化测试。

覆盖：CRUD、字段校验、默认连接管理、重命名、${ENV_VAR} 引用保留、文件权限。
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import asyncssh
import pytest

from core import local_secrets
from entities.ssh import tools
from entities.ssh.key_store import KeyStorageError
from entities.ssh.manager import SshConnectionManager
from entities.ssh.store import SshConfigStore


@pytest.fixture
def store(tmp_path: Path) -> SshConfigStore:
    return SshConfigStore(str(tmp_path / "connections.json"), user_dir=tmp_path / "local-user")


@pytest.fixture
def profile():
    return {
        "name": "web",
        "host": "192.168.1.10",
        "port": 22,
        "username": "root",
        "password": "secret",
        "description": "生产 Web",
    }


class TestSaveAndGet:
    async def test_save_and_get(self, store: SshConfigStore, profile: dict) -> None:
        entry = await store.save(profile)
        assert entry["name"] == "web"
        got = store.get("web")
        assert got is not None
        assert got["host"] == "192.168.1.10"
        assert got["username"] == "root"

    async def test_get_missing_returns_none(self, store: SshConfigStore) -> None:
        assert store.get("nonexistent") is None

    async def test_first_connection_becomes_default(self, store: SshConfigStore, profile: dict) -> None:
        await store.save(profile)
        assert store.get_default_name() == "web"

    async def test_update_preserves_created_at(self, store: SshConfigStore, profile: dict) -> None:
        first = await store.save(profile)
        with pytest.raises(FileExistsError):
            await store.save({**profile, "host": "10.0.0.1"})
        assert store.get("web") == first
        updated = await store.save({"host": "10.0.0.1"}, rename_from="web")
        assert updated["host"] == "10.0.0.1"
        assert updated["created_at"] == first["created_at"]


class TestValidation:
    @pytest.mark.parametrize(
        "override",
        [
            {"name": ""},                       # 空名称
            {"name": "has space"},              # 非法字符
            {"host": ""},                       # 空主机
            {"username": ""},                   # 空用户名
            {"port": 0},                        # 端口过小
            {"port": 70000},                    # 端口过大
            {"password": "", "key_path": ""},   # 无任何凭据
            {"key_path": "id_rsa", "password": "password"},
            {"password": "", "private_key": "ssh-ed25519 public-key"},
            {"password": "", "private_key": "x" * (64 * 1024 + 1)},
            {"password": "", "key_path": "id_rsa", "private_key": "conflict"},
        ],
    )
    async def test_invalid_profile_raises(self, store: SshConfigStore, profile: dict, override: dict) -> None:
        with pytest.raises(ValueError):
            await store.save({**profile, **override})

    async def test_key_only_auth_is_valid(self, store: SshConfigStore, profile: dict) -> None:
        entry = await store.save({**profile, "password": "", "key_path": "~/.ssh/id_rsa"})
        assert entry["key_path"] == "~/.ssh/id_rsa"

    async def test_ssh_add_imports_without_echoing_credentials(
        self, store: SshConfigStore, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        manager = SshConnectionManager(store)
        monkeypatch.setattr(tools, "get_ssh_manager", lambda: manager)
        monkeypatch.setattr(tools, "get_ssh_store", lambda: store)
        generated = asyncssh.generate_private_key("ssh-ed25519")
        key = generated.export_private_key().decode()
        mixed = await tools.ssh_add("web", "host", "user", private_key=key, password="test password")
        assert json.loads(mixed)["cause"] == "param" and store.get("web") is None
        assert key.splitlines()[1] not in mixed and "test password" not in mixed
        result = await tools.ssh_add("web", "host", "user", private_key=key)
        saved = store.get("web")
        assert json.loads(result)["ok"] and saved and saved["key_ref"] and "private_key" not in saved
        for output in (result, tools.ssh_list()):
            assert key.splitlines()[1] not in output and "test password" not in output
            assert saved["key_ref"] not in output
        failed = await tools.ssh_add("invalid", "host", "user", private_key="invalid key material")
        assert json.loads(failed)["cause"] == "param" and "invalid key material" not in failed
        duplicate = json.loads(await tools.ssh_add(" web ", "other", "user", password="test password"))
        assert duplicate["cause"] == "state" and not duplicate["retryable"] and "已存在" in duplicate["error"]
        assert store.get("web") == saved
        assert (await store.load_private_key(saved["key_ref"])).public_data == generated.public_data

    async def test_switch_authentication_removes_only_previous_credentials(
        self, store: SshConfigStore, profile: dict, tmp_path: Path,
    ) -> None:
        await store.save(profile)
        path = await store.save({"key_path": "~/.ssh/demo", "passphrase": "path phrase"}, rename_from="web")
        assert not path["password"] and path["passphrase"] == "path phrase"
        key = asyncssh.generate_private_key("ssh-ed25519").export_private_key().decode()
        imported = await store.save({"private_key": key}, rename_from="web")
        assert not imported["key_path"] and not imported["password"] and "passphrase" not in imported
        blob = tmp_path / "local-user" / "ssh" / (imported["key_ref"] + ".bin")
        with pytest.raises(ValueError):
            await store.save({"private_key": "", "password": ""}, rename_from="web")
        assert blob.exists() and store.get("web") == imported
        password = await store.save({"private_key": "", "key_path": "", "password": "new"}, rename_from="web")
        assert password["password"] == "new" and "key_ref" not in password and not blob.exists()


class TestDefault:
    async def test_set_default(self, store: SshConfigStore, profile: dict) -> None:
        await store.save(profile)
        await store.save({**profile, "name": "db", "host": "10.0.0.2"})
        await store.set_default("db")
        assert store.get_default_name() == "db"

    async def test_set_default_missing_raises(self, store: SshConfigStore, profile: dict) -> None:
        await store.save(profile)
        with pytest.raises(ValueError):
            await store.set_default("nonexistent")


class TestRename:
    async def test_concurrent_create_does_not_overwrite_renamed_key(
        self, store: SshConfigStore, profile: dict,
    ) -> None:
        await store.save(profile)
        manager = SshConnectionManager(store)
        key = asyncssh.generate_private_key("ssh-ed25519")
        rename = asyncio.create_task(manager.save_profile(
            {"name": "db", "private_key": key.export_private_key().decode()}, update_name="web",
        ))
        with pytest.raises(FileExistsError):
            await asyncio.gather(rename, manager.save_profile({**profile, "name": "db"}))
        renamed = await rename
        assert store.get("db") == renamed and store.get("web") is None
        assert (await store.load_private_key(renamed["key_ref"])).public_data == key.public_data

    async def test_rename(self, store: SshConfigStore, profile: dict) -> None:
        await store.save(profile)
        await store.save({**profile, "name": "web2"}, rename_from="web")
        assert store.get("web") is None
        assert store.get("web2") is not None

    async def test_rename_updates_default(self, store: SshConfigStore, profile: dict) -> None:
        await store.save(profile)
        assert store.get_default_name() == "web"
        await store.save({**profile, "name": "web2"}, rename_from="web")
        assert store.get_default_name() == "web2"

    async def test_rename_missing_source_raises(self, store: SshConfigStore, profile: dict) -> None:
        with pytest.raises(ValueError):
            await store.save(profile, rename_from="ghost")


class TestDelete:
    async def test_delete(self, store: SshConfigStore, profile: dict) -> None:
        await store.save(profile)
        assert await store.delete("web") is True
        assert store.get("web") is None

    async def test_delete_missing_returns_false(self, store: SshConfigStore) -> None:
        assert await store.delete("ghost") is False

    async def test_delete_default_falls_back(self, store: SshConfigStore, profile: dict) -> None:
        await store.save(profile)
        await store.save({**profile, "name": "db", "host": "10.0.0.2"})
        await store.set_default("web")
        await store.delete("web")
        assert store.get_default_name() == "db"


class TestPersistence:
    @pytest.mark.parametrize("portable", [False, True] if os.name == "nt" else [True])
    async def test_import_survives_reload_and_rename_without_plaintext(
        self, tmp_path: Path, profile: dict, monkeypatch: pytest.MonkeyPatch, portable: bool,
    ) -> None:
        if portable:
            monkeypatch.setattr(local_secrets, "_USE_DPAPI", False)
        root = tmp_path / "user"
        config = tmp_path / "project" / "connections.json"
        key = asyncssh.generate_private_key("ssh-ed25519")
        text = key.export_private_key().decode()
        phrase = "local key phrase"
        store = SshConfigStore(str(config), user_dir=root)
        entry = await store.save({**profile, "password": "", "private_key": text, "passphrase": phrase})
        ref = entry["key_ref"]
        blob = root / "ssh" / f"{ref}.bin"
        assert list(config.parent.iterdir()) == [config]
        assert "private_key" not in entry and "passphrase" not in entry
        for data in (config.read_bytes(), blob.read_bytes()):
            assert text.splitlines()[1].encode() not in data and phrase.encode() not in data
        assert (root / "keys" / "ssh.key").is_file() == portable
        if os.name == "posix":
            assert blob.stat().st_mode & 0o777 == 0o600
            assert (root / "keys" / "ssh.key").stat().st_mode & 0o777 == 0o600
        restarted = SshConfigStore(str(config), user_dir=root)
        renamed = await restarted.save({"name": "other"}, rename_from="web")
        assert renamed["key_ref"] == ref and restarted.get_default_name() == "other"
        assert (await restarted.load_private_key(ref)).public_data == key.public_data
        if portable:
            local_key = root / "keys" / "ssh.key"
            local_key.unlink()
            with pytest.raises(KeyStorageError):
                await restarted.load_private_key(ref)
            assert not local_key.exists()
        assert await restarted.delete("other") and not blob.exists()

    async def test_migration_and_replacement_roll_back_on_config_failure(
        self, tmp_path: Path, profile: dict, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        config = tmp_path / "connections.json"
        root = tmp_path / "local-user"
        key = asyncssh.generate_private_key("ssh-ed25519")
        old = {**profile, "private_key": key.export_private_key().decode(), "passphrase": "test phrase"}
        original = json.dumps({"connections": [old], "default": "web"})
        config.write_text(original, encoding="utf-8")
        store = SshConfigStore(str(config), user_dir=root)

        def fail(*args: object) -> None:
            raise OSError("write failed")

        with monkeypatch.context() as patch:
            patch.setattr(store, "_write", fail)
            with pytest.raises(KeyStorageError, match="迁移失败"):
                store.list_profiles()
        assert config.read_text(encoding="utf-8") == original
        assert not list((root / "ssh").glob("*.bin"))
        migrated = store.get("web")
        assert migrated and "private_key" not in migrated and "passphrase" not in migrated
        saved = config.read_bytes()
        assert b"PRIVATE KEY" not in saved and b"test phrase" not in saved
        blob = root / "ssh" / (migrated["key_ref"] + ".bin")
        with monkeypatch.context() as patch:
            patch.setattr(store, "_write", fail)
            with pytest.raises(KeyStorageError, match="保存失败"):
                await store.save({"passphrase": "changed"}, rename_from="web")
            with pytest.raises(KeyStorageError):
                await store.delete("web")
        assert config.read_bytes() == saved and store.get("web") == migrated
        assert list(blob.parent.glob("*.bin")) == [blob]
        assert (await store.load_private_key(migrated["key_ref"])).public_data == key.public_data

    async def test_unreadable_key_does_not_fall_back_to_password(
        self, store: SshConfigStore, tmp_path: Path, profile: dict, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        key = asyncssh.generate_private_key("ssh-ed25519").export_private_key().decode()
        legacy = {"connections": [{**profile, "private_key": key}]}
        (tmp_path / "connections.json").write_text(json.dumps(legacy), encoding="utf-8")
        entry = await store.save({"description": "edited"}, rename_from="web")
        assert entry["password"] == profile["password"]
        blob = tmp_path / "local-user" / "ssh" / (entry["key_ref"] + ".bin")
        blob.write_bytes(b"invalid")
        manager = SshConnectionManager(store)

        async def unexpected_probe(host: str, port: int) -> None:
            pytest.fail("unreadable local credentials must fail before opening a socket")

        monkeypatch.setattr("entities.ssh.manager._probe_tcp", unexpected_probe)
        with pytest.raises(KeyStorageError):
            await manager.connect("web", "direct")
        assert manager.list_statuses()[0]["status"] == "error"
        monkeypatch.setattr(tools, "get_ssh_manager", lambda: manager)
        result = json.loads(await tools.ssh_connect("web", "direct"))
        assert result["cause"] == "state" and not result["retryable"]
        updated = await manager.save_profile({"private_key": key}, update_name="web")
        assert updated["key_ref"] != entry["key_ref"] and not updated["password"] and not blob.exists()

    async def test_env_ref_preserved_raw(self, tmp_path) -> None:
        """密码中的 ${ENV_VAR} 引用须原样持久化，不展开。"""
        path = str(tmp_path / "connections.json")
        os.environ["SSH_TEST_PW"] = "expanded_value"
        try:
            s1 = SshConfigStore(path)
            await s1.save({
                "name": "env", "host": "h", "username": "u",
                "password": "${SSH_TEST_PW}",
            })
            # 重新加载验证文件中保留原始引用语法
            s2 = SshConfigStore(path)
            got = s2.get("env")
            assert got is not None
            assert got["password"] == "${SSH_TEST_PW}"
        finally:
            del os.environ["SSH_TEST_PW"]

    @pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits do not represent Windows ACLs")
    async def test_file_permission_600(self, tmp_path, profile: dict) -> None:
        path = str(tmp_path / "connections.json")
        s = SshConfigStore(path)
        await s.save(profile)
        mode = os.stat(path).st_mode & 0o777
        assert mode == 0o600

    async def test_reload_from_disk(self, tmp_path, profile: dict) -> None:
        path = str(tmp_path / "connections.json")
        s1 = SshConfigStore(path)
        await s1.save(profile)
        s2 = SshConfigStore(path)
        assert s2.get("web") is not None
        assert s2.get_default_name() == "web"
