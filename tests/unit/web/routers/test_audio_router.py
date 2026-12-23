"""核心音频路由测试（/api/audio）：说话人 API / 实体绑定 / 识别 / 片段 / 统计。"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent.audio import matcher


@pytest.fixture
def funasr_cred(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """FunASR 地址写入隔离的凭据中心存储（不碰真凭据文件）。"""
    from core import provider_keys as pk

    monkeypatch.setattr(pk, "_path", lambda: str(tmp_path / "keys.json"))
    monkeypatch.setattr(pk, "_cache", None)

    def _set(value: str) -> None:
        pk.set_provider_key("funasr", "funasr_endpoint", value)

    return _set
from web.routers.audio import router as audio_router


def vec(dim: int) -> list[float]:
    return [1.0 if i == dim else 0.0 for i in range(192)]


@pytest.fixture
def client():
    """挂载核心音频路由（库走 conftest 隔离的核心库单例）。"""
    app = FastAPI()
    app.include_router(audio_router, prefix="/api")
    with TestClient(app) as test_client:
        yield test_client


class TestCaptureApi:
    headers = {"content-type": "application/octet-stream"}

    @pytest.mark.parametrize(("source", "keep", "allowed"), [
        ("shared", True, True), ("microphone", False, True), ("shared", True, False),
    ])
    async def test_capture_is_observation_and_only_retained_clips_can_be_replayed(
        self, client, tmp_path, monkeypatch, _isolate_audio_library, source, keep, allowed,
    ):
        import json
        import wave
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import AsyncMock

        from agent.audio import get_audio_registry, tools
        from agent.audio.context import AudioStatusProvider
        from core.audio_frames import encode_audio_frame
        from core.config import ConfigManager

        store = _isolate_audio_library
        ConfigManager.set("realtime_keep_recordings", allowed)
        monkeypatch.setattr("core.path.workspace_root", lambda: str(tmp_path))
        monkeypatch.setattr("agent.audio.listen.workspace_root", lambda: str(tmp_path))
        observed = []

        async def transcribe(path, *, source_time):
            with wave.open(path) as wav:
                assert (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) == (16000, 1, 2)
                observed.append((Path(path), wav.getnframes(), source_time))
            return [{"start_ms": 60, "end_ms": 245, "text": "会议材料", "vector": vec(1)}]

        provider = SimpleNamespace(name="offline", transcribe=transcribe)
        monkeypatch.setattr(get_audio_registry(), "resolve", AsyncMock(return_value=provider))
        pcm = encode_audio_frame(b"\x01\x02" * 960, 16000) * 4 + encode_audio_frame(b"\x03\x04" * 80, 16000)
        res = client.post("/api/audio/capture", params={"source": source, "started_ms": 1000, "keep": keep},
                          content=pcm, headers=self.headers)
        assert res.status_code == 200, res.text
        result = res.json()
        segment_id, = result["ids"]
        assert result["duration_ms"] == 245 and result["retained"] is (keep and allowed)
        assert not observed[0][0].exists() and observed[0][1:] == (3920, "1000")
        context = await AudioStatusProvider().provide("test")
        assert f"segment_id={segment_id}" in context.content and "会议材料" not in context.content
        assert ("voice_listen" in context.content) is result["retained"]
        inspected = json.loads(await tools.segment_context(segment_id))
        assert "观察素材" in inspected["source"] and inspected["segment"]["device_source"] == "browser_" + source
        assert inspected["segment"]["speaker_id"] is None
        assert inspected["segment"]["ts_ns"] == 1060 * 1_000_000
        assert inspected["segment"]["transcript"] == "会议材料"
        replay = json.loads(await tools.voice_listen(segment_id, apply=True))
        if result["retained"]:
            assert replay["fresh_text"] == "会议材料" and not replay["applied"]
            assert observed[-1][1:] == (2960, "1060")
            assert Path(replay["clip_path"]).is_file() and replay["speaker_fresh"] is None
            original = Path(inspected["segment"]["recording_path"])
            assert original.parent == Path(replay["clip_path"]).parent
            original.unlink()
            assert (json.loads(await tools.voice_listen(segment_id)))["cause"] == "state"
        else:
            assert replay["cause"] == "state" and len(observed) == 1
        assert (await store.stats())["speakers"] == 0
        assert len(await store.list_recording_paths()) == int(result["retained"])

    def test_bad_frames_and_silence_do_not_reach_provider(self, client, monkeypatch):
        from unittest.mock import AsyncMock

        from agent.audio import get_audio_service
        from core.audio_frames import encode_audio_frame
        from services.audio import MAX_CAPTURE_BYTES

        transcribe = AsyncMock()
        monkeypatch.setattr(get_audio_service(), "transcribe", transcribe)
        url = "/api/audio/capture?source=shared"
        silence = encode_audio_frame(bytes(1920), 16000) * 4
        wrong_rate = encode_audio_frame(bytes(1920), 24000) * 4
        for payload, status in [(silence[:100], 422), (wrong_rate, 422), (silence[:-1], 422),
                                (bytes(MAX_CAPTURE_BYTES + 1), 413), (bytes(6000), 422)]:
            assert client.post(url, headers=self.headers, content=payload).status_code == status
        assert client.post(url, content=silence).status_code == 415
        assert client.post("/api/audio/capture?source=user", headers=self.headers, content=silence).status_code == 422
        assert client.post(url, headers=self.headers, content=silence).json()["segments"] == 0
        transcribe.assert_not_called()

    @pytest.mark.parametrize("step", ["provider", "manifest"])
    async def test_capture_failure_has_no_recording_or_partial_transcript(
        self, client, tmp_path, monkeypatch, _isolate_audio_library, step,
    ):
        from unittest.mock import AsyncMock

        from agent.audio import get_audio_service
        from core.audio_frames import encode_audio_frame
        from core.config import ConfigManager

        ConfigManager.set("realtime_keep_recordings", True)
        monkeypatch.setattr("core.path.workspace_root", lambda: str(tmp_path))
        store = _isolate_audio_library
        failure = RuntimeError("private diagnostic text")
        transcribe = AsyncMock(return_value=[
            {"start_ms": 0, "end_ms": 85, "text": "第一条"}, {"start_ms": 85, "end_ms": 170, "text": "第二条"},
        ])
        if step == "provider":
            transcribe.side_effect = failure
        else:
            monkeypatch.setattr(store, "mark_recording", AsyncMock(side_effect=failure))
        monkeypatch.setattr(get_audio_service(), "transcribe", transcribe)
        response = client.post("/api/audio/capture?source=microphone&keep=true", headers=self.headers,
                               content=encode_audio_frame(b"\x01\x02" * 960, 16000) * 3)
        assert response.status_code == 500 and str(failure) not in response.text
        assert not list(tmp_path.rglob("*.wav"))
        assert not await store.list_recording_paths()
        assert (await store.list_segments())["total"] == 0


class TestSpeakerApi:
    async def test_crud_flow(self, client: TestClient) -> None:
        # 注册走 AI 工具同路径（matcher.enroll_samples；向量直传 HTTP 端点已裁撤）
        from agent.audio import get_audio_store
        store = get_audio_store()
        enrolled = await matcher.enroll_samples(
            store, "张三", [([1.0] + [0.0] * 191, 1000)], role="家人",
        )
        speaker = {"id": enrolled["speaker"]["id"]}

        # 列表 / 详情
        resp = client.get("/api/audio/speakers", params={"keyword": "张三"})
        assert resp.json()["total"] == 1
        resp = client.get(f"/api/audio/speakers/{speaker['id']}")
        assert resp.status_code == 200
        assert resp.json()["samples"][0]["dims"] == 192

        # 编辑（独立阈值）
        resp = client.patch(
            f"/api/audio/speakers/{speaker['id']}", json={"threshold": 0.8})
        assert resp.json()["speaker"]["threshold"] == 0.8

        # 删除
        resp = client.delete(f"/api/audio/speakers/{speaker['id']}")
        assert resp.status_code == 200
        assert client.get("/api/audio/speakers").json()["total"] == 0

    async def test_confirm_and_merge_api(self, client: TestClient, _isolate_audio_library) -> None:
        store = _isolate_audio_library
        target = await matcher.enroll(store, "张三", vec(0))
        tmp = (await matcher.identify(store, vec(5)))["speaker"]

        resp = client.post(
            f"/api/audio/speakers/{tmp['id']}/confirm", json={"name": "王五"})
        assert resp.status_code == 200
        assert resp.json()["speaker"]["status"] == "confirmed"

        resp = client.post("/api/audio/speakers/merge", json={
            "source_id": tmp["id"], "target_id": target["id"],
        })
        assert resp.status_code == 200
        assert resp.json()["samples_moved"] == 1

    def test_404_on_missing_speaker(self, client: TestClient) -> None:
        assert client.get("/api/audio/speakers/999").status_code == 404
        assert client.delete("/api/audio/speakers/999").status_code == 404


class TestEntityBindingApi:
    async def test_bind_and_reverse_lookup(self, client: TestClient, _isolate_audio_library) -> None:
        store = _isolate_audio_library
        speaker = await matcher.enroll(store, "张三", vec(0))

        resp = client.post(
            f"/api/audio/speakers/{speaker['id']}/bind",
            json={"entity_scope": "user:webui:u1"})
        assert resp.status_code == 200
        assert resp.json()["speaker"]["entity_scope"] == "user:webui:u1"

        resp = client.get("/api/audio/speakers/by-entity/user:webui:u1")
        assert resp.status_code == 200
        assert [s["id"] for s in resp.json()["speakers"]] == [speaker["id"]]

        # 非法 scope → 400；解绑 → 清空
        resp = client.post(
            f"/api/audio/speakers/{speaker['id']}/bind",
            json={"entity_scope": "bogus"})
        assert resp.status_code == 400
        resp = client.post(
            f"/api/audio/speakers/{speaker['id']}/bind", json={"entity_scope": ""})
        assert resp.json()["speaker"]["entity_scope"] == ""


class TestSegmentApi:
    async def test_query_and_reassign(self, client: TestClient, _isolate_audio_library) -> None:
        store = _isolate_audio_library
        s = await matcher.enroll(store, "张三", vec(0))
        seg_id = await store.add_segment(
            speaker_id=s["id"], transcript="今晚一起吃饭", ts_ns=1_785_988_800_000_000_000)

        resp = client.get("/api/audio/segments", params={"q": "吃饭"})
        assert resp.status_code == 200
        assert resp.json()["items"][0]["speaker_name"] == "张三"

        resp = client.get("/api/audio/segments", params={"speaker_id": s["id"]})
        assert resp.json()["total"] == 1

        resp = client.patch(
            f"/api/audio/segments/{seg_id}", json={"speaker_id": None})
        assert resp.status_code == 200
        assert resp.json()["segment"]["speaker_id"] is None

        resp = client.post("/api/audio/segments/mark-read",
                           json={"segment_ids": None, "read": True})
        assert resp.json() == {"marked": 1, "read": True}
        # 恢复未读（误标全部已读的撤销通道）
        resp = client.post("/api/audio/segments/mark-read",
                           json={"segment_ids": None, "read": False})
        assert resp.json() == {"marked": 1, "read": False}
        assert client.get("/api/audio/segments").json()["items"][0]["read"] is False

        # 按筛选批量清空（该片段已改派为未知归属，按说话人过滤不命中；
        # 无筛选清空全部）
        resp = client.request("DELETE", "/api/audio/segments",
                              params={"speaker_id": s["id"]})
        assert resp.status_code == 200
        assert resp.json()["deleted"] == 0
        resp = client.request("DELETE", "/api/audio/segments")
        assert resp.json()["deleted"] == 1
        assert client.get("/api/audio/segments").json()["total"] == 0

    async def test_stats(self, client: TestClient, _isolate_audio_library) -> None:
        await matcher.enroll(_isolate_audio_library, "张三", vec(0))
        resp = client.get("/api/audio/stats")
        assert resp.status_code == 200
        body = resp.json()
        assert body["speakers"] == 1
        assert body["match_threshold"] == 0.65
        # 声纹维度实测自库内最新样本（模型身份可观测）
        assert body["voiceprint_dims"] == 192


class TestRecordingsApi:
    async def test_list_and_delete(self, client: TestClient, _isolate_audio_library) -> None:
        store = _isolate_audio_library
        await store.mark_recording("/nas/a", kind="folder", started_ns=100)
        resp = client.get("/api/audio/recordings")
        assert resp.status_code == 200
        assert resp.json()["total"] == 1

        resp = client.delete("/api/audio/recordings", params={"path": "/nas/a"})
        assert resp.status_code == 200
        assert await store.get_recording("/nas/a") is None

        resp = client.delete("/api/audio/recordings", params={"path": "/nas/a"})
        assert resp.status_code == 404


class TestErrorMapping:
    def test_enroll_audio_503_without_asr(
            self, client: TestClient, monkeypatch: pytest.MonkeyPatch, funasr_cred) -> None:
        """无可用 ASR 提供者时音频注册返回 503（而非 422 参数语义）。"""
        # 钉死百炼组件凭据（宿主机可能装有 dashscope SDK 且可解析真实 Key）
        from entities.dashscope import sdk as dashscope_sdk
        monkeypatch.setattr(dashscope_sdk, "resolve_api_key", lambda: "")
        funasr_cred("")
        resp = client.post(
            "/api/audio/enroll/audio",
            files={"file": ("a.wav", b"fake", "audio/wav")},
            data={"name": "张三"},
        )
        assert resp.status_code == 503

    def test_identify_audio_503_without_asr(
            self, client: TestClient, monkeypatch: pytest.MonkeyPatch, funasr_cred) -> None:
        from entities.dashscope import sdk as dashscope_sdk
        monkeypatch.setattr(dashscope_sdk, "resolve_api_key", lambda: "")
        funasr_cred("")
        resp = client.post(
            "/api/audio/identify/audio",
            files={"file": ("a.wav", b"fake", "audio/wav")},
        )
        assert resp.status_code == 503


class TestVoicePresetApi:
    @pytest.fixture(autouse=True)
    def preset_env(self, tmp_path, monkeypatch: pytest.MonkeyPatch):
        """音色预设库与指派键隔离到临时域。"""
        from agent.tts import presets as tts_presets
        from core.config import ConfigManager

        monkeypatch.setattr(
            tts_presets, "_store_path", lambda: str(tmp_path / "voice_presets.json"))
        store: dict = {}
        monkeypatch.setattr(
            ConfigManager, "get", staticmethod(lambda k, d=None: store.get(k, d)))
        monkeypatch.setattr(
            ConfigManager, "set", staticmethod(lambda k, v: store.__setitem__(k, v)))
        monkeypatch.setattr(ConfigManager, "save", staticmethod(lambda: True))

    def test_crud_and_assign_flow(self, client: TestClient) -> None:
        resp = client.get("/api/audio/voice-presets")
        assert resp.status_code == 200
        assert resp.json()["presets"] == []

        resp = client.post("/api/audio/voice-presets", json={
            "name": "御姐", "voice_id": "female-yujie", "note": "沉稳",
        })
        assert resp.status_code == 200
        preset_id = resp.json()["id"]
        assert preset_id.startswith("vp_")

        resp = client.post("/api/audio/voice-presets/assign", json={
            "scene": "default", "preset_id": preset_id})
        assert resp.status_code == 200
        resp = client.get("/api/audio/voice-presets")
        assert resp.json()["assignments"]["default"] == preset_id

        # 被指派的预设拒绝删除；解除指派后可删
        resp = client.delete(f"/api/audio/voice-presets/{preset_id}")
        assert resp.status_code == 422
        client.post("/api/audio/voice-presets/assign",
                    json={"scene": "default", "preset_id": ""})
        resp = client.delete(f"/api/audio/voice-presets/{preset_id}")
        assert resp.status_code == 200

    def test_validation_422(self, client: TestClient) -> None:
        resp = client.post("/api/audio/voice-presets", json={
            "name": "x", "voice_id": "v",
            "reference_audio": "http://a/b.mp3", "reference_text": "t"})
        assert resp.status_code == 422
        resp = client.post("/api/audio/voice-presets/assign",
                           json={"scene": "night", "preset_id": ""})
        assert resp.status_code == 422


class TestSpeakerRefineApi:
    async def test_refine_flow(self, client: TestClient, _isolate_audio_library) -> None:
        from agent.audio import get_audio_store, matcher
        store = get_audio_store()
        enrolled = await matcher.enroll_samples(store, "张三", [(vec(4), 1000)])
        speaker_id = enrolled["speaker"]["id"]
        resp = client.post(f"/api/audio/speakers/{speaker_id}/refine")
        assert resp.status_code == 200
        assert resp.json()["samples"] == 1
        # 池未变：重建锚 ≈ 自动折叠锚（漂移 ~1）
        assert resp.json()["anchor_similarity"] == pytest.approx(1.0, abs=1e-3)

    async def test_refine_empty_pool_422(self, client: TestClient, _isolate_audio_library) -> None:
        speaker = await _isolate_audio_library.create_speaker(name="空池")
        resp = client.post(f"/api/audio/speakers/{speaker['id']}/refine")
        assert resp.status_code == 422
