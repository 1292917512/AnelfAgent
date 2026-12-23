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
import time
import uuid
from dataclasses import replace
from pathlib import Path

from core.desktop_window import active_window
from core.display_layout import display_layout, window_region
from entities._sdk import CapturedFrame, frame_cells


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


def _capture_sync(monitor: int, out_dir: Path, region: tuple[int, int, int, int] | None = None,
                  window_only: bool = False, previous: CapturedFrame | None = None,
                  expected: CapturedFrame | None = None) -> CapturedFrame:
    import mss  # 延迟导入：未安装/无显示环境下实体其余功能仍可用
    from PIL import Image

    _require_screen_access()
    out_dir.mkdir(parents=True, exist_ok=True)
    with mss.MSS() as sct:
        monitors = display_layout(sct.monitors)  # [0]=全部合并，1..N=各显示器
        if monitor < 0 or monitor >= len(monitors):
            raise ValueError(f"显示器 {monitor} 不可用，当前有 {max(0, len(monitors) - 1)} 台显示器，请核对 screen_monitor")
        bounds = monitors[monitor]
        window = active_window()
        if expected is not None:
            if expected.monitor != monitor or expected.monitors != monitors or expected.region != region:
                raise RuntimeError("显示器布局或取景范围已变化，未自动回看")
            if region is not None and expected.window != window:
                raise RuntimeError("局部取景时的前台窗口已变化，未自动回看")
        if window_only and not window:
            raise PermissionError("无法确定前台窗口，未截取整屏")
        shot = sct.grab(bounds)
        captured_at = time.time()
        if window is not None and active_window() != window:
            raise RuntimeError("捕获期间前台窗口已变化，请重新观察")
        size = (shot.size[0], shot.size[1])
        if expected is not None and expected.full_size and expected.full_size != size:
            raise RuntimeError("截屏尺寸已变化，未自动回看")
        if window_only and window:
            region = window_region(window, bounds, size)
        data: bytes | bytearray = shot.raw
        image_size = size
        if region is not None:
            x, y, w, h = region
            if min(x, y) < 0 or min(w, h) <= 0 or x + w > size[0] or y + h > size[1]:
                raise ValueError(f"取景范围超出原图 {size[0]}x{size[1]}")
            # 只处理取景框内的行，避免其他窗口的运动造成局部图重复编码。
            if (w, h) != size:
                pixels = memoryview(data)
                stride = size[0] * 4
                start = y * stride + x * 4
                data = b"".join(pixels[i:i + w * 4] for i in range(start, start + h * stride, stride))
                image_size = (w, h)
        fingerprint = hashlib.sha256(data).digest()
        if (previous is not None and previous.fingerprint == fingerprint and previous.full_size == size
                and previous.region == region and previous.monitor == monitor and previous.file_stamp
                and Path(previous.path).parent == out_dir and previous.file_current()):
            return replace(previous, monitors=monitors, window=window, captured_at=captured_at)
        img = Image.frombytes("RGB", image_size, data, "raw", "BGRX")

    dest = out_dir / f"{int(time.time() * 1000)}_{uuid.uuid4().hex[:6]}.jpg"
    img.save(dest, "JPEG", quality=80)
    return CapturedFrame(
        path=str(dest), width=img.width, height=img.height,
        captured_at=captured_at, monitor=monitor, monitors=monitors, window=window,
        full_size=size, region=region, cells=tuple(frame_cells(img)), fingerprint=fingerprint,
        file_stamp=CapturedFrame.stamp(dest),
    )


async def capture_screen(monitor: int = 1, *, region: tuple[int, int, int, int] | None = None,
                         window_only: bool = False, previous: CapturedFrame | None = None,
                         expected: CapturedFrame | None = None) -> CapturedFrame:
    """截取指定显示器（默认主屏），JPEG q80 落盘 workspace/uploads/screen/。"""
    from core.path import ConfigPaths
    out_dir = Path(str(ConfigPaths.UPLOAD_DIR)) / "screen"
    return await asyncio.to_thread(_capture_sync, monitor, out_dir, region, window_only, previous, expected)
