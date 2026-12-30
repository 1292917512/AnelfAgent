"""屏幕视觉源 — 本机截屏组件（mss 捕获后端），接入核心视觉框架。"""

from __future__ import annotations

from typing import Optional

from core.config import get_config_int
from entities._sdk import CapturedFrame, ScreenReadback, VisualSource, screen_binding

from .capture import capture_screen


class ScreenSource(VisualSource):
    """本机屏幕（macOS 需系统设置授予屏幕录制权限）。"""

    key = "screen"
    display_name = "屏幕"
    description = "本机屏幕画面（截屏/盯屏）"
    poll_interval = 1.0  # 标记轮询型（实际间隔读 vision_watch_interval_s 配置）
    can_capture = True

    def __init__(self) -> None:
        self._last: CapturedFrame | None = None

    async def capture(self) -> Optional[CapturedFrame]:
        return await self.capture_view(None, None, False)

    async def capture_view(self, monitor: int | None, region: tuple[int, int, int, int] | None,
                           active_window: bool, *, expected: ScreenReadback | None = None) -> CapturedFrame:
        """复用上次取景的指纹、路径和分块均值，不常驻屏幕原图。"""
        if monitor is None:
            monitor = 0 if active_window or screen_binding() else get_config_int("screen_monitor", 1)
        frame = await capture_screen(monitor, region=region, window_only=active_window, previous=self._last,
                                     expected=expected)
        if self._last is None or frame.captured_at >= self._last.captured_at:
            self._last = frame
        return frame
