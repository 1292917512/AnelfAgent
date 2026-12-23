"""音频上下文注入测试：说话人名单 + 声纹-实体关联可见性。"""

from __future__ import annotations

from agent.audio import matcher
from agent.audio.context import AudioStatusProvider
from agent.audio.store import get_audio_store


def vec(dim: int) -> list[float]:
    return [1.0 if i == dim else 0.0 for i in range(192)]


class TestAudioStatusProvider:
    async def test_latest_unread_segment_is_addressable_without_injecting_speech(self) -> None:
        import time

        store = get_audio_store()
        latest = await store.add_segment(transcript="不要直接注入文本", ts_ns=time.time_ns(), end_ms=1820,
                                         recording_path="/recording")
        older = await store.add_segment(transcript="迟到数据", ts_ns=time.time_ns() - 90_000_000_000)
        provider = AudioStatusProvider()
        snap = await provider.provide("test")
        assert snap and f"segment_id={latest}" in snap.content and "1820ms" in snap.content
        assert "不要直接注入文本" not in snap.content and "voice_listen" in snap.content
        assert await store.summary() is await store.summary()
        await store.mark_read([latest])
        snap = await provider.provide("test")
        assert snap and f"segment_id={older}" in snap.content
        assert "voice_listen" not in snap.content and "speaker_update" not in snap.content
        await store.mark_read([older])
        assert await provider.provide("test") is None

    async def test_bindings_visible_in_injection(self) -> None:
        store = get_audio_store()
        speaker = await matcher.enroll(store, "张三", vec(0), role="家人")
        await store.bind_entity(int(speaker["id"]), "user:webui:u1")
        snap = await AudioStatusProvider().provide("user_webui:u1")
        assert snap is not None
        assert "张三(家人)" in snap.content
        assert "[speaker_scope:user:webui:u1]" in snap.content
        assert snap.content.count("张三") == 1
        assert f"#{speaker['id']}" in snap.content
        assert "实体画像" in snap.content
