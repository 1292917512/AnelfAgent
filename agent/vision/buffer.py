"""视觉帧缓冲：按来源分桶的最新帧 + 环形队列 + 变化检测。

注入的唯一入口是 ``ingest``——本地捕获（watcher/工具）与外部帧
（router 推送 / 未来桌面壳 WS 上行）都经此汇入，缓冲与注入逻辑与
帧来源无关。采样按捕获时间排序，判变与最近一次内容变化的帧比较。
模型可见最新采样的年龄与本机桌面定位引用。
Token 仅在内容或定位环境变化时增加一帧，静态轮询不挤掉定位引用。
缓存仅影响动态视觉上下文，不改稳定前缀。
"""

from __future__ import annotations

import asyncio
import math
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from itertools import count
from typing import Optional
from weakref import WeakValueDictionary

from core.config import get_config_float, get_config_int
from core.desktop_window import WindowBinding
from core.log import log

from .capture import CapturedFrame, grid_change_ratio, grid_dhash

_LOG_TAG = "视觉"
_MAX_EXTERNAL_SOURCES = 64


class SourceLifetime:
    """同一源正在进行的取帧共享此标记，停用后即使重开也不能提交旧帧。"""

    revoked: bool = False


@dataclass(slots=True)
class VisionFrame:
    """缓冲中的一帧（已判变）。"""

    path: str
    captured_at: float
    source: str
    """帧来源：screen（本机截屏）/ external:<name>（外部推送）等组件 key。"""
    width: int = 0
    height: int = 0
    cells: list[int] = field(default_factory=list)
    frame_ref: str = ""
    capture: CapturedFrame | None = None
    received_at: float = 0.0
    arrival_order: int = 0

    def retain(self) -> None:
        """让已发布的原图引用在离开环形缓冲后仍可用。"""
        if self.capture and self.capture.temporary_file:
            self.capture.temporary_file.retain()

    @property
    def screen_capture(self) -> CapturedFrame | None:
        """仅本机截屏可作为输入定位依据。"""
        return self.capture if self.source == "screen" and self.capture and self.capture.monitors else None

    @property
    def capture_order(self) -> tuple[float, float, int]:
        """捕获、接收时间相同时，以进入本地管线的顺序判定新旧。"""
        return self.captured_at, self.received_at, self.arrival_order


@dataclass(slots=True)
class SourceFrames:
    """同一来源的采样历史、最近变化基准和本地收帧时间。"""

    recent: deque[VisionFrame]
    last_change: VisionFrame
    last_received_at: float
    revision: int = 1

    @property
    def latest(self) -> VisionFrame:
        return self.recent[-1]

    def received_recently(self, now: float) -> bool:
        """画面即使静止，只要最近十分钟仍有采样就属于活跃输入。"""
        return now - self.last_received_at < 600


class VisionBuffer:
    """视觉帧缓冲（进程内单例，经 get_vision_buffer 获取）。"""

    def __init__(self, ring_size: int = 5) -> None:
        self.sources: dict[str, SourceFrames] = {}
        self._ring_size = max(1, ring_size)
        self._arrival_sequence = count(1)
        self._pending: WeakValueDictionary[str, SourceLifetime] = WeakValueDictionary()
        self.screen_binding: WindowBinding | None = None

    def restrict_screen(self, binding: WindowBinding | None) -> None:
        """收窄或放开范围都撤销旧的在途捕获、上下文引用和帧基准。"""
        self.discard("screen")
        self.screen_binding = binding

    def track(self, source: str) -> SourceLifetime:
        """仅在接收方持有标记时保留，避免长期记录已结束的直播间。"""
        return self._pending.setdefault(source, SourceLifetime())

    def discard(self, source: str) -> None:
        """撤销在途帧，清空该源的历史、定位引用和判变基准。"""
        if pending := self._pending.pop(source, None):
            pending.revoked = True
        self.sources.pop(source, None)

    def reserve_arrival_order(self) -> int:
        """在首次异步写盘或计算哈希之前为这次收帧登记顺序。"""
        return next(self._arrival_sequence)

    @property
    def latest_by_source(self) -> dict[str, VisionFrame]:
        return {key: state.latest for key, state in self.sources.items()}

    @property
    def rings(self) -> dict[str, deque[VisionFrame]]:
        return {key: state.recent for key, state in self.sources.items()}

    @property
    def latest(self) -> VisionFrame | None:
        """全局最近一次内容变化帧。"""
        return max((s.last_change for s in self.sources.values()), key=lambda frame: frame.capture_order, default=None)

    @property
    def last_change_at(self) -> float:
        frame = self.latest
        return frame.captured_at if frame else 0.0

    async def ingest_capture(self, source: str, frame: CapturedFrame, *, sampled: bool = False,
                             received_at: float | None = None, arrival_order: int | None = None) -> tuple[VisionFrame, bool]:
        """主动看屏和定时取帧共用定位信息，外部推送无权提供本机坐标。"""
        return await self.ingest(
            frame.path, source, width=frame.width, height=frame.height, captured_at=frame.captured_at,
            capture=frame, sampled=sampled, received_at=received_at, arrival_order=arrival_order,
        )

    async def ingest(
        self,
        path: str,
        source: str,
        *,
        width: int = 0,
        height: int = 0,
        captured_at: Optional[float] = None,
        capture: CapturedFrame | None = None,
        sampled: bool = False,
        received_at: float | None = None,
        arrival_order: int | None = None,
    ) -> tuple[VisionFrame, bool]:
        """汇入一帧：按来源判变，返回 (帧, 是否内容级变化)。

        哈希计算放工作线程（PIL 解码是 CPU 阻塞）。哈希失败（文件损坏等）
        按"有变化"处理——宁可多注入一帧也不丢画面。
        """
        received_at = time.time() if received_at is None else received_at
        captured_at = received_at if captured_at is None else captured_at
        if not math.isfinite(captured_at):
            raise ValueError("捕获时间必须为有限值")
        if arrival_order is None:
            arrival_order = self.reserve_arrival_order()
        if capture and capture.cells:
            cells = list(capture.cells)
        else:
            pending = self.track(source)
            try:
                cells = await asyncio.to_thread(grid_dhash, path)
            except Exception as exc:
                log(f"帧哈希失败按变化处理: {exc}", "DEBUG", tag=_LOG_TAG)
                cells = []
            if pending.revoked:
                raise RuntimeError("处理画面期间视觉源已停止或更换")
        frame = VisionFrame(
            path=path, captured_at=captured_at, received_at=received_at, arrival_order=arrival_order, source=source,
            width=width, height=height, cells=cells, capture=capture,
        )
        if frame.screen_capture is not None:
            frame.frame_ref = uuid.uuid4().hex
        state = self.sources.get(source)
        if state is None:
            if source.startswith("external:"):
                external = [k for k in self.sources if k.startswith("external:")]
                if len(external) >= _MAX_EXTERNAL_SOURCES:
                    self.discard(min(external, key=lambda k: self.sources[k].last_received_at))
            self.sources[source] = SourceFrames(deque([frame], maxlen=self._ring_size), frame, received_at, arrival_order)
            changed = True
        else:
            state.last_received_at = max(state.last_received_at, received_at)
            if frame.capture_order < state.latest.capture_order:
                # 保留仍在窗口内的迟到帧供 frame_ref 查询，当前画面和判变基准均不回退。
                state.recent = deque(sorted((*state.recent, frame), key=lambda f: f.capture_order), maxlen=self._ring_size)
                return frame, False
            previous = state.latest.capture
            changed = (
                (previous is None) != (capture is None)
                or (state.latest.width, state.latest.height) != (width, height)
                or (previous is not None and capture is not None and (
                    previous.monitor != capture.monitor or previous.monitors != capture.monitors
                    or previous.full_size != capture.full_size or previous.region != capture.region
                    or previous.window != capture.window or previous.window_binding != capture.window_binding
                ))
                or self._is_changed(state.last_change.cells, cells)
            )
            if (sampled and not changed and previous and capture and previous.fingerprint
                    and previous.fingerprint == capture.fingerprint and previous.path == path):
                frame.frame_ref = state.latest.frame_ref
                state.recent[-1] = frame
                return frame, False
            state.recent.append(frame)
            if changed:
                state.last_change = frame
                state.revision = arrival_order
        if changed:
            # 人脸旁路：内容级变化帧投递人脸 worker（face_watch_enabled 门控在
            # submit_face_image 内判定，默认关闭；fire-and-forget 不阻塞判变路径）
            try:
                from agent.vision.face.worker import submit_face_image
                media = capture.temporary_file if capture and capture.temporary_file else path
                submit_face_image(media, f"vision:{source}")
            except Exception:
                log("人脸旁路投递异常已忽略", "DEBUG", tag=_LOG_TAG)
        return frame, changed

    def screen_capture_for(self, frame_ref: str) -> CapturedFrame | None:
        """仅解析本机截屏环中仍在保留的帧，外部推送帧没有桌面坐标。"""
        state = self.sources.get("screen")
        if state is None:
            return None
        return next((f.screen_capture for f in state.recent
                     if f.frame_ref and f.frame_ref == frame_ref), None)

    @staticmethod
    def _is_changed(previous: list[int], cells: list[int]) -> bool:
        if not previous or not cells:
            return True
        cell_threshold = get_config_int("vision_change_cell_threshold", 3)
        ratio = grid_change_ratio(previous, cells, cell_threshold=cell_threshold)
        return ratio > get_config_float("vision_change_ratio", 0.1)

    def reset(self) -> None:
        """清空缓冲（测试用）。"""
        for source in list(self._pending):
            self.discard(source)
        self.sources.clear()


_buffer: Optional[VisionBuffer] = None


def get_vision_buffer() -> VisionBuffer:
    """进程内单例。"""
    global _buffer
    if _buffer is None:
        _buffer = VisionBuffer()
    return _buffer
