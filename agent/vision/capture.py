"""视觉帧数据契约与变化检测（分块 dHash）。

CapturedFrame 是视觉源组件的取帧契约；grid dHash 是内容级变化判定的
统一算法（对亮度/对比度漂移稳健，分块隔离局部活动区与光标闪烁）。
具体捕获后端（mss 截屏等）以组件形式实现并注册为视觉源。

模型看到：组件声明场次时，在帧旁显示场次与采集时间，避免把不同时间的素材视为同步。
Token：仅有场次的帧增加约 25 个 token，不增加取帧。
缓存：随工具结果与动态画面返回，不改稳定前缀。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from weakref import finalize

from core.desktop_window import WindowBinding, WindowGeometry
from core.log import log
from core.screen_sample import ScreenSample

if TYPE_CHECKING:
    from PIL.Image import Image as PillowImage


@dataclass(slots=True)
class CapturedFrame:
    """视觉源捕获的一帧。"""

    path: str
    width: int
    height: int
    captured_at: float
    monitor: int = 0
    monitors: list[dict[str, Any]] | None = None
    """本机截屏时的完整显示布局，索引 0 为虚拟桌面。"""
    full_size: tuple[int, int] | None = None
    region: tuple[int, int, int, int] | None = None
    """原图内裁剪区域 (x, y, width, height)，单位为物理像素。"""
    window: WindowGeometry | None = None
    cells: tuple[int, ...] = ()
    fingerprint: bytes = b""
    file_stamp: tuple[int, int] | None = None
    temporary_file: StreamFrameFile | None = field(default=None, repr=False, compare=False)
    """仅 SDK 直播帧持有。重复采样、预览和后台读取共享同一份临时文件。"""

    stream_session: str = ""
    read_started_at: float | None = None
    screen_sample: ScreenSample | None = field(default=None, repr=False, compare=False)
    """仅本机截屏保留目标复核样本，不写入消息和工具参数。"""
    settled: bool | None = None
    """自动回看时是否观测到连续稳定画面，未进行等待则为空。"""
    window_binding: WindowBinding | None = field(default=None, repr=False)
    """原生单窗口图的来源。后续定位和回看须使用同一进程实例和窗口。"""

    @property
    def isolated_window(self) -> bool:
        return self.window_binding is not None

    @property
    def stream_note(self) -> str:
        """主动采集给出本地取帧区间，推送帧只知道组件提供的时点。"""
        if not self.stream_session:
            return ""
        end = time.strftime("%H:%M:%S", time.localtime(self.captured_at))
        if self.read_started_at is not None:
            start = time.strftime("%H:%M:%S", time.localtime(self.read_started_at))
            if start != end:
                end = f"{start}–{end}"
        return f" 场次={self.stream_session} 采集={end}"

    @staticmethod
    def stamp(path: Path) -> tuple[int, int] | None:
        """记录原图文件的大小和纳秒修改时间。"""
        try:
            stat = path.stat()
        except OSError:
            return None
        return stat.st_size, stat.st_mtime_ns

    def file_current(self) -> bool:
        """原始定位图被删除或替换后，不再复用它的像素与坐标。"""
        stamp = self.stamp(Path(self.path))
        return stamp is not None and (self.file_stamp is None or self.file_stamp == stamp)


@dataclass(frozen=True, slots=True)
class ScreenReadback:
    """动作回看的内部约束。只有原帧或已核验的控件窗口可以提供基准。"""

    original: CapturedFrame | WindowGeometry
    points: tuple[tuple[int, int], ...] = ()
    settle_ms: int = 0

    @property
    def window(self) -> WindowGeometry | None:
        return self.original.window if isinstance(self.original, CapturedFrame) else self.original


class StreamFrameFile:
    """直播缓存文件随最后一个使用方释放。已给对话的图片须保留原路径。"""

    def __init__(self, path: Path, stamp: tuple[int, int]) -> None:
        self._path = str(path)
        self._cleanup = finalize(self, self._discard, path.absolute(), stamp)

    def __fspath__(self) -> str:
        return self._path

    def __str__(self) -> str:
        return self._path

    def retain(self) -> None:
        """图片进入对话或工具结果后，按普通上传文件保留。"""
        self._cleanup.detach()

    @staticmethod
    def _discard(path: Path, stamp: tuple[int, int]) -> None:
        try:
            if CapturedFrame.stamp(path) == stamp and not path.is_symlink():
                path.unlink(missing_ok=True)
        except OSError as exc:
            log(f"临时直播帧释放失败: {exc}", "DEBUG", tag="视觉")


def grid_dhash(path: str, grid: int = 4) -> list[int]:
    """分块差异哈希（变化检测用）：灰度缩放后按 grid×grid 分块，每格 8x8 dHash。

    dHash 跟踪相邻像素梯度，对亮度/对比度漂移稳健；分块则隔离局部持续
    活动区（视频/动画）与光标闪烁（只占一格），由调用方按"变化格占比"
    判定内容级变化。
    """
    from PIL import Image

    with Image.open(path) as img:
        return frame_cells(img, grid)


def frame_cells(image: PillowImage, grid: int = 4) -> list[int]:
    """同一次缩小完成梯度与色块采样，避免纯色画面梯度相同导致漏判。"""
    from PIL import Image

    small = image.resize((grid * 9, grid * 8), Image.Resampling.BOX, reducing_gap=2.0).convert("RGB")
    gray = small.convert("L").tobytes()
    colors = small.resize((grid, grid), Image.Resampling.BOX).tobytes()
    cells: list[int] = []
    for gy in range(grid):
        for gx in range(grid):
            # 高 24 位为该格平均 RGB，低 64 位为相邻像素差值的符号。
            index = (gy * grid + gx) * 3
            bits = int.from_bytes(colors[index:index+3], "big")
            for y in range(8):
                start = (gy * 8 + y) * grid * 9 + gx * 9
                for x in range(8):
                    bits = (bits << 1) | (gray[start + x] > gray[start + x + 1])
            cells.append(bits)
    return cells


def hamming(a: int, b: int) -> int:
    """两个 dHash 的汉明距离。"""
    return (a ^ b).bit_count()


def grid_change_ratio(
    old: list[int], new: list[int], *, cell_threshold: int,
) -> float:
    """变化格占比（两帧同网格哈希的逐格汉明距离超阈值的比例）。"""
    if not old or not new or len(old) != len(new):
        return 1.0

    def changed_cell(a: int, b: int) -> bool:
        if a == b:
            return False
        mask = (1 << 64) - 1
        if hamming(a & mask, b & mask) > cell_threshold:
            return True
        return any(abs(((a >> shift) & 255) - ((b >> shift) & 255)) >= 36 for shift in (64, 72, 80))

    changed = sum(changed_cell(a, b) for a, b in zip(old, new, strict=True))
    return changed / len(old)
