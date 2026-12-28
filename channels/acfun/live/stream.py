"""AcFun 直播采样。签名地址只交给网络层，FFmpeg 只读受限的 FLV 字节流。

模型看到：组件按需提供一帧 JPEG 或一段语音的转写，不暴露 CDN 地址和票据。
Token：采样本身无模型调用，未观察时不请求 CDN、不启动解码器。
缓存：不改动稳定前缀，画面与转写由上层放入动态结果。
"""

from __future__ import annotations

import asyncio
from contextlib import aclosing
from dataclasses import dataclass, field

import httpx

from agent.channel import AsyncNetworkTransport, ffmpeg_bin
from core.process import managed_process

SAMPLE_RATE = 16000
MAX_SECONDS = 10
_MAX_INPUT = 12 * 1024 * 1024
_MAX_JPEG = 3 * 1024 * 1024


class SampleError(RuntimeError):
    """已脱敏、可在房间诊断和工具结果中显示的采样故障。"""


class PlaybackExpired(SampleError):
    """CDN 已拒绝当前播放地址，需从同一房间重新取一次。"""


@dataclass(frozen=True, slots=True)
class Playback:
    """仅在频道内传递的已校验播放地址。"""

    url: httpx.URL = field(repr=False)


def select_playback(representations: object) -> Playback | None:
    """仅接受平台 HTTPS 直播 CDN，优先选择最低有效码率以减少短时观察流量。"""
    if not isinstance(representations, list):
        return None
    choices: list[tuple[int, Playback]] = []
    for item in representations:
        if not isinstance(item, dict) or not isinstance(raw := item.get("url"), str):
            continue
        try:
            url = httpx.URL(raw)
        except httpx.InvalidURL:
            continue
        if (url.scheme != "https" or not url.host.endswith(".pull.etoote.com")
                or url.userinfo or url.port is not None or url.fragment or not url.path.endswith(".flv")):
            continue
        rate = str(item.get("bitrate") or "")
        bitrate = int(rate) if rate.isascii() and rate.isdigit() and len(rate) <= 8 else 0
        choices.append((bitrate or 10**9, Playback(url)))
    return min(choices, key=lambda pair: pair[0])[1] if choices else None


async def _feed(response: httpx.Response, writer: asyncio.StreamWriter) -> None:
    """对输入施加背压，解码器提前结束时立即停止下载。"""
    remaining = _MAX_INPUT
    try:
        async for chunk in response.aiter_raw():
            writer.write(chunk[:remaining])
            await writer.drain()
            remaining -= len(chunk)
            if remaining <= 0:
                break
    except (BrokenPipeError, ConnectionResetError):
        return
    finally:
        writer.close()


async def _decode(response: httpx.Response, seconds: int) -> bytes:
    if seconds:
        # FLV 的毫秒时间戳在重采样后有舍入误差。以输出采样点数约束 PCM，再核对管道字节上限。
        samples = seconds * SAMPLE_RATE
        audio = f"aresample={SAMPLE_RATE},atrim=end_sample={samples},asetpts=N/SR/TB"
        args = ["-vn", "-map", "0:a:0", "-t", str(seconds), "-af", audio,
                "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "s16le"]
        limit = samples * 2
    else:
        args = ["-an", "-map", "0:v:0", "-frames:v", "1", "-vf", "scale=w='min(1280,iw)':h=-2",
                "-threads", "1", "-q:v", "4", "-c:v", "mjpeg", "-f", "image2pipe"]
        limit = _MAX_JPEG
    async with managed_process(
        ffmpeg_bin(), "-hide_banner", "-nostdin", "-loglevel", "error", "-protocol_whitelist", "pipe",
        "-analyzeduration", "300000", "-probesize", "131072", "-threads", "1", "-max_pixels", "16777216",
        "-f", "flv", "-i", "pipe:0", *args, "pipe:1",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    ) as proc:
        if proc.stdin is None or proc.stdout is None:
            raise SampleError("直播解码管道不可用")
        feed = asyncio.create_task(_feed(response, proc.stdin))
        try:
            try:
                result = await proc.stdout.readexactly(limit + 1)
            except asyncio.IncompleteReadError as exc:
                result = exc.partial
            if len(result) > limit:
                raise SampleError("直播采样超过大小限制")
            if not result or await proc.wait() != 0:
                raise SampleError("未能解码直播音轨" if seconds else "未能解码直播画面")
            return result
        finally:
            feed.cancel()
            await asyncio.gather(feed, return_exceptions=True)


async def sample(playback: Playback, *, seconds: int = 0) -> bytes:
    """截取一帧或短时音轨。禁用重定向，不发送账号凭据，不将签名写入客户端访问日志。"""
    if not 0 <= seconds <= MAX_SECONDS:
        raise ValueError("直播采样时长超出范围")
    request = httpx.Request("GET", playback.url, headers={"Referer": "https://live.acfun.cn/"})
    try:
        async with asyncio.timeout(8 + seconds), AsyncNetworkTransport() as transport:
            async with aclosing(await transport.handle_async_request(request)) as response:
                if response.status_code in (401, 403, 404, 410):
                    raise PlaybackExpired("直播播放地址已失效")
                if response.status_code != 200:
                    raise SampleError(f"直播 CDN 响应异常（HTTP {response.status_code}）")
                return await _decode(response, seconds)
    except TimeoutError:
        raise SampleError("直播采样超时") from None
    except OSError:
        raise SampleError("无法启动 FFmpeg，请检查安装和 audio_ffmpeg_bin 配置") from None
    except httpx.HTTPError:
        raise SampleError("直播 CDN 暂时不可达") from None
