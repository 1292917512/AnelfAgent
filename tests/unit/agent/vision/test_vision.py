"""视觉核心层测试：源注册表 / 帧缓冲判变 / 监视循环 / AI 工具 / 上下文注入。"""

from __future__ import annotations

import asyncio
import base64
import json
import threading
import time
from pathlib import Path

import pytest

import agent.vision.buffer as buffer_mod
import agent.vision.framework as framework_mod
from agent.vision import (
    CapturedFrame,
    VisualSource,
    get_vision_buffer,
    get_vision_watcher,
)
from agent.vision.capture import grid_change_ratio, hamming
from core.context_provider import ProviderSnapshot
from tests.helpers.vision import small_frame


def _present(snapshot: ProviderSnapshot | None) -> None:
    assert snapshot and snapshot.on_presented
    snapshot.on_presented(frozenset(range(len(snapshot.media))))


class FakeSource(VisualSource):
    key = "fake"
    display_name = "假源"
    description = "测试用轮询源"
    poll_interval = 1.0
    can_capture = True

    def __init__(self) -> None:
        self.frames = 0

    async def capture(self):
        self.frames += 1
        return CapturedFrame(
            path=f"/tmp/fake_{self.frames}.jpg", width=100, height=80,
            captured_at=time.time())


class PushOnlySource(VisualSource):
    key = "push_only"
    display_name = "推送源"
    poll_interval = 0.0
    can_capture = False


@pytest.fixture(autouse=True)
def clean_registry():
    """视觉源注册表与缓冲/监视单例隔离。"""
    saved = dict(framework_mod._SOURCES)
    framework_mod._SOURCES.clear()
    get_vision_buffer().reset()
    yield
    framework_mod._SOURCES.clear()
    framework_mod._SOURCES.update(saved)
    get_vision_buffer().reset()
    from core.config import ConfigManager
    ConfigManager.set("vision_disabled_sources", "")


@pytest.fixture
def fake_hash(monkeypatch: pytest.MonkeyPatch):
    """哈希打桩：按文件名尾号产出可控网格（判变路径确定性测试）。"""
    def _fake(path: str, grid: int = 4) -> list[int]:
        try:
            n = int(path.rsplit("_", 1)[1].split(".")[0])
        except (IndexError, ValueError):
            n = 0
        # 奇偶交替全 0/全 1：帧号变化即产生远超阈值的内容级变化
        return [0xFFFFFFFFFFFFFFFF if n % 2 else 0] * (grid * grid)
    monkeypatch.setattr(buffer_mod, "grid_dhash", _fake)
    return _fake


async def test_unchanged_pixels_on_a_different_monitor_need_a_new_target(fake_hash):
    from agent.vision.context import VisionProvider

    provider = VisionProvider()
    buffer = get_vision_buffer()
    monitors = [{"left": x, "top": 0, "width": 320, "height": 200} for x in (0, 0, 320)]
    for monitor in (1, 2):
        frame = CapturedFrame("same.jpg", 640, 400, time.time(), monitor, monitors)
        captured, changed = await buffer.ingest_capture("screen", frame)
        snap = await provider.provide("test")
        assert changed and snap and snap.media
        assert f"frame_ref={captured.frame_ref}" in snap.content and "640x400" in snap.content
        _present(snap)
        again = await provider.provide("test")
        assert again and not again.media
    await buffer.ingest("external.jpg", "camera")
    snap = await provider.provide("other")
    assert snap and snap.content.count("frame_ref=") == 1


class TestFramework:
    def test_register_and_lookup(self) -> None:
        src = FakeSource()
        framework_mod.register_source(src)
        assert framework_mod.get_source("fake") is src
        assert src in framework_mod.all_sources()
        assert src in framework_mod.pollable_sources()

    def test_push_only_not_pollable(self) -> None:
        framework_mod.register_source(PushOnlySource())
        assert framework_mod.pollable_sources() == []

    def test_register_same_key_overwrites(self) -> None:
        a, b = FakeSource(), FakeSource()
        framework_mod.register_source(a)
        framework_mod.register_source(b)
        assert framework_mod.get_source("fake") is b

    def test_missing_key_rejected(self) -> None:
        with pytest.raises(ValueError):
            framework_mod.register_source(VisualSource())


class TestBuffer:
    async def test_first_frame_is_change(self, fake_hash) -> None:
        _frame, changed = await get_vision_buffer().ingest("/tmp/fake_1.jpg", "fake")
        assert changed is True
        assert get_vision_buffer().latest is not None

    async def test_identical_frame_not_change(self, fake_hash) -> None:
        buffer = get_vision_buffer()
        await buffer.ingest("/tmp/fake_1.jpg", "fake")
        _f, changed = await buffer.ingest("/tmp/fake_1.jpg", "fake")
        assert changed is False

    async def test_changed_cells_update_latest(self, fake_hash) -> None:
        buffer = get_vision_buffer()
        await buffer.ingest("/tmp/fake_1.jpg", "fake")
        _f, changed = await buffer.ingest("/tmp/fake_2.jpg", "fake")
        assert changed is True
        assert buffer.latest is not None and buffer.latest.path.endswith("_2.jpg")

    async def test_sources_tracked_independently(self, fake_hash) -> None:
        buffer = get_vision_buffer()
        now = time.time()
        await buffer.ingest("/tmp/fake_1.jpg", "a", captured_at=now, received_at=now)
        second, changed = await buffer.ingest("/tmp/fake_1.jpg", "b", captured_at=now, received_at=now)
        assert changed is True  # b 源首帧恒为变化
        assert set(buffer.latest_by_source) == {"a", "b"}
        assert buffer.latest is second

    @pytest.mark.parametrize("same_capture_time", [False, True])
    async def test_late_hash_completion_and_old_push_preserve_current_frame(self, fake_hash, monkeypatch, same_capture_time):
        from agent.vision.context import VisionProvider
        from agent.vision.tools import vision_look
        from services.vision import VisionServiceFacade

        ready, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        def hash_frame(path):
            if path == "late_2.jpg":
                loop.call_soon_threadsafe(ready.set)
                assert release.wait(3)
            return fake_hash(path)

        monkeypatch.setattr(buffer_mod, "grid_dhash", hash_frame)
        framework_mod.register_source(PushOnlySource())
        source = PushOnlySource.key
        now = time.time()
        buffer = get_vision_buffer()
        old_capture = now - (2 if same_capture_time else 12)
        old = asyncio.create_task(buffer.ingest("late_2.jpg", source, captured_at=old_capture, received_at=now))
        try:
            await asyncio.wait_for(ready.wait(), 3)
            current, _ = await buffer.ingest("new_1.jpg", source, captured_at=now - 2, received_at=now)
        finally:
            release.set()
        assert not (await old)[1]
        assert not (await buffer.ingest("older_4.jpg", source, captured_at=now - 13))[1]
        await buffer.ingest("other_4.jpg", "other", captured_at=now - 11)
        assert buffer.latest is current and buffer.sources[source].latest is current
        assert [f.path for f in buffer.sources[source].recent] == ["older_4.jpg", "late_2.jpg", "new_1.jpg"]
        assert json.loads(await vision_look(source))["images"] == ["new_1.jpg"]
        assert VisionServiceFacade().status()["latest"]["path"] == "new_1.jpg"
        snapshot = await VisionProvider().provide("scope")
        assert snapshot and "new_1.jpg" in snapshot.content and "late_2.jpg" not in snapshot.content


class TestHashMath:
    def test_hamming(self) -> None:
        assert hamming(0b1010, 0b0110) == 2

    def test_ratio_mismatch_is_full_change(self) -> None:
        assert grid_change_ratio([1], [1, 2], cell_threshold=3) == 1.0

    def test_ratio_counts_changed_cells(self) -> None:
        old = [0, 0, 0, 0]
        new = [0b1111, 0, 0, 0]
        assert grid_change_ratio(old, new, cell_threshold=3) == 0.25


class TestWatcher:
    async def test_start_status_stop(self, fake_hash) -> None:
        framework_mod.register_source(FakeSource())
        watcher = get_vision_watcher()
        assert await watcher.start("fake") is None
        assert watcher.watching("fake")
        assert "fake" in watcher.watching_sources()
        await watcher.stop("fake")
        assert not watcher.watching("fake")

    async def test_start_unknown_source_errors(self) -> None:
        watcher = get_vision_watcher()
        error = await watcher.start("不存在")
        assert error and "不存在" in error

    async def test_push_only_source_rejected(self) -> None:
        framework_mod.register_source(PushOnlySource())
        watcher = get_vision_watcher()
        error = await watcher.start("push_only")
        assert error and "不支持轮询" in error


class TestTools:
    async def test_vision_look_captures_frame(self, fake_hash) -> None:
        import agent.vision.tools as tools_mod
        framework_mod.register_source(FakeSource())
        raw = await tools_mod.vision_look("fake")
        body = json.loads(raw)
        assert body["_multimodal"] is True
        assert body["images"][0].endswith("_1.jpg")

    async def test_vision_look_unknown_source(self) -> None:
        import agent.vision.tools as tools_mod
        raw = await tools_mod.vision_look("不存在")
        body = json.loads(raw)
        assert body["cause"] == "not_found"

    async def test_vision_look_push_only_reads_buffer(self, fake_hash) -> None:
        import agent.vision.tools as tools_mod
        framework_mod.register_source(PushOnlySource())
        await get_vision_buffer().ingest("/tmp/fake_9.jpg", "push_only")
        raw = await tools_mod.vision_look("push_only")
        body = json.loads(raw)
        assert body["path"].endswith("_9.jpg")

    async def test_vision_watch_and_sources(self, fake_hash) -> None:
        import agent.vision.tools as tools_mod
        framework_mod.register_source(FakeSource())
        raw = await tools_mod.vision_watch("start", "fake")
        assert json.loads(raw)["success"] is True
        raw = tools_mod.vision_sources()
        body = json.loads(raw)
        entry = next(s for s in body["sources"] if s["key"] == "fake")
        assert entry["watching"] is True
        raw = await tools_mod.vision_watch("stop", "fake")
        assert json.loads(raw)["success"] is True


async def _assert_stream_files(directory: Path, expected: set[Path]) -> None:
    """解码线程可能稍后释放临时引用。只等待多余文件消失，应保留的文件缺失时立即失败。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 3
    while (present := set(directory.iterdir())) > expected and loop.time() < deadline:
        await asyncio.sleep(0.01)
    assert present == expected


class TestComponentInput:
    async def test_live_ring_releases_unseen_files_but_keeps_preview_tools_and_context(self, tmp_path, monkeypatch):
        from agent.channel import open_vision_stream, vision_look
        from agent.vision.context import VisionProvider
        from core.path import ConfigPaths
        from services.vision import VisionServiceFacade

        monkeypatch.setattr(ConfigPaths, "UPLOAD_DIR", tmp_path)
        stream = open_vision_stream("room", mime_type="image/png")

        async def push(color: str) -> Path:
            receipt = await stream.push(base64.b64decode(small_frame("PNG", color)))
            assert receipt
            return Path(receipt["path"])

        first = await push("blue")
        assert await push("blue") == first
        preview = VisionServiceFacade().preview_file(stream.key)
        assert preview and Path(preview) == first
        by_tool = await push("red")
        assert json.loads(await vision_look(stream.key))["images"] == [str(by_tool)]
        by_context = await push("green")
        provider = VisionProvider()
        _present(await provider.provide("scope"))
        omitted = await push("orange")
        assert (await provider.provide("scope")).media[0].data == str(omitted)
        recent = [await push("black" if i % 2 else "white") for i in range(20)]
        directory = tmp_path / "vision"
        await _assert_stream_files(directory, {first, by_tool, by_context, *recent[-5:]})
        stream.close()
        await _assert_stream_files(directory, {first, by_tool, by_context})
        del preview
        await _assert_stream_files(directory, {by_tool, by_context})

    async def test_live_frame_is_held_during_background_use(self, tmp_path, monkeypatch):
        from agent.channel import open_vision_stream
        from agent.vision.face import worker
        from core.config import ConfigManager
        from core.path import ConfigPaths

        monkeypatch.setattr(ConfigPaths, "UPLOAD_DIR", tmp_path)
        processor = worker.FaceIngestWorker()
        monkeypatch.setattr(worker, "_worker", processor)
        ConfigManager.set("face_watch_enabled", True)
        stream = open_vision_stream("room")
        receipt = await stream.push(base64.b64decode(small_frame("JPEG")))
        stream.close()
        await asyncio.sleep(0)
        assert Path(receipt["path"]).exists()
        await processor.close()
        await _assert_stream_files(tmp_path / "vision", set())

    async def test_config_reload_revokes_a_frame_still_being_hashed(self, monkeypatch):
        from agent.channel import vision_look
        from core.config import ConfigManager

        started, release = threading.Event(), threading.Event()

        def slow_hash(_path: str) -> list[int]:
            started.set()
            assert release.wait(5)
            return [0] * 16

        framework_mod.bind_source_config()
        framework_mod.register_source(FakeSource())
        monkeypatch.setattr(buffer_mod, "grid_dhash", slow_hash)
        pending = asyncio.create_task(vision_look("fake"))
        try:
            assert await asyncio.to_thread(started.wait, 3)
            ConfigManager.set_persisted({"vision_disabled_sources": "fake"})
            ConfigManager.set_persisted({"vision_disabled_sources": ""})
        finally:
            release.set()
        assert json.loads(await pending)["cause"] == "state"
        assert "fake" not in get_vision_buffer().sources
        assert json.loads(await vision_look("fake"))["image_size"] == [100, 80]

    async def test_stream_catalog_and_frame_lifetime(self, tmp_path, monkeypatch):
        from agent import channel
        from agent.vision.context import VisionProvider
        from agent.vision.tools import vision_sources
        from core.path import ConfigPaths
        from entities import _sdk
        from services.vision import VisionServiceFacade

        monkeypatch.setattr(ConfigPaths, "UPLOAD_DIR", tmp_path)
        assert channel.open_vision_stream is _sdk.open_vision_stream
        portal = VisionServiceFacade()
        stream = channel.open_vision_stream("live", display_name="测试直播")
        picture = base64.b64decode(small_frame("JPEG"))
        assert json.loads(await _sdk.vision_look(stream.key))["cause"] == "state"
        with pytest.raises(ValueError):
            await stream.push(b"invalid")
        first = await stream.push(picture)
        assert first and first["changed"] and first["source"] == stream.key
        assert portal.sources()["sources"] == json.loads(vision_sources())["sources"]
        assert portal.latest_frame(stream.key) == first["path"]
        provider = VisionProvider()
        snap = await provider.provide("scope")
        assert snap and stream.key in snap.content and len(snap.media) == 1
        _present(snap)
        again = await stream.push(picture)
        assert again and not again["changed"] and again["path"] == first["path"]
        assert not (await provider.provide("scope")).media
        view = json.loads(await channel.vision_look(stream.key))
        assert view["images"] == [first["path"]] and "frame_ref" not in view
        await portal.watch("disable", stream.key)
        assert not stream.enabled and await stream.push(picture) is None
        assert portal.latest_frame(stream.key) is None
        await portal.watch("enable", stream.key)
        assert stream.enabled and (await stream.push(picture))["changed"]
        stream.close()
        assert not stream.enabled and await provider.provide("scope") is None

    async def test_read_callback_is_lazy_and_watcher_stops_on_replacement(self, tmp_path, monkeypatch):
        from unittest.mock import AsyncMock

        from agent.channel import open_vision_stream, vision_look
        from core.path import ConfigPaths

        monkeypatch.setattr(ConfigPaths, "UPLOAD_DIR", tmp_path)
        read = AsyncMock(return_value=base64.b64decode(small_frame("WEBP")))
        stream = open_vision_stream("live", mime_type="image/webp", read=read)
        read.assert_not_awaited()
        assert not stream.watching and stream.revision is None
        result = json.loads(await vision_look(stream.key))
        assert result["_multimodal"] and result["images"][0].endswith(".webp")
        revision = stream.revision
        assert revision is not None
        read.assert_awaited_once()
        watcher = get_vision_watcher()
        assert await watcher.start(stream.key) is None
        async with asyncio.timeout(3):
            while watcher.source_status(stream.key)["capture_count"] == 0:
                await asyncio.sleep(0.01)
        assert stream.watching and stream.revision == revision
        current = open_vision_stream("live")
        stream.close()
        assert not watcher.watching(stream.key) and not stream.enabled and current.enabled
        assert not stream.watching and stream.revision is None and current.revision is None
        assert current.key not in get_vision_buffer().sources

    async def test_observations_share_one_reader_and_disable_drains_it(self):
        from agent.channel import open_vision_stream
        from agent.vision.control import change_source_state

        started, cleaned = asyncio.Event(), asyncio.Event()
        calls = 0

        async def read() -> bytes | None:
            nonlocal calls
            calls += 1
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)
                cleaned.set()
            return None

        stream = open_vision_stream("camera", read=read)
        watcher = get_vision_watcher()
        async with asyncio.timeout(3):
            assert await watcher.start(stream.key) is None
            await started.wait()
            queued = asyncio.create_task(stream.capture())
            await asyncio.sleep(0)
            assert calls == 1
            await change_source_state(stream.key, False)
            assert cleaned.is_set()
            await change_source_state(stream.key, True)
            assert await queued is None and calls == 1
        assert stream.enabled and not watcher.watching(stream.key)

    @pytest.mark.parametrize("replace", [True, False])
    async def test_queued_frame_cannot_resurrect_a_replaced_or_disabled_source(self, replace, tmp_path, monkeypatch):
        from agent.channel import open_vision_stream
        from core.path import ConfigPaths

        monkeypatch.setattr(ConfigPaths, "UPLOAD_DIR", tmp_path)
        started, release = asyncio.Event(), asyncio.Event()
        prepare = framework_mod.prepare_image

        async def blocked(*args):
            started.set()
            await release.wait()
            return await prepare(*args)

        monkeypatch.setattr(framework_mod, "prepare_image", blocked)
        picture = base64.b64decode(small_frame("JPEG"))
        old = open_vision_stream("room")
        pending = asyncio.create_task(old.push(picture))
        await asyncio.wait_for(started.wait(), 3)
        assert await old.push(picture) is None
        if replace:
            open_vision_stream("room")
        else:
            framework_mod.set_enabled(old.key, False)
            framework_mod.set_enabled(old.key, True)
        release.set()
        assert await pending is None
        assert old.key not in get_vision_buffer().sources


class TestContextProvider:
    async def test_parallel_scopes_and_new_requests_each_receive_frames(self, fake_hash):
        import asyncio

        from agent.vision.context import VisionProvider
        from core.tool_context import tool_request

        await get_vision_buffer().ingest("/tmp/fake_1.jpg", "fake")
        provider = VisionProvider()

        async def observe(scope):
            with tool_request(scope):
                first = await provider.provide(scope)
                _present(first)
                again = await provider.provide(scope)
                assert first and len(first.media) == 1
                assert "[media_type:image][media_path:/tmp/fake_1.jpg]" in first.content
                assert again and not again.media

        await asyncio.gather(observe("user_qq:1"), observe("user_webui:1"))
        await observe("user_qq:1")

    async def test_disabled_newest_does_not_hide_enabled_frame(self, fake_hash):
        from agent.vision.context import VisionProvider
        from services.vision import VisionServiceFacade
        await get_vision_buffer().ingest("/tmp/fake_1.jpg", "active")
        await get_vision_buffer().ingest("/tmp/fake_2.jpg", "disabled")
        framework_mod.set_enabled("disabled", False)
        snapshot = await VisionProvider().provide("scope")
        assert snapshot and len(snapshot.media) == 1
        assert "fake_1.jpg" in snapshot.content and "fake_2.jpg" not in snapshot.content
        status = VisionServiceFacade().status()
        assert set(status["frames"]) == {"active"}
        assert status["latest"]["source"] == "active"

    async def test_static_receiving_source_remains_active(self, fake_hash, monkeypatch):
        from agent.vision.context import VisionProvider
        from services.vision import VisionServiceFacade

        now = 2000.0
        monkeypatch.setattr(time, "time", lambda: now)
        buffer = get_vision_buffer()
        provider = VisionProvider()
        await buffer.ingest("first_1.jpg", "static", captured_at=now - 701)
        first = await provider.provide("scope")
        assert first and first.media
        _present(first)
        await buffer.ingest("fresh_3.jpg", "static", captured_at=now - 2)
        snapshot = await provider.provide("scope")
        assert snapshot and not snapshot.media
        assert "画面捕获于 2 秒前" in snapshot.content and "最近画面变化于 701 秒前" in snapshot.content
        fresh = await provider.provide("other_scope")
        assert fresh and fresh.media and "fresh_3.jpg" in fresh.content
        state = VisionServiceFacade().status()
        assert state["latest"]["captured_at"] == now - 2
        assert state["latest"]["last_received_at"] == now and state["last_change_at"] == now - 701
        now += 601
        assert await provider.provide("scope") is None

    @pytest.mark.parametrize("first_capture", [10, 11])
    async def test_simultaneous_external_pushes_keep_distinct_files(self, tmp_path, monkeypatch, first_capture):
        from core.path import ConfigPaths
        monkeypatch.setattr(ConfigPaths, "UPLOAD_DIR", tmp_path)
        monkeypatch.setattr(time, "time", lambda: 2000.0)
        ready, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        write_bytes = Path.write_bytes
        blue, red = small_frame(), small_frame(color="red")
        originals = [base64.b64decode(f) for f in (blue, red)]

        def write_first_late(path: Path, data: bytes) -> int:
            if data == originals[0]:
                loop.call_soon_threadsafe(ready.set)
                assert release.wait(5)
            return write_bytes(path, data)

        monkeypatch.setattr(Path, "write_bytes", write_first_late)
        first = asyncio.create_task(framework_mod.push_external_frame("cam", blue, captured_at=first_capture))
        try:
            await asyncio.wait_for(ready.wait(), 5)
            second = await framework_mod.push_external_frame("cam", red, captured_at=11)
        finally:
            release.set()
        earlier = await first
        assert [Path(f["path"]).read_bytes() for f in (earlier, second)] == originals
        assert get_vision_buffer().sources["external:cam"].latest.path == second["path"]

    async def test_external_push_has_dimensions_and_is_readable_from_both_catalogs(self, tmp_path, monkeypatch):
        from agent.vision import tools
        from core.path import ConfigPaths
        from services.vision import VisionServiceFacade

        monkeypatch.setattr(ConfigPaths, "UPLOAD_DIR", tmp_path)
        initial = await framework_mod.push_external_frame("会议室", small_frame())
        again = await framework_mod.push_external_frame("会议室", small_frame())
        assert initial["changed"] and not again["changed"] and again["path"] == initial["path"]
        assert len(list((tmp_path / "vision").iterdir())) == 1
        for catalog in (VisionServiceFacade().sources(), json.loads(tools.vision_sources())):
            assert catalog["sources"][0]["key"] == "external:会议室"
            assert not catalog["sources"][0]["can_capture"]
        result = json.loads(await tools.vision_look("external:会议室"))
        assert result["image_size"] == [96, 48] and result["images"] == [initial["path"]]
        assert "frame_ref" not in result
        assert json.loads(await tools.vision_look("external:会议室", monitor=0))["cause"] == "param"
        await tools.vision_source_set("external:会议室", False)
        assert json.loads(await tools.vision_look("external:会议室"))["cause"] == "state"
        assert not get_vision_buffer().sources
        assert json.loads(await tools.vision_source_set("external:会议室", True))["enabled"]

    async def test_invalid_images_and_timestamps_never_enter_the_buffer(self, tmp_path, monkeypatch):
        from core.path import ConfigPaths
        monkeypatch.setattr(ConfigPaths, "UPLOAD_DIR", tmp_path)
        for content in ("YQ==", small_frame("JPEG")):
            with pytest.raises(ValueError):
                await framework_mod.push_external_frame("cam", content)
        for source in ("cam,other", "cam\n[inject]", "a" * 65):
            with pytest.raises(ValueError):
                await framework_mod.push_external_frame(source, small_frame())
        with pytest.raises(ValueError):
            await framework_mod.push_external_frame("cam", small_frame(), captured_at=time.time() * 1000)
        assert not get_vision_buffer().sources and not list(tmp_path.iterdir())

    async def test_external_buffer_bound_preserves_local_sources(self, fake_hash, monkeypatch):
        monkeypatch.setattr(buffer_mod, "_MAX_EXTERNAL_SOURCES", 2)
        for key in ("external:a", "screen", "external:b", "external:c"):
            await get_vision_buffer().ingest("/tmp/fake_1.jpg", key)
        assert set(get_vision_buffer().sources) == {"screen", "external:b", "external:c"}

    async def test_frame_batch_and_request_history_are_bounded(self, fake_hash):
        from agent.vision.context import VisionProvider
        provider = VisionProvider()
        for i in range(5):
            await get_vision_buffer().ingest("/tmp/fake_1.jpg", f"source_{i}")
        first = await provider.provide("scope")
        _present(first)
        second = await provider.provide("scope")
        _present(second)
        third = await provider.provide("scope")
        assert first and len(first.media) == 3
        assert second and len(second.media) == 2
        assert third and not third.media
        for i in range(210):
            await provider.provide(f"scope_{i}")
        assert len(provider._seen) == 200

    async def test_fast_feeds_leave_room_for_unseen_and_waiting_frames(self, fake_hash):
        from agent.vision.context import VisionProvider

        provider = VisionProvider()
        buffer = get_vision_buffer()
        await buffer.ingest("/tmp/fake_1.jpg", "quiet")
        for cycle in range(3):
            for source in ("live1", "live2", "live3"):
                await buffer.ingest(f"/tmp/fake_{cycle}.jpg", source)
            view = await provider.provide("scope")
            assert view and len(view.media) == 3
            _present(view)
            names = provider.injection_status()["last_media_inject"]["sources"]
            if cycle == 1:
                assert names[0] == "quiet"
                waiting = ({"live1", "live2", "live3"} - set(names)).pop()
            if cycle == 2:
                assert names[0] == waiting

    async def test_no_active_source_no_injection(self) -> None:
        from agent.vision.context import VisionProvider
        provider = VisionProvider()
        assert await provider.provide("webui") is None

    async def test_fixed_partial_sample_rotates_busy_sources(self, fake_hash):
        from agent.vision.context import VisionProvider

        provider = VisionProvider()
        delivered = set()
        for cycle in range(3):
            for source in ("live1", "live2", "live3"):
                await get_vision_buffer().ingest(f"{source}_{cycle}.jpg", source)
            snapshot = await provider.provide("scope")
            assert snapshot and snapshot.on_presented and len(snapshot.media) == 3
            snapshot.on_presented(frozenset({1}))
            delivered.update(provider.injection_status()["last_media_inject"]["sources"])
        assert delivered == {"live1", "live2", "live3"}

    async def test_budget_omission_and_preview_keep_frame_available(self, fake_hash, monkeypatch):
        from agent.vision.context import VisionProvider
        from core.context_provider import ContextProviderRegistry, ProviderMeta

        provider = VisionProvider()
        monkeypatch.setattr(ContextProviderRegistry, "_providers", {"vision": ProviderMeta("vision", instance=provider)})
        await get_vision_buffer().ingest("first_1.jpg", "live")
        omitted, _ = await ContextProviderRegistry.collect("scope", fresh=True, budget=1)
        assert not omitted
        clips, _ = await ContextProviderRegistry.collect("scope", fresh=True)
        assert clips[0].media and clips[0].on_presented
        preview, _ = await ContextProviderRegistry.collect("scope")
        assert preview[0].on_presented is None and not provider.injection_status()["last_media_inject"]
        clips[0].on_presented(frozenset({0}))
        assert not (await provider.provide("scope")).media

    async def test_injects_status_and_media_once(self, fake_hash) -> None:
        from agent.vision.context import VisionProvider
        framework_mod.register_source(FakeSource())
        buffer = get_vision_buffer()
        await buffer.ingest("/tmp/fake_1.jpg", "fake", width=100, height=80)
        provider = VisionProvider()
        snap = await provider.provide("webui")
        assert snap is not None and "fake" in snap.content
        assert len(snap.media) == 1  # 首帧携带画面
        assert provider.injection_status() == {"last_text_inject_at": None, "last_media_inject": None}
        assert (await provider.provide("webui")).media == snap.media
        _present(snap)
        status = provider.injection_status()
        assert status["last_media_inject"]["source"] == "fake"
        # 画面未变 → 后续只注入状态行不重复烧图片
        snap2 = await provider.provide("webui")
        assert snap2 is not None and not snap2.media

    async def test_partial_delivery_and_replaced_sources_are_not_lost(self, fake_hash):
        from agent.vision.context import VisionProvider

        buffer = get_vision_buffer()
        provider = VisionProvider()
        for source in ("first", "second", "third"):
            await buffer.ingest(f"{source}_1.jpg", source)
        snapshot = await provider.provide("scope")
        assert snapshot and snapshot.on_presented
        buffer.discard("third")
        await buffer.ingest("replacement_1.jpg", "third")
        snapshot.on_presented(frozenset({0, 1}))
        assert provider.injection_status()["last_media_inject"]["sources"] == ["second"]
        retry = await provider.provide("scope")
        assert retry and {m.data for m in retry.media} == {"replacement_1.jpg", "first_1.jpg"}
        _present(retry)
        assert not (await provider.provide("scope")).media


class TestWatcherUnregisteredExit:
    async def test_loop_exits_when_source_unregistered(self, fake_hash) -> None:
        """源被注销后监视循环自行退出（不围孤儿源空转）。"""
        src = FakeSource()
        framework_mod.register_source(src)
        watcher = get_vision_watcher()
        assert await watcher.start("fake") is None
        task = watcher._tasks["fake"]
        framework_mod.unregister_source("fake")
        assert not watcher.watching("fake") and not watcher.source_status("fake")
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=2.0)
        assert task.cancelled()


class TestSourceActivation:
    def test_disable_excludes_from_enabled(self) -> None:
        framework_mod.register_source(FakeSource())
        framework_mod.set_enabled("fake", False)
        assert not framework_mod.is_enabled("fake")
        assert framework_mod.enabled_sources() == []
        framework_mod.set_enabled("fake", True)
        assert framework_mod.is_enabled("fake")
        assert len(framework_mod.enabled_sources()) == 1

    async def test_watcher_refuses_disabled_source(self) -> None:
        framework_mod.register_source(FakeSource())
        framework_mod.set_enabled("fake", False)
        error = await get_vision_watcher().start("fake")
        assert error and "已停用" in error

    async def test_look_refuses_disabled_source(self) -> None:
        import agent.vision.tools as tools_mod
        framework_mod.register_source(FakeSource())
        framework_mod.set_enabled("fake", False)
        body = json.loads(await tools_mod.vision_look("fake"))
        assert "error" in body and "已停用" in body["error"]

    async def test_source_set_tool_roundtrip(self) -> None:
        import agent.vision.tools as tools_mod
        framework_mod.register_source(FakeSource())
        watcher = get_vision_watcher()
        assert await watcher.start("fake", 2.5) is None
        assert watcher.source_status("fake")["interval_override_s"] == 2.5
        assert await watcher.start("fake", float("inf"))
        assert watcher.source_status("fake")["interval_override_s"] == 2.5
        body = json.loads(await tools_mod.vision_source_set("fake", False))
        assert not watcher.watching("fake")
        assert body["enabled"] is False
        assert "fake" in body["disabled_sources"]
        body = json.loads(await tools_mod.vision_source_set("fake", True))
        assert not watcher.watching("fake")
        assert body["enabled"] is True
        assert "fake" not in body["disabled_sources"]

    async def test_disabled_source_excluded_from_injection(self, fake_hash) -> None:
        from agent.vision.context import VisionProvider
        framework_mod.register_source(FakeSource())
        await get_vision_buffer().ingest("/tmp/fake_1.jpg", "fake")
        framework_mod.set_enabled("fake", False)
        provider = VisionProvider()
        assert await provider.provide("webui") is None
