"""将受鉴权的频道附件流式保存到本地，仅在完整下载后公布路径。"""

import os
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from agent.channel.media import MAX_DOWNLOAD_SIZE, get_upload_dir
from agent.channel.utils.media import safe_filename


async def download(
    client: httpx.AsyncClient,
    url: str,
    *,
    channel: str,
    name: str,
    headers: dict[str, str] | None = None,
    auth: httpx.Auth | None = None,
    allow_public_redirect: bool = False,
    expected_size: int = 0,
) -> str:
    folder = Path(get_upload_dir()) / channel
    folder.mkdir(parents=True, exist_ok=True)
    async with client.stream("GET", url, headers=headers, auth=auth, follow_redirects=False) as response:
        if 300 <= response.status_code < 400:
            location = response.headers.get("Location", "")
            dest = urlsplit(location)
            if (
                allow_public_redirect
                and dest.scheme == "https"
                and dest.hostname
                and not dest.username
                and dest.hostname.endswith((".twilio.com", ".twiliocdn.com", ".amazonaws.com"))
            ):
                return await download(client, location, channel=channel, name=name, expected_size=expected_size)
            raise ValueError("附件下载返回了重定向")
        response.raise_for_status()
        if int(response.headers.get("Content-Length", "0")) > MAX_DOWNLOAD_SIZE:
            raise ValueError("入站附件超过下载上限")
        filename = safe_filename(name)
        fd, tmp = tempfile.mkstemp(dir=folder, suffix=".part")
        output = Path(tmp).with_name(Path(tmp).stem + "-" + filename)
        try:
            size = 0
            with os.fdopen(fd, "wb") as fp:
                async for chunk in response.aiter_bytes(64 * 1024):
                    size += len(chunk)
                    if size > MAX_DOWNLOAD_SIZE:
                        raise ValueError("入站附件超过下载上限")
                    fp.write(chunk)
            if expected_size and size != expected_size:
                raise ValueError("附件长度与原始消息不一致")
            os.replace(tmp, output)
        finally:
            Path(tmp).unlink(missing_ok=True)
        return str(output)
