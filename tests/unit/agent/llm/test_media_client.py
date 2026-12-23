"""MediaClient HTTP 错误提取（_check_resp）与 DashScope 图片协议单元测试。"""

from __future__ import annotations

import httpx
import pytest

from agent.llm.image_adapters import DashScopeImagesAdapter, ImageGenParams
from agent.llm.media_client import MediaClient


def _resp(status_code: int, body: object = None, text: str = "") -> httpx.Response:
    if body is not None:
        return httpx.Response(status_code, json=body)
    return httpx.Response(status_code, text=text)


class TestCheckResp:
    def test_success_noop(self) -> None:
        MediaClient._check_resp(_resp(200, {"ok": True}))
        MediaClient._check_resp(_resp(302))

    def test_minimax_v2_error_envelope(self) -> None:
        body = {"type": "error", "error": {"type": "authorized_error", "message": "missing api secret key (1004)"}}
        with pytest.raises(RuntimeError) as exc_info:
            MediaClient._check_resp(_resp(401, body))
        msg = str(exc_info.value)
        assert "HTTP 401" in msg
        assert "missing api secret key (1004)" in msg

    def test_minimax_v1_base_resp(self) -> None:
        body = {"base_resp": {"status_code": 1008, "status_msg": "余额不足"}}
        with pytest.raises(RuntimeError) as exc_info:
            MediaClient._check_resp(_resp(402, body))
        assert "HTTP 402" in str(exc_info.value)
        assert "[1008] 余额不足" in str(exc_info.value)

    def test_openai_style_error(self) -> None:
        body = {"error": {"message": "model not found", "type": "invalid_request_error"}}
        with pytest.raises(RuntimeError, match="model not found"):
            MediaClient._check_resp(_resp(400, body))

    def test_plain_message_field(self) -> None:
        with pytest.raises(RuntimeError, match="rate limited"):
            MediaClient._check_resp(_resp(429, {"message": "rate limited"}))

    def test_non_json_body_falls_back_to_text(self) -> None:
        with pytest.raises(RuntimeError, match="Bad Gateway"):
            MediaClient._check_resp(_resp(502, text="Bad Gateway"))


class TestDashScopeImageEdit:
    def test_edit_request_messages_with_image(self) -> None:
        adapter = DashScopeImagesAdapter()
        req = adapter.build_request(
            "https://example-workspace.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
            ImageGenParams(model="qwen-image-3.0-pro",
            prompt="把猫变成戴眼镜的样子",
            images=("https://oss.example/cat.png",),
            num_inference_steps=20,
            cfg=4.0),
        )
        assert req.url == (
            "https://example-workspace.cn-beijing.maas.aliyuncs.com"
            "/api/v1/services/aigc/multimodal-generation/generation"
        )
        payload = req.payload or {}
        content = payload["input"]["messages"][0]["content"]
        assert content == [
            {"image": "https://oss.example/cat.png"},
            {"text": "把猫变成戴眼镜的样子"},
        ]
        assert payload["parameters"] == {"n": 1}

    def test_edit_response_reuses_extract_urls(self) -> None:
        adapter = DashScopeImagesAdapter()
        # qwen-image 系列内容项只有 image 键（实测），wan 系列带 type 字段，两种都要解析
        qwen_style = {"output": {"choices": [{"message": {"content": [
            {"image": "https://oss.example/edited.png"},
        ]}}]}}
        assert adapter.extract_urls(qwen_style) == ["https://oss.example/edited.png"]
        wan_style = {"output": {"choices": [{"message": {"content": [
            {"type": "image", "image": "https://oss.example/edited2.png"},
        ]}}]}}
        assert adapter.extract_urls(wan_style) == ["https://oss.example/edited2.png"]


@pytest.mark.parametrize("body", [
    {}, [], {"results": []}, {"results": [{"index": 0, "relevance_score": 0.9}]},
    {"results": [{"index": 0, "relevance_score": 0.9}, {"index": 0, "relevance_score": 0.8}]},
    {"results": [{"relevance_score": 0.9}, {"index": 1, "relevance_score": 0.8}]},
    {"results": [{"index": -1, "relevance_score": 0.9}, {"index": 1, "relevance_score": 0.8}]},
    {"results": [{"index": 2, "relevance_score": 0.9}, {"index": 1, "relevance_score": 0.8}]},
    {"results": [{"index": True, "relevance_score": 0.9}, {"index": 1, "relevance_score": 0.8}]},
    {"results": [{"index": 0, "relevance_score": "high"}, {"index": 1, "relevance_score": 0.8}]},
    {"results": [{"index": 0, "relevance_score": True}, {"index": 1, "relevance_score": 0.8}]},
    {"results": [None, {"index": 1, "relevance_score": 0.8}]},
])
async def test_rerank_rejects_invalid_candidates(body: object, monkeypatch: pytest.MonkeyPatch) -> None:
    client = MediaClient("https://rerank.test", "")
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=body))
    monkeypatch.setattr(client, "_http_client", lambda: httpx.AsyncClient(transport=transport))
    with pytest.raises(ValueError, match="重排"):
        await client.rerank("证据", ["候选一", "候选二"], top_n=2)


async def test_rerank_keeps_valid_order_and_limits_output(monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    items = [{"index": 1, "relevance_score": 2.3}, {"index": 0, "relevance_score": -0.5}]
    sent: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"results": items})

    client = MediaClient("https://rerank.test", "")
    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(client, "_http_client", lambda: httpx.AsyncClient(transport=transport))
    assert await client.rerank("证据", ["候选一", "候选二"], top_n=1) == items[:1]
    assert json.loads(sent[0].content)["documents"] == ["候选一", "候选二"]
    assert await client.rerank("证据", []) == []
    assert len(sent) == 1


async def test_rerank_rejects_nonfinite_score(monkeypatch: pytest.MonkeyPatch) -> None:
    client = MediaClient("https://rerank.test", "")
    transport = httpx.MockTransport(lambda request: httpx.Response(
        200, content=b'{"results":[{"index":0,"relevance_score":NaN}]}',
    ))
    monkeypatch.setattr(client, "_http_client", lambda: httpx.AsyncClient(transport=transport))
    with pytest.raises(ValueError, match="有限数值"):
        await client.rerank("证据", ["候选一"])


async def test_image_uses_model_timeout_options_and_quantity(monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    from agent.llm.config import LLMClientConfig

    sent: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"data": [{"url": "https://cdn/a.png"}]})

    monkeypatch.setattr("agent.llm.media_client.async_network_client", lambda **kwargs: httpx.AsyncClient(
        transport=httpx.MockTransport(respond), timeout=kwargs["timeout"],
    ))
    client = MediaClient.from_config(LLMClientConfig(
        name="images", base_url="https://images.test/v1/responses", api_key="key", model="generic-image",
        media_protocol="openai", timeout=650, extra_body={"quality": "high", "output_format": "png"},
    ))
    await client.generate_image("draw", model="generic-image", n=3, options={"quality": "medium"})
    assert str(sent[0].url) == "https://images.test/v1/images/generations"
    assert sent[0].extensions["timeout"]["read"] == 650
    assert json.loads(sent[0].content) == {"model": "generic-image", "prompt": "draw", "n": 3,
                                         "size": "1024x1024", "quality": "medium", "output_format": "png"}


async def test_image_timeout_is_total_and_never_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from agent.llm.adapter_base import MediaOutcomeUnknown

    calls = 0

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        await asyncio.sleep(1)
        return httpx.Response(200, json={"data": []})

    client = MediaClient("https://images.test/v1", "", media_protocol="openai", timeout=0.01)
    monkeypatch.setattr(client, "_http_client", lambda timeout=None: httpx.AsyncClient(transport=httpx.MockTransport(respond)))
    with pytest.raises(MediaOutcomeUnknown):
        await client.generate_image("draw")
    assert calls == 1


async def test_dashscope_tts_downloads_expiring_audio_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    sent: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if request.url.host == "cdn.example":
            return httpx.Response(200, content=b"audio-bytes")
        return httpx.Response(200, json={
            "output": {"audio": {"url": "https://cdn.example/audio.mp3?sig=one-time"}},
        })

    client = MediaClient(
        "https://token-plan.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
        "token",
        media_protocol="dashscope",
        extra_body={"sample_rate": 22050},
    )
    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(
        client, "_http_client",
        lambda timeout=None: httpx.AsyncClient(transport=transport),
    )
    result = await client.text_to_speech(
        "你好", model="qwen-audio-3.0-tts-plus", voice="longanhuan_v3.6",
    )
    assert result == b"audio-bytes"
    assert sent[0].url.path.endswith("/SpeechSynthesizer")
    assert json.loads(sent[0].content)["input"]["sample_rate"] == 22050
    assert sent[1].url.host == "cdn.example"


async def test_streamed_pcm_aligns_samples_and_closes_upstream_on_interrupt(monkeypatch: pytest.MonkeyPatch) -> None:
    import json
    from collections.abc import AsyncIterator
    from contextlib import aclosing

    class Audio(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b"a"
            yield b"bc"
            yield b"def"
            pytest.fail("interrupted playback consumed more audio")

        async def aclose(self) -> None:
            self.closed = True

    upstream = Audio()

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/audio/speech" and request.headers["X-Account"] == "custom"
        assert json.loads(request.content) == {"model": "remote", "input": "hello", "voice": "alloy", "response_format": "pcm"}
        return httpx.Response(200, stream=upstream)

    client = MediaClient("https://example.org/v1", "test-key", extra_headers={"X-Account": "custom"})
    monkeypatch.setattr(client, "_http_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(respond)))
    async with aclosing(client.stream_speech_pcm("hello", model="remote")) as chunks:
        assert await anext(chunks) == (24000, b"ab")
        assert await anext(chunks) == (24000, b"cdef")
    assert upstream.closed


async def test_concurrent_media_files_use_distinct_names_and_do_not_overwrite(tmp_path, monkeypatch):
    import asyncio
    from pathlib import Path

    from agent.utils import media_files, workspace

    monkeypatch.setattr(workspace, "get_workspace_root", lambda: str(tmp_path))
    monkeypatch.setattr(media_files.time, "time_ns", lambda: 1000)
    source = "data:image/png;base64,YQ=="
    paths = await asyncio.gather(*(workspace.save_images([source]) for _ in range(6)))
    saved = {Path(group[0]) for group in paths}
    assert len(saved) == 6 and all(p.read_bytes() == b"a" for p in saved)
    audio = workspace.save_audio(b"first")
    other = MediaClient.save_audio_file(b"second", str(tmp_path / "uploads" / "audio"))
    assert Path(audio).read_bytes() == b"first" and Path(other).read_bytes() == b"second"


async def test_partial_image_save_keeps_successful_files_without_replaying(tmp_path, monkeypatch):
    from pathlib import Path

    from agent.utils import workspace
    from agent.vision.gen_tools import _save_results

    requests: list[str] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        if request.url.path == "/gone":
            return httpx.Response(410)
        return httpx.Response(200, content=b"file", headers={"content-type": "image/webp"})

    monkeypatch.setattr(workspace, "get_workspace_root", lambda: str(tmp_path))
    monkeypatch.setattr(workspace, "async_network_client",
                        lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(respond)))
    out = {"success": True, "image_results": ["https://cdn/gone", "data:image/png;base64,YQ==", "https://cdn/saved"]}
    await _save_results(out)
    assert requests == ["/gone", "/saved"] and "image_results" not in out
    assert out["outcome"] == "generated" and not out["retryable"] and not out["success"]
    assert out["failed_indices"] == [1]
    saved = [Path(path) for path in out["file_paths"]]
    assert [file.read_bytes() for file in saved] == [b"a", b"file"]
    assert saved[1].suffix == ".webp"


@pytest.mark.parametrize("stop", ["complete", "disconnect", "cancel"])
async def test_video_stream_is_published_atomically(tmp_path, monkeypatch, stop):
    import asyncio
    from collections.abc import AsyncIterator
    from pathlib import Path

    chunk = b"v" * (256 * 1024)

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield chunk
            assert not list(tmp_path.glob("*.mp4")) and list(tmp_path.glob("*.tmp"))
            if stop == "disconnect":
                raise httpx.ReadError("interrupted")
            if stop == "cancel":
                raise asyncio.CancelledError
            yield b"end"

    client = MediaClient("https://api.example/v1", "provider-key")

    def respond(request: httpx.Request) -> httpx.Response:
        assert "authorization" not in request.headers
        return httpx.Response(200, stream=Stream())

    monkeypatch.setattr(client, "_http_client", lambda timeout: httpx.AsyncClient(transport=httpx.MockTransport(respond)))
    save = client.download_and_save_video("https://cdn/file", str(tmp_path))
    if stop == "complete":
        assert Path(await save).read_bytes() == chunk + b"end"
        assert not list(tmp_path.glob("*.tmp"))
    else:
        with pytest.raises(httpx.ReadError if stop == "disconnect" else asyncio.CancelledError):
            await save
        assert not list(tmp_path.iterdir())
