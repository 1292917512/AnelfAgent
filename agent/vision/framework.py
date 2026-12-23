"""视觉源组件框架 — 核心视觉能力的可插拔来源注册表。

新增视觉源只需：定义 :class:`VisualSource` 子类并经
``entities._sdk.register_vision_source`` 注册（实体/插件组件化接入）。

组件契约：
- 即时型（``poll_interval = 0``）：只支持即时取帧（``capture``），
  如外部推送源（帧由外部推入缓冲，自身无捕获）；
- 轮询型（``poll_interval > 0``）：watcher 按本次指定的间隔或全局
  vision_watch_interval_s 调 ``capture`` 持续采帧（源不定频，该值仅作类型标记），
  如屏幕源。

Model Experience:
    模型看到什么 —— 各源状态经 vision context_provider 注入 volatile 层，
        变化源的最新一帧以图片附件直注（视觉模型）或标签引用（降级）；
    token 影响 —— 变化驱动，静态画面零图片 token；
    缓存影响 —— volatile 尾部动态区，不触碰 stable/conversation 前缀。
"""

from __future__ import annotations

from typing import Any, ClassVar, Dict, List, Optional

from core.config import get_config
from core.registration import record_mapping

from .buffer import get_vision_buffer
from .capture import CapturedFrame

_LOG_TAG = "视觉"
_SOURCES: Dict[str, "VisualSource"] = {}


class VisualSource:
    """视觉源组件基类（声明类属性即接入框架）。"""

    key: str = ""
    """源全局唯一标识（小写英文；外部推送源的 key 为 external:<name>）。"""
    display_name: str = ""
    description: ClassVar[str] = ""
    poll_interval: ClassVar[float] = 0.0
    """轮询型标记（>0 即支持盯屏轮询，间隔由 watcher 统一控制）。"""
    can_capture: ClassVar[bool] = True
    """是否支持即时取帧（外部推送源为 False——帧只能由外部推入）。"""

    async def capture(self) -> Optional[CapturedFrame]:
        """即时取帧（零/轻 I/O 到允许 I/O 均可，由调用方在线程/任务中调度）。"""
        return None

    async def capture_view(self, monitor: int | None, region: tuple[int, int, int, int] | None,
                           active_window: bool, *, expected: CapturedFrame | None = None) -> Optional[CapturedFrame]:
        """按需选择屏幕或窗口，不支持时不能悄悄退回整幅画面。"""
        raise ValueError("此视觉源不支持指定显示器或局部取景")


class _PushedSource(VisualSource):
    """推送源只从帧缓冲和停用清单派生，无需设备注册或额外生命周期。"""

    description = "外部推送画面"
    can_capture = False

    def __init__(self, key: str) -> None:
        self.key = key
        self.display_name = key.removeprefix("external:")


def register_source(source: VisualSource) -> None:
    """注册视觉源组件实例（同 key 覆盖）。"""
    if not source.key:
        raise ValueError(f"{type(source).__name__} 缺少 key 声明")
    record_mapping(_SOURCES, source.key, owner=type(source).__module__)
    if source.key in _SOURCES and _SOURCES[source.key] is not source:
        get_vision_buffer().sources.pop(source.key, None)
    _SOURCES[source.key] = source


def unregister_source(key: str) -> None:
    _SOURCES.pop(key, None)
    get_vision_buffer().sources.pop(key, None)


def get_source(key: str) -> Optional[VisualSource]:
    if key.startswith("external:") and key not in _SOURCES:
        if key in get_vision_buffer().sources or key in disabled_sources():
            return _PushedSource(key)
    return _SOURCES.get(key)


def disabled_sources() -> set[str]:
    """已停用的视觉源集合（vision_disabled_sources 配置，热读取）。"""
    raw = str(get_config("vision_disabled_sources", "") or "")
    return {s.strip() for s in raw.split(",") if s.strip()}


def is_enabled(key: str) -> bool:
    """视觉源是否处于激活状态（未注册的外部推送源 key 也可判定）。"""
    return key not in disabled_sources()


def set_enabled(key: str, enabled: bool) -> None:
    """激活/停用视觉源（持久化到 vision_disabled_sources 配置）。"""
    from core.config import ConfigManager
    disabled = disabled_sources()
    if enabled:
        disabled.discard(key)
    else:
        disabled.add(key)
    ConfigManager.set("vision_disabled_sources", ",".join(sorted(disabled)))
    ConfigManager.save()
    if not enabled:
        get_vision_buffer().sources.pop(key, None)


def all_sources() -> List[VisualSource]:
    sources = dict(_SOURCES)
    for key in get_vision_buffer().sources.keys() | disabled_sources():
        if key.startswith("external:") and key not in sources:
            sources[key] = _PushedSource(key)
    return sorted(sources.values(), key=lambda s: s.key)


def enabled_sources() -> List[VisualSource]:
    """处于激活状态的视觉源（上下文注入/AI 工具的作用范围）。"""
    return [s for s in all_sources() if is_enabled(s.key)]


def pollable_sources() -> List[VisualSource]:
    """支持盯屏轮询的源（含已停用；门控由调用方判定）。"""
    return [s for s in all_sources() if s.poll_interval > 0 and s.can_capture]


# ------------------------------------------------------------------
# 外部推送统一入口（web /api/vision/push 与 http_api 频道共用）
# ------------------------------------------------------------------

async def push_external_frame(
    source: str,
    image_base64: str,
    mime_type: str = "image/png",
    captured_at: Optional[float] = None,
) -> Dict[str, Any]:
    """外部视觉源推送一帧：base64 图片落盘后经缓冲统一入口汇入。

    与本地捕获走相同的判变与注入路径，缓冲中记为 ``external:<source>``。

    Raises:
        ValueError: 非法 source 名 / 不支持的类型 / base64 非法 / 源已停用。
        OverflowError: 图片为空或超过上限。
    """
    import asyncio
    import math
    import re
    import time

    from .external import receive_image

    received_at = time.time()
    if captured_at is not None and (not math.isfinite(captured_at) or not 0 <= captured_at <= received_at + 60):
        raise ValueError("捕获时间须为 Unix 秒，不能超过本机时间一分钟")
    source = source.strip()
    if not re.fullmatch(r"[\w. @-]{1,64}", source) or ".." in source:
        raise ValueError("非法 source 名")
    key = f"external:{source}"
    if not is_enabled(key):
        raise ValueError(f"外部视觉源已停用: {source}")
    buffer = get_vision_buffer()
    arrival_order = buffer.reserve_arrival_order()
    state = buffer.sources.get(key)
    capture = await asyncio.to_thread(
        receive_image, image_base64, mime_type, received_at if captured_at is None else captured_at,
        state.latest.capture if state else None,
    )
    if not is_enabled(key):
        raise ValueError(f"外部视觉源已停用: {source}")
    frame, changed = await buffer.ingest_capture(key, capture, sampled=True, received_at=received_at,
                                                 arrival_order=arrival_order)
    return {
        "ok": True, "path": frame.path, "changed": changed,
        "source": frame.source, "width": frame.width, "height": frame.height,
    }
