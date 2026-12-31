"""当前系统用户的 SSH 导入私钥。连接配置只持有随机引用。"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from uuid import uuid4

import asyncssh

from core.config import expand_env_refs
from core.file_utils import atomic_write_bytes
from core.local_secrets import LocalCipher
from core.log import log
from core.path import ConfigPaths


class KeyStorageError(OSError):
    """可安全展示的本机私钥存取错误。"""


def _parse(content: str, passphrase: str) -> asyncssh.SSHKey:
    """解析单个文本私钥，避免异常泄露原文。"""
    if not (
        content.startswith("-----BEGIN ") and content.rstrip().endswith("PRIVATE KEY-----")
        and content.count("-----BEGIN ") == content.count("-----END ") == 1
    ):
        raise ValueError("请提供一份完整的 OpenSSH 或 PEM 格式私钥，包含首尾标记")
    try:
        return asyncssh.import_private_key(content, expand_env_refs(passphrase) or None)
    except (ValueError, TypeError, OverflowError):
        raise ValueError("无法读取私钥，请检查私钥格式和私钥口令") from None


class SshKeyStore:
    """私钥与其原始口令一同加密，仅读取导入时生成的文件。"""

    def __init__(self, root: Path | None = None) -> None:
        user_dir = root or ConfigPaths.user_state_dir()
        self._directory = user_dir / "ssh"
        self._cipher = LocalCipher(user_dir / "keys" / "ssh.key")

    def _path(self, ref: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{32}", ref):
            raise KeyStorageError("SSH 私钥引用无效，请重新导入")
        return self._directory / f"{ref}.bin"

    def put(self, content: str, passphrase: str) -> str:
        """每次写入分配新引用，允许配置提交失败时单独回滚。"""
        ref = uuid4().hex
        try:
            payload = json.dumps([ref, content, passphrase], ensure_ascii=False).encode()
            encrypted = self._cipher.encrypt(payload)
            self._directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            atomic_write_bytes(self._path(ref), encrypted)
            if self._read(ref) != (content, passphrase):
                raise KeyStorageError("SSH 私钥写入校验失败")
        except (OSError, ValueError):
            self.discard(ref)
            raise KeyStorageError("无法加密保存 SSH 私钥，请检查当前系统用户及本机存储权限") from None
        return ref

    def _read(self, ref: str) -> tuple[str, str]:
        """解密并核对引用，丢失或损坏时要求重新导入。"""
        path = self._path(ref)
        try:
            payload = self._cipher.decrypt(path.read_bytes())
            saved = json.loads(payload)
            if not isinstance(saved, list) or len(saved) != 3:
                raise ValueError
            stored_ref, content, passphrase = saved
            if stored_ref != ref or not isinstance(content, str) or not isinstance(passphrase, str):
                raise ValueError
            return content, passphrase
        except (OSError, TypeError, ValueError):
            raise KeyStorageError("本机 SSH 私钥缺失或无法解密，请用原系统用户运行或重新导入私钥") from None

    async def prepare(self, ref: str, content: str, passphrase: str | None) -> str:
        """仅在导入或修改口令时校验私钥，普通配置更新复用原引用。"""
        if not content:
            if not ref or passphrase is None:
                return ref
            content, previous = await asyncio.to_thread(self._read, ref)
            if previous == passphrase:
                return ref
        content = content.lstrip().removeprefix("\ufeff").lstrip().replace("\r\n", "\n").replace("\r", "\n")
        await asyncio.to_thread(_parse, content, passphrase or "")
        return self.put(content, passphrase or "")

    def load(self, ref: str) -> asyncssh.SSHKey:
        """仅建连时按需读取，解析后的密钥不进入配置缓存。"""
        content, passphrase = self._read(ref)
        try:
            return _parse(content, passphrase)
        except ValueError as exc:
            raise KeyStorageError(str(exc)) from None

    def discard(self, ref: str) -> None:
        """清理已解除引用的密文，不影响已提交的连接配置。"""
        try:
            self._path(ref).unlink(missing_ok=True)
        except OSError:
            log("SSH 本机私钥密文清理失败，请检查存储权限", "WARNING", tag="SSH")
