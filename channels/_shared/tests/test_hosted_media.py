from pathlib import Path
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, FastAPI

from channels._shared.hosted_media import mount_media, publish


async def test_published_copy_survives_source_change_and_path_expires(tmp_path, monkeypatch):
    import os
    import time

    monkeypatch.setattr("channels._shared.hosted_media.channel_data_dir", lambda _: str(tmp_path / "data"))
    file = tmp_path / "photo.jpg"
    file.write_bytes(b"original")
    url = await publish("line", "https://example.test", file)
    file.write_bytes(b"changed")
    router = APIRouter()
    mount_media(router, "line")
    app = FastAPI()
    app.include_router(router)
    remote = urlsplit(url).path
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(remote)
        assert response.content == b"original" and response.headers["content-type"] == "image/jpeg"
        assert (await client.get("/media/guess.jpg")).status_code == 404
        staged = tmp_path / "data" / "outgoing-media" / Path(remote).name
        old = time.time() - 86401
        os.utime(staged, (old, old))
        assert (await client.get(remote)).status_code == 404
