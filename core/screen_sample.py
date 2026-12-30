"""本机截屏和独立输入进程共用的小区域像素对照。只在内存中保留分块均值。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from mss import MSS
    from PIL.Image import Image

_BLOCK = 4
_RADIUS = 6
Rect = tuple[int, int, int, int]


@dataclass(frozen=True, slots=True)
class ScreenSample:
    """按取景框左上角对齐，每 4×4 个物理像素保留一个 RGB 均值，边界块可不完整。"""

    width: int
    height: int
    _rgb: bytes = field(repr=False)

    @classmethod
    def from_rgb(cls, image: Image) -> ScreenSample:
        return cls(*image.size, image.reduce(_BLOCK).tobytes())

    def area(self, x: int, y: int) -> Rect:
        return patch_area(self.width, self.height, x, y)

    def patch(self, x: int, y: int) -> tuple[Rect, bytes]:
        """返回图内物理像素矩形及分块均值，最多 13×13 格。"""
        rect = self.area(x, y)
        x0, y0, width, height = rect
        left, top = x0 // _BLOCK, y0 // _BLOCK
        right, bottom = x0 + width, y0 + height
        stride = (self.width + _BLOCK - 1) // _BLOCK * 3
        end = (right + _BLOCK - 1) // _BLOCK * 3
        rgb = b"".join(self._rgb[i + left * 3:i + end]
                       for i in range(top * stride, ((bottom + _BLOCK - 1) // _BLOCK) * stride, stride))
        return rect, rgb

    def changed(self, other: ScreenSample, x: int, y: int) -> bool:
        if (self.width, self.height) != (other.width, other.height):
            return True
        rect, before = self.patch(x, y)
        return patch_changed(before, other.patch(x, y)[1], rect, x, y)


def patch_area(width: int, height: int, x: int, y: int) -> Rect:
    if not (0 <= x < width and 0 <= y < height):
        raise ValueError("坐标超出截图原图尺寸")
    col, row = x // _BLOCK, y // _BLOCK
    left, top = max(0, col - _RADIUS) * _BLOCK, max(0, row - _RADIUS) * _BLOCK
    right = min(width, (col + _RADIUS + 1) * _BLOCK)
    bottom = min(height, (row + _RADIUS + 1) * _BLOCK)
    return left, top, right - left, bottom - top


def grab_patch(screen: MSS, bounds: dict[str, Any], rect: Rect) -> bytes:
    """桌面与原图像素一一对应时，仅向系统请求目标矩形。"""
    x, y, width, height = rect
    if min(x, y) < 0 or min(width, height) <= 0 or x + width > bounds["width"] or y + height > bounds["height"]:
        raise ValueError("目标区域超出截屏范围")
    shot = screen.grab({"left": bounds["left"] + x, "top": bounds["top"] + y, "width": width, "height": height})
    if shot.size != (width, height):
        raise RuntimeError("目标区域像素比例已变化，请重新观察")
    return sample_bgrx(shot.raw, shot.size, (0, 0, width, height))


def crop_bgrx(raw: bytes | bytearray, size: tuple[int, int], rect: Rect | None) -> bytes | bytearray:
    """截屏与输入共用物理像素边界校验。整图复用原缓冲，裁剪只复制选中的行段。"""
    if len(raw) != size[0] * size[1] * 4:
        raise ValueError("截屏像素尺寸与数据长度不符")
    if rect is None:
        return raw
    x, y, width, height = rect
    if min(x, y) < 0 or min(width, height) <= 0 or x + width > size[0] or y + height > size[1]:
        raise ValueError(f"取景范围超出原图 {size[0]}x{size[1]}")
    if (width, height) == size:
        return raw
    pixels = memoryview(raw)
    stride = size[0] * 4
    start = y * stride + x * 4
    return b"".join(pixels[i:i + width * 4] for i in range(start, start + height * stride, stride))


def sample_bgrx(raw: bytes | bytearray, size: tuple[int, int], rect: Rect) -> bytes:
    """仅解码目标区域，不重编码整张桌面，也不经过有损 JPEG。"""
    from PIL import Image

    data = crop_bgrx(raw, size, rect)
    return Image.frombytes("RGB", rect[2:], data, "raw", "BGRX").reduce(_BLOCK).tobytes()


def patch_changed(before: bytes, after: bytes, rect: Rect, x: int, y: int) -> bool:
    """忽略微小色差，检查落点本身、邻近图标和大面积的轻度变暗。"""
    if before == after:
        return False
    left, top, width, _ = rect
    columns = (width + _BLOCK - 1) // _BLOCK
    center = ((y - top) // _BLOCK * columns + (x - left) // _BLOCK) * 3
    total = changed = 0
    for i in range(0, len(before), 3):
        delta = max(abs(before[j] - after[j]) for j in (i, i + 1, i + 2))
        total += delta
        changed += delta >= 24
        if (i == center and delta >= 48) or changed >= 6:
            return True
    return total >= 12 * (len(before) // 3)
