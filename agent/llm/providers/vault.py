"""账号凭据独立于模型配置与工作区。跨进程写入使用同一把锁。"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any
from uuid import uuid4

from filelock import AsyncFileLock

from agent.llm.changes import models_changed

from . import ProviderError

if sys.platform == "win32":
    import ctypes

    class _Blob(ctypes.Structure):
        _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]

    def _dpapi(payload: bytes, *, decrypt: bool) -> bytes:
        """Windows 当前用户 DPAPI。禁用系统弹窗，不做明文降级。"""
        api = ctypes.windll.crypt32
        raw = ctypes.create_string_buffer(payload)
        src = _Blob(len(payload), ctypes.cast(raw, ctypes.c_void_p))
        out = _Blob()
        call = api.CryptUnprotectData if decrypt else api.CryptProtectData
        if not call(ctypes.byref(src), None, None, None, None, 1, ctypes.byref(out)):
            raise ProviderError("无法使用本机凭据，请检查 Windows 用户身份")
        try:
            return ctypes.string_at(out.data, out.size)
        finally:
            ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(out.data))


def vault_root() -> Path:
    return Path.home() / ".anelfagent" / "connections"


async def host_id() -> str:
    """同一台主机上的不同账号共享一个随机安装标识，不使用硬件信息。"""
    root = vault_root()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = root / "host.id"
    async with AsyncFileLock(str(path) + ".lock", timeout=30, mode=0o600):
        if path.exists():
            return path.read_text(encoding="ascii").strip()
        value = uuid4().urn
        path.write_text(value, encoding="ascii")
        return value


class Vault:
    def __init__(self, key: str) -> None:
        if not re.fullmatch("[a-f0-9]{32}", key):
            raise ProviderError("账号连接标识无效")
        self.key = key
        self.path = vault_root() / (key + ".bin")

    def lock(self) -> AsyncFileLock:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        return AsyncFileLock(str(self.path) + ".lock", timeout=30, mode=0o600)

    def read(self) -> dict[str, Any]:
        try:
            raw = self.path.read_bytes()
            if sys.platform == "win32":
                raw = _dpapi(raw, decrypt=True)
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError
            return data
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            raise ProviderError("无法读取本机账号凭据") from exc

    def save(self, data: dict[str, Any]) -> None:
        """持锁写入，刷新凭据与权限一起替换。"""
        raw = json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
        if sys.platform == "win32":
            raw = _dpapi(raw, decrypt=False)
        fd, name = tempfile.mkstemp(dir=self.path.parent)
        try:
            with os.fdopen(fd, "wb") as file:
                file.write(raw)
                file.flush()
                os.fsync(file.fileno())
            os.replace(name, self.path)
            models_changed()
        finally:
            Path(name).unlink(missing_ok=True)
