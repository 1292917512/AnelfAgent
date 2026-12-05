from pathlib import Path

import nio
import pytest
from nio.exceptions import EncryptionError

from channels.matrix.config import MatrixConfig
from channels.matrix.crypto import MatrixCrypto


async def test_persistent_device_and_encrypted_attachment(tmp_path, monkeypatch):
    monkeypatch.setattr("channels.matrix.crypto.channel_data_dir", lambda _: str(tmp_path))
    cfg = MatrixConfig(homeserver="https://matrix.invalid", access_token="test")
    room = "!encrypted:server"
    crypto = MatrixCrypto(cfg, "@bot:server", "DEVICE")
    try:
        first = crypto.client.olm.account.identity_keys
        cipher, keys = await crypto.attachment(b"private text")
        assert b"private text" not in cipher
        file = Path(tmp_path) / "attachment"
        file.write_bytes(cipher)
        crypto.open_attachment(file, keys)
        assert file.read_bytes() == b"private text"
        file.write_bytes(cipher + b"bad")
        with pytest.raises(EncryptionError):
            crypto.open_attachment(file, keys)
        with pytest.raises(ValueError):
            await crypto.send(room, {"body": "sensitive"}, "txn", False)
        crypto.client.rooms[room] = nio.MatrixRoom(room, "@bot:server", encrypted=True)

        async def room_send(room_id, kind, body, tx_id, ignore_unverified_devices):
            assert room_id == room and tx_id == "txn" and not ignore_unverified_devices
            return nio.RoomSendResponse("$encrypted", room)

        monkeypatch.setattr(crypto.client, "room_send", room_send)
        assert await crypto.send(room, {"body": "sensitive"}, "txn", False) == "$encrypted"
    finally:
        await crypto.close()
    restored = MatrixCrypto(cfg, "@bot:server", "DEVICE")
    try:
        assert restored.client.olm.account.identity_keys == first
    finally:
        await restored.close()
