"""声音能力路由 — 一次性语音合成、音色管理、音乐生成的提供者分发。

能力集合：
- tts：文字转语音（整段合成，产物为音频字节；实时低延迟流式合成走
  agent.tts 注册表，两者互补）
- voice_mgmt：音色复刻/设计/查询/删除
- music：音乐/歌曲生成与歌词创作

内部模型利用：内置 ``models`` 提供者桥接模型配置（llm_clients.json）中
tts/music 类型的模型优先级链；第三方组件经
agent.channel 或 entities._sdk 的 register_sound_provider 挂入同一路由。

模型可见：声音合成与音色操作沿用工具回执，附模型配置 ID 和回退原因。
Token：正常调用增加一个配置 ID，回退时增加脱敏的错误摘要。
缓存：仅影响动态工具结果，不改变前缀。
"""

from __future__ import annotations

from typing import Any

from agent.capabilities import CapabilityNotSupported, CapabilityRouter
from agent.llm.config import ModelType
from agent.llm.media_client import MediaClient
from agent.model_provider import ModelsProvider, media_receipt

CAP_TTS = "tts"
CAP_VOICE_MGMT = "voice_mgmt"
CAP_MUSIC = "music"

_CAPABILITY_MODEL_TYPE = {
    CAP_TTS: ModelType.TTS,
    CAP_VOICE_MGMT: ModelType.TTS,
    CAP_MUSIC: ModelType.MUSIC,
}

SOUND_CAPABILITIES = tuple(_CAPABILITY_MODEL_TYPE)


class ModelsSoundProvider(ModelsProvider):
    """将声音合成、音色管理与音乐创作映射到统一模型接口。"""

    model_types = _CAPABILITY_MODEL_TYPE

    async def _invoke(self, capability: str, **kwargs: Any) -> dict[str, Any]:
        if capability == CAP_TTS:
            audio = await self.models.text_to_speech(
                kwargs["text"], voice=kwargs.get("voice", ""), references=kwargs.get("references"),
                emotion=kwargs.get("emotion", ""), speed=kwargs.get("speed") or None,
                pitch=kwargs.get("pitch") or None, language_boost=kwargs.get("language_boost", ""),
            )
            return media_receipt(audio, audio_bytes=audio.value)
        if capability == CAP_VOICE_MGMT:
            return await self._manage(capability, lambda model, client: self._voice_mgmt(model, client, **kwargs))
        if kwargs["op"] == "generate":
            music = await self.models.generate_music(
                prompt=kwargs.get("prompt", ""), lyrics=kwargs.get("lyrics", ""),
                is_instrumental=bool(kwargs.get("is_instrumental", False)),
            )
            return media_receipt(music, audio_bytes=music.value.audio, extra_info=music.value.extra_info)
        if kwargs["op"] == "lyrics":
            return await self._manage(capability, lambda _model, client: client.generate_lyrics(
                mode=kwargs.get("mode") or "write_full_song", prompt=kwargs.get("prompt", ""),
                lyrics=kwargs.get("lyrics", ""), title=kwargs.get("title", ""),
            ))
        raise CapabilityNotSupported(f"未知音乐操作: {kwargs['op']}")

    async def _voice_mgmt(self, model: str, client: MediaClient, *, op: str, **kwargs: Any) -> dict[str, Any]:
        if op == "clone":
            result = await client.voice_clone(
                kwargs["resolved"], voice_id=kwargs["voice_id"],
                preview_text=kwargs.get("preview_text", ""), model=model,
            )
            return {"voice_id": kwargs["voice_id"], **result}
        if op == "design":
            result = await client.voice_design(
                prompt=kwargs["prompt"], preview_text=kwargs["preview_text"],
                voice_id=kwargs.get("voice_id", ""),
            )
            out: dict[str, Any] = {"voice_id": result.get("voice_id", "")}
            trial = result.get("trial_audio")
            if trial:
                out["trial_audio_bytes"] = trial
            return out
        if op == "list":
            return await client.list_voices(kwargs.get("voice_type") or "all")
        if op == "delete":
            return await client.delete_voice(kwargs["voice_id"], kwargs.get("voice_type") or "voice_cloning")
        raise CapabilityNotSupported(f"未知音色管理操作: {op}")


_router: CapabilityRouter | None = None


def get_sound_router() -> CapabilityRouter:
    """声音能力路由器单例（内部 models 提供者随首次获取注册）。"""
    global _router
    if _router is None:
        _router = ModelsSoundProvider().router(config_key="sound_provider_priority", log_tag="声音")
    return _router


def reset_sound_router() -> None:
    """重置路由器（测试用）。"""
    global _router
    _router = None
