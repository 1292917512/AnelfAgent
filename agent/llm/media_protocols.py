"""媒体协议目录。从各能力的活动适配器生成，与请求路由和组件热插拔共享注册状态。"""

from agent.llm.asr_adapters import registered_asr_protocols
from agent.llm.image_adapters import registered_image_protocols
from agent.llm.music_adapters import registered_music_protocols
from agent.llm.speech_adapters import registered_speech_protocols
from agent.llm.video_adapters import registered_video_protocols


def protocol_capabilities() -> dict[str, list[str]]:
    """按协议名列出可用的媒体接口，image 代表图片适配器接口。"""
    result: dict[str, list[str]] = {}
    for capability, names in (
        ("asr", registered_asr_protocols), ("image", registered_image_protocols),
        ("music", registered_music_protocols), ("tts", registered_speech_protocols),
        ("video", registered_video_protocols),
    ):
        for name in names():
            result.setdefault(name, []).append(capability)
    return result
