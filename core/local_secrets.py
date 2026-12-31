"""当前用户的本机数据保护，提供系统绑定或用户私有文件密钥。"""

from __future__ import annotations

import ctypes
import os
import stat
import sys
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
from filelock import FileLock

from core.file_utils import atomic_write_bytes

_USE_DPAPI = sys.platform == "win32"


class _Blob(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]


def dpapi(payload: bytes, *, decrypt: bool) -> bytes:
    """使用当前用户的 DPAPI 保护或读取数据，禁止系统弹窗和明文降级。"""
    if sys.platform == "win32":
        api = ctypes.windll.crypt32
        raw = ctypes.create_string_buffer(payload)
        src = _Blob(len(payload), ctypes.cast(raw, ctypes.c_void_p))
        out = _Blob()
        call = api.CryptUnprotectData if decrypt else api.CryptProtectData
        if not call(ctypes.byref(src), None, None, None, None, 1, ctypes.byref(out)):
            raise OSError("无法使用当前 Windows 用户的数据保护服务")
        try:
            return ctypes.string_at(out.data, out.size)
        finally:
            ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(out.data))
    else:
        raise OSError("此平台不支持 Windows DPAPI")


class LocalCipher:
    """Windows 使用当前用户 DPAPI，其他平台使用独立的本机 Fernet 密钥。"""

    def __init__(self, key_path: Path) -> None:
        self._key_path = key_path

    def _fernet(self, *, create: bool) -> Fernet:
        path = self._key_path
        if create and not path.exists():
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with FileLock(str(path) + ".lock", timeout=5, mode=0o600):
                if not path.exists():
                    atomic_write_bytes(path, Fernet.generate_key())
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise PermissionError("本机密钥必须是普通文件")
        if sys.platform != "win32":
            if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise PermissionError("本机密钥须归当前用户所有且仅限本人访问")
        return Fernet(path.read_bytes())

    def encrypt(self, data: bytes) -> bytes:
        """写入时按需初始化本机密钥，系统加密失败时不降级。"""
        if _USE_DPAPI:
            return dpapi(data, decrypt=False)
        return self._fernet(create=True).encrypt(data)

    def decrypt(self, data: bytes) -> bytes:
        """读取时绝不自动生成缺失的密钥。"""
        if _USE_DPAPI:
            return dpapi(data, decrypt=True)
        try:
            return self._fernet(create=False).decrypt(data)
        except InvalidToken:
            raise ValueError("本机密钥不匹配或密文损坏") from None
