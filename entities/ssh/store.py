"""SSH 连接配置持久化存储。

存储于实体目录 ``connections.json``（gitignored，由用户自行备份），
与实体设置文件 config.json 分离（后者由 Web 实体配置页读-改-写，避免互相踩踏）。

- 原子写（同目录临时文件 + os.replace），asyncio.Lock 保护并发
- 文件权限 0600（POSIX），含凭据不对外暴露
- 密码/私钥口令支持 ``${ENV_VAR}`` 引用，仅在使用时展开
- 导入私钥与口令交由本机用户的 SshKeyStore 加密，配置与缓存仅保留引用
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import asyncssh

from core.file_utils import atomic_binary_writer, file_write_lock

from .key_store import KeyStorageError, SshKeyStore

# 连接名规范：中英文/数字/下划线/连字符/点，1-32 字符
_NAME_RE = re.compile(r"^[\w\u4e00-\u9fa5.-]{1,32}$")
_MAX_PRIVATE_KEY_BYTES = 64 * 1024


class SshConfigStore:
    """SSH 连接配置的内存缓存 + 文件持久化。

    连接条目为 Dict[str, Any]，字段：name/host/port/username/password/
    key_path/key_ref/auto_connect/description/created_at/updated_at。仅外部路径可附带 passphrase。
    """

    def __init__(self, path: str = "", *, user_dir: Path | None = None) -> None:
        self._path = Path(path) if path else Path(__file__).with_name("connections.json")
        self._keys = SshKeyStore(user_dir)
        self._lock = asyncio.Lock()
        self._profiles: Dict[str, Dict[str, Any]] = {}
        self._default: str = ""
        self._loaded = False

    # ------------------------------------------------------------------
    # 加载 / 持久化
    # ------------------------------------------------------------------

    def _load_sync(self) -> None:
        """从文件加载配置（保留 ${ENV_VAR} 原始引用，不做展开）。"""
        try:
            with open(self._path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            data = {}
        except (OSError, ValueError):
            raise KeyStorageError("SSH 连接配置无法读取，请检查文件格式和访问权限") from None

        if not isinstance(data, dict) or not isinstance(data.get("connections", []), list):
            raise KeyStorageError("SSH 连接配置格式错误")
        profiles: Dict[str, Dict[str, Any]] = {}
        for item in data.get("connections", []):
            if not isinstance(item, dict) or not item.get("name") or str(item["name"]) in profiles:
                raise KeyStorageError("SSH 连接配置存在无效或重复的连接名")
            if not isinstance(item.get("key_ref", ""), str):
                raise KeyStorageError("SSH 私钥引用无效")
            profiles[str(item["name"])] = item
        default = str(data.get("default", "") or "")
        default = default if default in profiles else ""
        migrated: list[str] = []
        try:
            for profile in profiles.values():
                content = profile.pop("private_key", "")
                if not content:
                    continue
                passphrase = profile.pop("passphrase", "") or ""
                if not isinstance(content, str) or not isinstance(passphrase, str) or profile.get("key_ref"):
                    raise KeyStorageError("SSH 私钥配置无效")
                ref = self._keys.put(content, passphrase)
                migrated.append(ref)
                profile["key_ref"] = ref
            if migrated:
                self._write(profiles, default)
        except (OSError, ValueError, TypeError):
            for ref in migrated:
                self._keys.discard(ref)
            raise KeyStorageError("SSH 私钥迁移失败，已保留原配置，请检查本机存储权限") from None
        self._profiles, self._default = profiles, default
        self._loaded = True

    def _ensure_loaded(self) -> None:
        if not self._loaded:
            with file_write_lock(self._path):
                if not self._loaded:
                    self._load_sync()

    def _write(self, profiles: Dict[str, Dict[str, Any]], default: str) -> None:
        """原子写入配置文件（0600 权限）。"""
        payload = {
            "default": default,
            "connections": list(profiles.values()),
        }
        with atomic_binary_writer(self._path, mode=0o600) as stream:
            stream.write(json.dumps(payload, ensure_ascii=False, indent=2).encode())

    def _commit(self, profiles: Dict[str, Dict[str, Any]], default: str) -> None:
        """新密文先落盘，原子替换配置成功后再回收不再引用的旧密文。"""
        previous = {p["key_ref"] for p in self._profiles.values() if p.get("key_ref")}
        current = {p["key_ref"] for p in profiles.values() if p.get("key_ref")}
        try:
            self._write(profiles, default)
        except (OSError, ValueError, TypeError):
            for ref in current - previous:
                self._keys.discard(ref)
            raise KeyStorageError("SSH 连接配置保存失败，已保留原配置") from None
        self._profiles, self._default = profiles, default
        for ref in previous - current:
            self._keys.discard(ref)

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------

    def list_profiles(self) -> List[Dict[str, Any]]:
        """返回全部连接配置（按名称排序）。"""
        self._ensure_loaded()
        return [dict(p) for _, p in sorted(self._profiles.items())]

    def get(self, name: str) -> Optional[Dict[str, Any]]:
        """按名称获取单条连接配置，不存在返回 None。"""
        self._ensure_loaded()
        profile = self._profiles.get(name)
        return dict(profile) if profile else None

    def get_default_name(self) -> str:
        """返回默认连接名（未设置时回退第一个配置）。"""
        self._ensure_loaded()
        if self._default in self._profiles:
            return self._default
        return next(iter(sorted(self._profiles)), "")

    async def load_private_key(self, ref: str) -> asyncssh.SSHKey:
        """仅实际建连时解密并解析导入的私钥。"""
        return await asyncio.to_thread(self._keys.load, ref)

    # ------------------------------------------------------------------
    # 变更（锁内读-改-写 + 原子持久化）
    # ------------------------------------------------------------------

    @staticmethod
    def validate(profile: Dict[str, Any]) -> Optional[str]:
        """校验连接配置字段，返回错误信息（None 表示通过）。"""
        name = str(profile.get("name", "")).strip()
        if not name or not _NAME_RE.match(name):
            return "连接名须为 1-32 位中英文、数字、下划线、连字符或点"
        if not str(profile.get("host", "")).strip():
            return "主机地址不能为空"
        port_value = profile.get("port", 22)
        if port_value is None:
            port_value = 22
        try:
            port = int(port_value)
        except (TypeError, ValueError):
            return "端口须为整数"
        if not 1 <= port <= 65535:
            return "端口须在 1-65535 范围内"
        if not str(profile.get("username", "")).strip():
            return "用户名不能为空"
        key_path = str(profile.get("key_path") or "").strip()
        private_key = str(profile.get("private_key") or "")
        if len(private_key.encode("utf-8")) > _MAX_PRIVATE_KEY_BYTES:
            return "私钥不能超过 64 KiB"
        key_ref = profile.get("key_ref")
        if key_path and (private_key or key_ref):
            return "私钥路径和私钥内容只能提供一项"
        if "-----BEGIN " in key_path or "\n" in key_path or "\r" in key_path:
            return "私钥路径只能填写文件路径，请通过私钥内容导入密钥"
        if not (str(profile.get("password") or "").strip() or key_path or private_key or key_ref):
            return "密码与私钥至少提供一项"
        return None

    async def save(self, profile: Dict[str, Any], *, rename_from: str = "") -> Dict[str, Any]:
        """新增时拒绝同名连接，只有明确指定原连接名时才更新。

        Args:
            profile: 连接配置字段字典（name 为目标名称）。
            rename_from: 编辑时的原名称，即使名称不变也需传入。
        """
        async with self._lock:
            self._ensure_loaded()
            name = str(profile.get("name", rename_from)).strip()
            source_key = rename_from or name
            existing = self._profiles.get(source_key)
            if not rename_from and existing is not None:
                raise FileExistsError(f"连接名已存在: {name}")
            if existing is None and rename_from:
                raise ValueError(f"原连接不存在: {rename_from}")
            if rename_from and rename_from != name and name in self._profiles:
                raise ValueError(f"连接名已存在: {name}")
            profile = self._merge(existing or {}, profile)

            error = self.validate(profile)
            if error:
                raise ValueError(error)
            ref = str(profile.get("key_ref") or "")
            if ref and (not existing or existing.get("key_ref") != ref):
                raise ValueError("请通过私钥内容导入密钥")
            key_path = str(profile.get("key_path") or "").strip()
            now_ms = int(time.time() * 1000)
            entry: Dict[str, Any] = {
                "name": name,
                "host": str(profile.get("host", "")).strip(),
                "port": int(profile.get("port", 22) or 22),
                "username": str(profile.get("username", "")).strip(),
                "password": str(profile.get("password", "") or ""),
                "key_path": key_path,
                "description": str(profile.get("description", "") or "").strip(),
                "created_at": existing.get("created_at", now_ms) if existing else now_ms,
                "updated_at": now_ms,
            }
            entry["auto_connect"] = bool(
                existing and existing.get("auto_connect") is True
                and all(entry[k] == existing.get(k) for k in ("host", "port", "username"))
            )
            ref = await self._keys.prepare(ref, str(profile.get("private_key") or ""), profile.get("passphrase"))
            if ref:
                entry["key_ref"] = ref
            elif key_path:
                entry["passphrase"] = str(profile.get("passphrase") or "")
            profiles = self._profiles.copy()
            profiles.pop(source_key, None)
            profiles[name] = entry
            default = name if len(profiles) == 1 or self._default == source_key else self._default
            self._commit(profiles, default)
            return dict(entry)

    @staticmethod
    def _merge(existing: dict[str, Any], updates: dict[str, Any]) -> dict[str, Any]:
        """切换凭据时只保留所选方式，普通编辑不改动旧配置中的凭据。"""
        profile = {**existing, **updates}
        key_path = str(updates.get("key_path") or "").strip()
        if "private_key" in updates or key_path:
            profile.pop("key_ref", None)
        if updates.get("private_key") or key_path:
            profile["password"] = updates.get("password", "")
            profile["key_path"] = key_path
            if updates.get("private_key") or key_path != existing.get("key_path"):
                profile["passphrase"] = updates.get("passphrase", "")
        if updates.get("password") and (profile.get("private_key") or profile.get("key_path") or profile.get("key_ref")):
            raise ValueError("密码和私钥只能选择一种认证方式")
        return profile

    async def set_auto_connect(self, name: str, enabled: bool) -> None:
        """仅在启动连接意愿变化时落盘，保留连接配置、凭据和编辑时间。"""
        async with self._lock:
            self._ensure_loaded()
            profile = self._profiles.get(name)
            if profile is None or (profile.get("auto_connect") is True) == enabled:
                return
            updated = {**profile, "auto_connect": enabled}
            self._commit({**self._profiles, name: updated}, self._default)

    async def delete(self, name: str) -> bool:
        """删除连接配置，返回是否存在并删除成功。"""
        async with self._lock:
            self._ensure_loaded()
            if name not in self._profiles:
                return False
            profiles = self._profiles.copy()
            del profiles[name]
            default = min(profiles, default="") if self._default == name else self._default
            self._commit(profiles, default)
            return True

    async def set_default(self, name: str) -> None:
        """设置默认连接，连接不存在抛 ValueError。"""
        async with self._lock:
            self._ensure_loaded()
            if name not in self._profiles:
                raise ValueError(f"连接不存在: {name}")
            self._commit(self._profiles, name)


_store_instance: Optional[SshConfigStore] = None


def get_ssh_store() -> SshConfigStore:
    """获取 SshConfigStore 单例。"""
    global _store_instance
    if _store_instance is None:
        _store_instance = SshConfigStore()
    return _store_instance
