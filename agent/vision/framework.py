"""视觉源组件框架 — 核心视觉能力的可插拔来源注册表。

组件经频道或实体 SDK 的 open_vision_stream 提供图片字节。
有定位、局部取景等特殊能力的设备可实现 VisualSource。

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

import asyncio
import math
import re
import time
from typing import Any, Dict, List, Literal, Optional, TypedDict

from core.config import ConfigManager, get_config
from core.registration import belongs_to, record_mapping

from .buffer import VisionFrame, get_vision_buffer
from .capture import CapturedFrame, ScreenReadback

_SOURCES: Dict[str, "VisualSource"] = {}


class VisionReceipt(TypedDict):
    """推帧成功时返回的原图位置、来源、尺寸和内容变化。"""

    ok: Literal[True]
    source: str
    path: str
    changed: bool
    width: int
    height: int


class VisualSource:
    """视觉源组件基类（声明类属性即接入框架）。"""

    key: str = ""
    """源全局唯一标识（小写英文；外部推送源的 key 为 external:<name>）。"""
    display_name: str = ""
    description: str = ""
    poll_interval: float = 0.0
    """轮询型标记（>0 即支持盯屏轮询，间隔由 watcher 统一控制）。"""
    can_capture: bool = True
    """是否支持即时取帧（外部推送源为 False——帧只能由外部推入）。"""

    owner_module: str = ""
    """经公共接口代注册时使用调用方模块，默认按具体组件类归属。"""

    async def capture(self) -> Optional[CapturedFrame]:
        """即时取帧（零/轻 I/O 到允许 I/O 均可，由调用方在线程/任务中调度）。"""
        return None

    async def capture_view(self, monitor: int | None, region: tuple[int, int, int, int] | None,
                           active_window: bool, *, expected: ScreenReadback | None = None) -> Optional[CapturedFrame]:
        """按需选择屏幕或窗口，不支持时不能悄悄退回整幅画面。"""
        raise ValueError("此视觉源不支持指定显示器或局部取景")


class _PushedSource(VisualSource):
    """推送源只从帧缓冲和停用清单派生，无需设备注册或额外生命周期。"""

    description = "外部推送画面"
    can_capture = False

    def __init__(self, key: str) -> None:
        self.key = key
        self.display_name = key.removeprefix("external:")


def _owner(source: VisualSource) -> str:
    return getattr(source, "owner_module", "") or type(source).__module__


def register_source(source: VisualSource) -> None:
    """注册视觉源组件实例（同 key 覆盖）。"""
    if not source.key:
        raise ValueError(f"{type(source).__name__} 缺少 key 声明")
    record_mapping(_SOURCES, source.key, owner=_owner(source))
    if source.key in _SOURCES and _SOURCES[source.key] is not source:
        unregister_source(source.key)
    _SOURCES[source.key] = source


def unregister_source(key: str) -> None:
    from .watcher import get_vision_watcher

    _SOURCES.pop(key, None)
    get_vision_buffer().discard(key)
    get_vision_watcher().forget(key)


def unregister_sources_by_module(module: str) -> None:
    """仅回收指定模块及其子模块提供的源，包含 SDK 代建的推流源。"""
    for key, source in list(_SOURCES.items()):
        if belongs_to(_owner(source), module):
            unregister_source(key)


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


def _on_source_config(key: str, _value: object) -> None:
    """工具、配置中心和配置热更新共用撤销逻辑。"""
    if key != "vision_disabled_sources":
        return
    from .watcher import get_vision_watcher

    for source in disabled_sources():
        get_vision_buffer().discard(source)
        get_vision_watcher().forget(source)


def bind_source_config() -> None:
    """在运行时初始化或单独使用源控制接口时绑定监听，配置重置后可重复绑定。"""
    ConfigManager.add_listener("vision_disabled_sources", _on_source_config)


def set_enabled(key: str, enabled: bool) -> None:
    """激活/停用视觉源（持久化到 vision_disabled_sources 配置）。"""
    from agent.config import save_config_value

    bind_source_config()
    disabled = disabled_sources()
    if (key not in disabled) == enabled:
        return
    if enabled:
        disabled.discard(key)
    else:
        disabled.add(key)
    save_config_value("vision_disabled_sources", ",".join(sorted(disabled)))


def all_sources(*, disabled: set[str] | None = None) -> List[VisualSource]:
    sources = dict(_SOURCES)
    for key in get_vision_buffer().sources.keys() | (disabled_sources() if disabled is None else disabled):
        if key.startswith("external:") and key not in sources:
            sources[key] = _PushedSource(key)
    return sorted(sources.values(), key=lambda s: s.key)


def enabled_sources() -> List[VisualSource]:
    """处于激活状态的视觉源（上下文注入/AI 工具的作用范围）。"""
    disabled = disabled_sources()
    return [s for s in all_sources(disabled=disabled) if s.key not in disabled]


def pollable_sources() -> List[VisualSource]:
    """支持盯屏轮询的源（含已停用；门控由调用方判定）。"""
    return [s for s in all_sources() if s.poll_interval > 0 and s.can_capture]


async def capture_source(
    source: VisualSource, *, sampled: bool = False, monitor: int | None = None,
    region: tuple[int, int, int, int] | None = None, active_window: bool = False,
    expected: ScreenReadback | None = None,
) -> tuple[VisionFrame, bool] | None:
    """主动观察和监视走同一取帧流程，停用或更换期间返回的画面作废。"""
    key = source.key
    if get_source(key) is not source or not is_enabled(key):
        return None
    buffer = get_vision_buffer()
    pending = buffer.track(key)
    if monitor is not None or region is not None or active_window or expected is not None:
        frame = await source.capture_view(monitor, region, active_window, expected=expected)
    else:
        frame = await source.capture()
    if frame is None or pending.revoked or get_source(key) is not source or not is_enabled(key):
        return None
    if key == "screen" and buffer.screen_binding:
        if frame.window_binding != buffer.screen_binding:
            raise PermissionError("当前屏幕源不支持独立窗口捕获")
        buffer.screen_binding.require(frame.window)
    return await buffer.ingest_capture(key, frame, sampled=sampled)


async def vision_ingest_frame(path: str, source: str, *, width: int = 0, height: int = 0,
                              captured_at: float | None = None) -> tuple[VisionFrame, bool]:
    """已有文件型组件的兼容入口，直播组件优先使用 open_vision_stream。"""
    name = validate_source_name(source.removeprefix("external:"))
    if source not in (name, f"external:{name}") or source == "screen":
        raise ValueError("文件入口不能写入本机屏幕或受管组件，请使用源自己的推送接口")
    if not is_enabled(source):
        raise ValueError(f"视觉源已停用: {source}")
    return await get_vision_buffer().ingest(
        path, source, width=width, height=height, captured_at=captured_at,
    )


def resolve_screen_frame(frame_ref: str | None) -> CapturedFrame | None:
    """按引用取得本机原帧。仅旧版绝对坐标显式传 None 时使用最近一次观察。"""
    if get_source("screen") is None or not is_enabled("screen"):
        return None
    buffer = get_vision_buffer()
    if frame_ref is None:
        state = buffer.sources.get("screen")
        return state.latest.screen_capture if state else None
    return buffer.screen_capture_for(frame_ref)


def validate_source_name(name: str) -> str:
    """校验单段名称，禁止分隔符伪造命名空间、配置项或上下文标签。"""
    name = name.strip()
    if not re.fullmatch(r"[\w. @-]{1,64}", name) or ".." in name:
        raise ValueError("非法 source 名")
    return name


async def prepare_image(key: str, image: str | bytes, mime_type: str, captured_at: float) -> CapturedFrame:
    """组件和 HTTP 共用解码与同源文件复用，阻塞操作移出主循环。"""
    from .external import receive_image

    state = get_vision_buffer().sources.get(key)
    return await asyncio.to_thread(
        receive_image, image, mime_type, captured_at, state.latest.capture if state else None,
        temporary=not key.startswith("external:"),
    )


async def push_external_frame(
    source: str, image_base64: str, mime_type: str = "image/png", captured_at: float | None = None,
) -> Dict[str, Any]:
    """HTTP/WS 仅写入 external 命名空间，不能冒充本机设备或扩展。"""
    key = f"external:{validate_source_name(source)}"
    result = await push_image(key, image_base64, mime_type, captured_at)
    if result is None:
        raise ValueError(f"外部视觉源已停用: {source}")
    return dict(result)


async def push_image(key: str, image: str | bytes, mime_type: str, captured_at: float | None,
                     *, owner: VisualSource | None = None, stream_session: str = "") -> VisionReceipt | None:
    """提交已授权的图像。异步解码结束后重新核验源身份，防止旧流写入重开的房间。"""
    received_at = time.time()
    if captured_at is None:
        captured_at = received_at
    if not math.isfinite(captured_at) or not 0 <= captured_at <= received_at + 60:
        raise ValueError("捕获时间须为 Unix 秒，不能超过本机时间一分钟")
    if not is_enabled(key) or (owner is not None and get_source(key) is not owner):
        return None
    buffer = get_vision_buffer()
    pending = buffer.track(key)
    arrival_order = buffer.reserve_arrival_order()
    capture = await prepare_image(key, image, mime_type, captured_at)
    capture.stream_session = stream_session
    capture.read_started_at = None
    if pending.revoked or not is_enabled(key) or (owner is not None and get_source(key) is not owner):
        return None
    frame, changed = await buffer.ingest_capture(key, capture, sampled=True, received_at=received_at,
                                                 arrival_order=arrival_order)
    return {
        "ok": True, "path": frame.path, "changed": changed,
        "source": frame.source, "width": frame.width, "height": frame.height,
    }
