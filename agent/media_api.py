"""频道和实体共用的进程内媒体扩展接口。

模型看到：视觉输入走现有源目录、看图工具与动态上下文，媒体提供者走已有能力路由。
Token：扩展注册不注入工具或提示词，只有实际读取的内容进入结果。
缓存：注册信息与实时画面分离，不改动稳定前缀。
"""

from __future__ import annotations

from agent.capabilities import CapabilityNotSupported, CapabilityProvider, ProviderUnavailable
from agent.vision.capture import CapturedFrame, frame_cells
from agent.vision.framework import (
    VisionReceipt,
    VisualSource,
    get_source,
    push_external_frame,
    register_source,
    resolve_screen_frame,
    unregister_source,
    unregister_sources_by_module,
    validate_source_name,
    vision_ingest_frame,
)
from agent.vision.inputs import FrameReader, VisionStream
from core.registration import caller_module

__registration_bridge__ = True

__all__ = [
    "CapabilityNotSupported", "CapabilityProvider", "ProviderUnavailable",
    "CapturedFrame", "VisualSource", "FrameReader", "VisionStream", "VisionReceipt", "frame_cells",
    "register_vision_source", "unregister_vision_source", "open_vision_stream", "push_external_frame",
    "vision_ingest_frame", "vision_look", "resolve_screen_frame",
    "register_visual_provider", "unregister_visual_provider",
    "register_sound_provider", "unregister_sound_provider",
]


def _component_module() -> str:
    """同一频道或实体的不同文件共用归属，类实现可来自共享依赖。"""
    module = caller_module()
    if module.startswith(("channels.", "entities.")):
        return ".".join(module.split(".", 2)[:2])
    return module


def register_vision_source(source: VisualSource) -> None:
    """登记自定义设备源。命名空间由推流接口管理，设备使用单段稳定名称。"""
    if source.key != validate_source_name(source.key):
        raise ValueError("视觉源名称不能包含首尾空格")
    owner = _component_module()
    previous = get_source(source.key)
    if previous is not None and previous.owner_module != owner:
        raise ValueError(f"视觉源名称已占用: {source.key}")
    source.owner_module = owner
    register_source(source)


def unregister_vision_source(key: str) -> None:
    """仅移除当前组件声明的设备，直播流通过各自句柄关闭。"""
    source = get_source(key)
    if source is not None and not isinstance(source, VisionStream) and source.owner_module == _component_module():
        unregister_source(key)


def open_vision_stream(name: str, *, display_name: str = "", mime_type: str = "image/jpeg",
                       read: FrameReader | None = None) -> VisionStream:
    """为本组件打开画面源，支持逐帧推送和按需取帧。重开同名源替换旧流。

    Args:
        name: 组件内稳定的局部名，例如 room-42。框架自动附上组件身份。
        display_name: 展示名，缺省用局部名。
        mime_type: 静态图片编码，支持 JPEG、PNG、WebP。
        read: 可选的异步取帧函数，返回图片字节或 None。仅主动观察或开启监视时调用。
    """
    owner = _component_module()
    package, _, module = owner.partition(".")
    kind = {"channels": "channel", "entities": "entity"}.get(package, "component")
    component = module.partition(".")[0] if kind != "component" else owner
    return VisionStream(f"{kind}:{component}", name, owner=owner, display_name=display_name,
                        mime_type=mime_type, read=read)


async def vision_look(source: str = "screen", *, monitor: int | None = None,
                      region: list[int] | None = None, active_window: bool = False,
                      expected: CapturedFrame | None = None) -> str:
    """主动观察指定视觉源，返回多模态工具回执。"""
    from agent.vision.tools import look
    return await look(source, monitor, region, active_window, expected=expected)


def register_visual_provider(provider: CapabilityProvider) -> None:
    """提供图片或视频理解、图像生成或编辑、视频生成。"""
    from agent.vision.capabilities import get_visual_router
    get_visual_router().register(provider, owner=_component_module())


def unregister_visual_provider(name: str) -> None:
    from agent.vision.capabilities import get_visual_router
    get_visual_router().unregister(name, owner=_component_module())


def register_sound_provider(provider: CapabilityProvider) -> None:
    """提供整段语音合成、音色管理或音乐生成。"""
    from agent.audio.capabilities import get_sound_router
    get_sound_router().register(provider, owner=_component_module())


def unregister_sound_provider(name: str) -> None:
    from agent.audio.capabilities import get_sound_router
    get_sound_router().unregister(name, owner=_component_module())


def unregister_media_components(module: str) -> None:
    """停止或卸载扩展时按模块归属移除视觉源和能力提供者。"""
    from agent.audio.capabilities import get_sound_router
    from agent.vision.capabilities import get_visual_router

    unregister_sources_by_module(module)
    get_visual_router().unregister_by_module(module)
    get_sound_router().unregister_by_module(module)
