"""屏幕捕获后端（mss 截屏 + JPEG 落盘）。

mss 实例非线程安全且抓取是阻塞 I/O：每次捕获在工作线程内新建实例，
抓完即释放。macOS 需"屏幕录制"权限，未授权时 mss 抛错或返回黑图——
异常向上抛由工具层转结构化错误（fail-closed，不静默产出假画面）。

模型可见：选中显示器的全图、像素区域或前台窗口可见区域及其定位引用。
Token：局部画面降低图像用量，静态采样复用文件且不重复注入。
缓存：只提供工具回执和动态视觉帧，不改稳定前缀。
"""

from __future__ import annotations

import asyncio
import hashlib
import sys
import threading
import time
import uuid
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.desktop_window import WindowBinding, WindowGeometry, active_window
from core.display_layout import display_layout, window_region
from core.screen_sample import Rect, ScreenSample, sample_bgrx
from core.window_capture import capture_window
from entities._sdk import CapturedFrame, ScreenReadback, frame_cells, screen_binding

if TYPE_CHECKING:
    from mss import MSS
    from mss.screenshot import ScreenShot


def _require_screen_access() -> None:
    """macOS 在截屏前只读查询权限，避免把受限画面当成真实桌面。"""
    if sys.platform == "darwin":
        import ctypes
        graphics = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        check = getattr(graphics, "CGPreflightScreenCaptureAccess", None)
        if check is not None:
            check.argtypes = []
            check.restype = ctypes.c_bool
            if not check():
                raise PermissionError("macOS 未授权截屏，请检查系统设置的「隐私与安全性 → 屏幕录制」")


def _grab_stable(
    sct: MSS, bounds: dict[str, Any], window: WindowGeometry | None, region: Rect | None,
    expected: ScreenReadback | None, cancelled: threading.Event, binding: WindowBinding | None,
) -> tuple[ScreenShot, bool | None]:
    """等待一次重绘后连续两次取样一致。等待帧既不落盘也不进入视觉缓冲。"""
    budget = min(1500, max(0, expected.settle_ms)) / 1000 if expected else 0
    original = expected.original if expected else None
    baseline = original if isinstance(original, CapturedFrame) else None
    areas: list[Rect] = []
    reference = b""
    if baseline and baseline.screen_sample and expected and expected.points:
        offset_x, offset_y = region[:2] if region else (0, 0)
        for x, y in expected.points:
            (left, top, w, h), patch = baseline.screen_sample.patch(x, y)
            areas.append((offset_x + left, offset_y + top, w, h))
            reference += patch
    elif baseline:
        reference = baseline.fingerprint
    last = b""
    start = time.monotonic()
    delay = .05
    size = baseline.full_size if baseline else None
    while True:
        if cancelled.is_set() or (last and active_window() != window):
            raise RuntimeError("等待重绘期间窗口已变化或回看已取消")
        shot = capture_window(binding.require(window)) if binding else sct.grab(bounds)
        if (expected or window) and active_window() != window:
            raise RuntimeError("捕获期间前台窗口已变化，请重新观察")
        if size and shot.size != size:
            raise RuntimeError("截屏尺寸已变化，未自动回看")
        if not budget:
            return shot, None
        size = shot.size[0], shot.size[1]
        if areas:
            current = b"".join(sample_bgrx(shot.raw, size, area) for area in areas)
        else:
            view = window_region(window, bounds, size) if window and not baseline and not binding else region
            current = hashlib.sha256(_crop(shot.raw, size, view)).digest()
        elapsed = time.monotonic() - start
        if current == last and (current != reference or elapsed >= budget):
            return shot, True
        if elapsed >= budget:
            return shot, False
        last = current
        if cancelled.wait(min(delay, budget - elapsed)):
            raise RuntimeError("回看已取消")
        delay = min(delay * 1.5, .15)


def _crop(data: bytes | bytearray, size: tuple[int, int], region: Rect | None) -> bytes | bytearray:
    if region is None:
        return data
    x, y, w, h = region
    if min(x, y) < 0 or min(w, h) <= 0 or x + w > size[0] or y + h > size[1]:
        raise ValueError(f"取景范围超出原图 {size[0]}x{size[1]}")
    if (w, h) == size:
        return data
    pixels = memoryview(data)
    stride = size[0] * 4
    start = y * stride + x * 4
    return b"".join(pixels[i:i + w * 4] for i in range(start, start + h * stride, stride))


def _capture_sync(monitor: int, out_dir: Path, region: tuple[int, int, int, int] | None = None,
                  window_only: bool = False, previous: CapturedFrame | None = None,
                  expected: ScreenReadback | None = None, cancelled: threading.Event | None = None,
                  binding: WindowBinding | None = None) -> CapturedFrame:
    import mss  # 延迟导入：未安装/无显示环境下实体其余功能仍可用
    from PIL import Image

    _require_screen_access()
    cancelled = cancelled or threading.Event()
    out_dir.mkdir(parents=True, exist_ok=True)
    with mss.MSS() as sct:
        monitors = display_layout(sct.monitors)  # [0]=全部合并，1..N=各显示器
        if monitor < 0 or monitor >= len(monitors):
            raise ValueError(f"显示器 {monitor} 不可用，当前有 {max(0, len(monitors) - 1)} 台显示器，请核对 screen_monitor")
        bounds = monitors[monitor]
        window = active_window()
        if binding:
            binding.require(window)
            if monitor or region is not None:
                raise PermissionError("单窗口分享期间不可切换显示器或指定桌面裁剪区域")
        original = expected.original if expected else None
        if isinstance(original, WindowGeometry):
            if not window_only or original != window:
                raise RuntimeError("控件所在窗口已变化，未自动回看")
        elif original is not None:
            if (original.monitor != monitor or original.monitors != monitors or original.region != region
                    or original.isolated_window != bool(binding)):
                raise RuntimeError("显示器布局或取景范围已变化，未自动回看")
            if original.window != window:
                raise RuntimeError("取景时的前台窗口已变化，未自动回看")
        if window_only and not window:
            raise PermissionError("无法确定前台窗口，未截取整屏")
        shot, settled = _grab_stable(sct, bounds, window, region, expected, cancelled, binding)
        captured_at = time.time()
        size = (shot.size[0], shot.size[1])
        if window_only and window and not binding:
            region = window_region(window, bounds, size)
        data = _crop(shot.raw, size, region)
        image_size = (region[2], region[3]) if region else size
        fingerprint = hashlib.sha256(data).digest()
        if (previous is not None and previous.fingerprint == fingerprint and previous.full_size == size
                and previous.isolated_window == bool(binding) and previous.window == window
                and previous.region == region and previous.monitor == monitor and previous.file_stamp
                and Path(previous.path).parent == out_dir and previous.file_current()):
            return replace(previous, monitors=monitors, window=window, captured_at=captured_at, settled=settled)
        img = Image.frombytes("RGB", image_size, data, "raw", "BGRX")

    if cancelled.is_set():
        raise RuntimeError("回看已取消")
    dest = out_dir / f"{int(time.time() * 1000)}_{uuid.uuid4().hex[:6]}.jpg"
    img.save(dest, "JPEG", quality=80)
    return CapturedFrame(
        path=str(dest), width=img.width, height=img.height,
        captured_at=captured_at, monitor=monitor, monitors=monitors, window=window,
        full_size=size, region=region, cells=tuple(frame_cells(img)), fingerprint=fingerprint,
        file_stamp=CapturedFrame.stamp(dest), screen_sample=ScreenSample.from_rgb(img), settled=settled,
        isolated_window=bool(binding),
    )


async def capture_screen(monitor: int = 1, *, region: tuple[int, int, int, int] | None = None,
                         window_only: bool = False, previous: CapturedFrame | None = None,
                         expected: ScreenReadback | None = None) -> CapturedFrame:
    """截取指定显示器（默认主屏），JPEG q80 落盘 workspace/uploads/screen/。"""
    from core.path import ConfigPaths
    out_dir = Path(str(ConfigPaths.UPLOAD_DIR)) / "screen"
    cancelled = threading.Event()
    try:
        return await asyncio.to_thread(_capture_sync, monitor, out_dir, region, window_only, previous, expected,
                                       cancelled, screen_binding())
    finally:
        cancelled.set()
