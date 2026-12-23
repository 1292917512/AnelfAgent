"""为真实图片解码测试生成小尺寸的单色静态帧。"""

from __future__ import annotations

import base64
from io import BytesIO

from PIL import Image


def small_frame(fmt: str = "PNG", color: str = "blue") -> str:
    data = BytesIO()
    Image.new("RGB", (96, 48), color=color).save(data, format=fmt)
    return base64.b64encode(data.getvalue()).decode("ascii")
