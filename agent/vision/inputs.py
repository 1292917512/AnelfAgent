"""频道和实体的图片输入接口，取流、解码视频和选择直播间由组件负责。

模型看到：在现有视觉源目录中按组件和名称区分画面，推送帧可回看，提供读取函数时可主动观察。
Token：仅提交抽样帧，复用判变和每次最多三张图片的动态注入预算。
缓存：来源和实时状态只进入工具结果、动态视觉上下文，稳定前缀不变。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable

from .buffer import get_vision_buffer
from .capture import CapturedFrame
from .external import PUSH_EXTS
from .framework import (
    VisionReceipt,
    VisualSource,
    get_source,
    is_enabled,
    prepare_image,
    push_image,
    register_source,
    unregister_source,
    validate_source_name,
)

FrameReader = Callable[[], Awaitable[bytes | None]]


class VisionStream(VisualSource):
    """绑定具体扩展的视觉源。默认推送，提供 read 时也支持主动取帧与监视。"""

    def __init__(self, namespace: str, name: str, *, owner: str, display_name: str = "",
                 mime_type: str = "image/jpeg", read: FrameReader | None = None, stream_session: str = "") -> None:
        if mime_type not in PUSH_EXTS:
            raise ValueError(f"不支持的图片类型: {mime_type}")
        if read is not None and not callable(read):
            raise TypeError("read 必须是异步取帧函数")
        name = validate_source_name(name)
        self.key = f"{namespace}:{name}"
        self.display_name = display_name or name
        self.stream_session = validate_source_name(stream_session) if stream_session else ""
        self.owner_module = owner
        self.can_capture = read is not None
        self.poll_interval = 1.0 if self.can_capture else 0.0
        self.description = "组件按需取帧" if self.can_capture else "组件推送画面"
        self._read = read
        self._read_lock = asyncio.Lock()
        self._mime_type = mime_type
        self._busy = False
        register_source(self)

    @property
    def enabled(self) -> bool:
        """在取流或编码前可检查此属性，停用、关闭或被替换后为 False。"""
        return get_source(self.key) is self and is_enabled(self.key)

    @property
    def watching(self) -> bool:
        """当前实例是否正在被统一监视器轮询。"""
        from .watcher import get_vision_watcher
        return self.enabled and get_vision_watcher().watching(self.key)

    @property
    def revision(self) -> int | None:
        """最新可预览画面的版本，停用、过期或未采集时为空。"""
        state = get_vision_buffer().sources.get(self.key) if self.enabled else None
        return state.revision if state is not None else None

    @property
    def capture_window(self) -> tuple[float, float] | None:
        """只报告已发布帧的采集区间，解码失败或被撤销的帧不替换时间基准。"""
        state = get_vision_buffer().sources.get(self.key) if self.enabled else None
        if state is None:
            return None
        frame = state.latest
        start = frame.capture.read_started_at if frame.capture else None
        return (start if start is not None else frame.captured_at, frame.captured_at)

    async def push(self, image: bytes, *, captured_at: float | None = None) -> VisionReceipt | None:
        """逐帧等待提交，忙碌或停用时跳过。回执路径为临时预览，归档请保留输入字节。"""
        if self._busy or not self.enabled:
            return None
        self._busy = True
        try:
            return await push_image(self.key, image, self._mime_type, captured_at, owner=self,
                                    stream_session=self.stream_session)
        finally:
            self._busy = False

    async def capture(self) -> CapturedFrame | None:
        """由现有主动观察和监视循环调用，读取期间停播的帧不得发布。"""
        if self._read is None or not self.enabled:
            return None
        pending = get_vision_buffer().track(self.key)
        # 摄像头、异步迭代器等通常只有一个读取游标。监视与主动观察须串行取帧。
        async with self._read_lock:
            if pending.revoked or not self.enabled:
                return None
            started_at = time.time()
            data = await self._read()
            captured_at = time.time()
        if data is None or pending.revoked or not self.enabled:
            return None
        frame = await prepare_image(self.key, data, self._mime_type, captured_at)
        frame.stream_session = self.stream_session
        frame.read_started_at = min(started_at, captured_at)
        return frame if not pending.revoked and self.enabled else None

    def close(self) -> None:
        """提前结束一场直播。旧句柄的延迟关闭不会注销新实例。"""
        if get_source(self.key) is self:
            unregister_source(self.key)
