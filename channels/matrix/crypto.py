"""由 matrix-nio 管理 Matrix 设备密钥、Megolm 会话和密文附件。"""

import asyncio
import hashlib
import hmac
import json
import os
import secrets
from pathlib import Path
from typing import Any

import nio
from nio.crypto.attachments import decrypt_attachment, encrypt_attachment
from nio.exceptions import EncryptionError
from nio.store import SqliteStore

from agent.channel import get_proxy_url
from channels._shared.state import channel_data_dir

from .config import MatrixConfig


def _store_key(root: Path) -> str:
    path = root / "store.key"
    try:
        fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600)
    except FileExistsError:
        key = path.read_text(encoding="ascii")
        if len(key) != 64:
            raise ValueError("Matrix 设备密钥文件损坏") from None
        return key
    with os.fdopen(fd, "w", encoding="ascii") as output:
        key = secrets.token_hex(32)
        output.write(key)
        output.flush()
        os.fsync(output.fileno())
    return key


class MatrixCrypto:
    def __init__(self, config: MatrixConfig, user: str, device: str) -> None:
        self.trusted = json.loads(config.trusted_devices or "{}")
        if not isinstance(self.trusted, dict) or not all(
            isinstance(devices, dict) and all(isinstance(v, str) for v in devices.values())
            for devices in self.trusted.values()
        ):
            raise ValueError("Matrix 设备指纹需要用户到设备的嵌套映射")
        key = hashlib.sha256((config.homeserver + "/" + user + "/" + device).encode()).hexdigest()
        root = Path(channel_data_dir("matrix")) / "devices" / key
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.client = nio.AsyncClient(
            config.homeserver,
            user,
            device,
            store_path=str(root),
            config=nio.AsyncClientConfig(
                store=SqliteStore,
                store_name="device.sqlite3",
                pickle_key=_store_key(root),
                max_limit_exceeded=2,
                max_timeouts=1,
                request_timeout=25,
            ),
            proxy=get_proxy_url(config.homeserver, config.proxy_mode) or None,
        )
        self.client.restore_login(user, device, config.access_token)
        if self.client.olm is None:
            raise RuntimeError("Matrix 加密设备初始化失败")

    async def close(self) -> None:
        try:
            await self.client.close()
        finally:
            if self.client.store:
                self.client.store.database.close()

    async def sync(self, data: dict[str, Any]) -> dict[str, dict[str, Any]]:
        response = nio.SyncResponse.from_dict(data)
        if not isinstance(response, nio.SyncResponse):
            raise ValueError("无效的 Matrix 同步响应")
        await self.client.receive_response(response)
        if self.client.should_upload_keys:
            self._check(await self.client.keys_upload())
        if self.client.should_query_keys:
            self._check(await self.client.keys_query())
        for user, devs in self.trusted.items():
            for device in self.client.device_store.active_user_devices(user):
                expected = devs.get(device.id)
                if expected and hmac.compare_digest(device.ed25519.encode(), expected.encode()):
                    self.client.verify_device(device)
        if self.client.should_claim_keys:
            self._check(await self.client.keys_claim(self.client.get_users_for_key_claiming()))
        for result in await self.client.send_to_device_messages():
            self._check(result)
        return {
            event.event_id: event.source
            for info in response.rooms.join.values()
            for event in info.timeline.events
            if getattr(event, "decrypted", False) and isinstance(event, nio.Event)
        }

    @staticmethod
    def _check(response: nio.Response) -> None:
        if isinstance(response, nio.ErrorResponse):
            raise RuntimeError("Matrix 设备密钥同步失败: " + str(response.status_code))

    def decrypt(self, room: str, raw: dict[str, Any]) -> dict[str, Any] | None:
        event = nio.MegolmEvent.from_dict(raw)
        if not isinstance(event, nio.MegolmEvent):
            return None
        event.room_id = room
        try:
            decoded = self.client.decrypt_event(event)
        except EncryptionError:
            return None
        return decoded.source if isinstance(decoded, nio.Event) else None

    async def send(self, room: str, data: dict[str, Any], txn: str, allow_unverified: bool) -> str:
        state = self.client.rooms.get(room)
        if not state or not state.encrypted:
            raise ValueError("设备尚未同步该加密房间")
        result = await self.client.room_send(
            room, "m.room.message", data, tx_id=txn, ignore_unverified_devices=allow_unverified
        )
        if not isinstance(result, nio.RoomSendResponse):
            raise ValueError("Matrix 未受理密文消息")
        return result.event_id

    @staticmethod
    async def attachment(plain: bytes) -> tuple[bytes, dict[str, Any]]:
        return await asyncio.to_thread(encrypt_attachment, plain)

    @staticmethod
    def open_attachment(path: Path, keys: dict[str, Any]) -> None:
        plain = decrypt_attachment(path.read_bytes(), keys["key"]["k"], keys["hashes"]["sha256"], keys["iv"])
        path.write_bytes(plain)
