"""MiniMax 同步与异步语音合成、音色管理协议。"""
from __future__ import annotations

from typing import Any, Dict

from agent.llm.adapter_base import AdapterRequest, check_base_resp, host_root
from agent.llm.speech import SpeechAdapter, SpeechParams, TtsAsyncTaskState


class MiniMaxSpeechAdapter(SpeechAdapter):
    """MiniMax 语音协议：t2a_v2 同步合成 + t2a_async_v2 长文本异步 + 音色管理。

    接口挂在网关机根路径，始终从 host 根拼接。
    """

    name = "minimax"
    supports_async = True
    supports_voice_mgmt = True
    _DEFAULT_VOICE = "male-qn-qingse"

    @staticmethod
    def _voice_setting(params: SpeechParams) -> Dict[str, Any]:
        setting: Dict[str, Any] = {"voice_id": params.voice or MiniMaxSpeechAdapter._DEFAULT_VOICE}
        if params.speed is not None:
            setting["speed"] = params.speed
        if params.vol is not None:
            setting["vol"] = params.vol
        if params.pitch is not None:
            setting["pitch"] = params.pitch
        if params.emotion:
            setting["emotion"] = params.emotion
        return setting

    def build_tts_request(self, base_url: str, params: SpeechParams) -> AdapterRequest:
        payload: Dict[str, Any] = {
            "model": params.model,
            "text": params.text,
            "stream": False,
            "voice_setting": self._voice_setting(params),
            "audio_setting": {"format": params.response_format or "mp3"},
            "output_format": "hex",
        }
        if params.language_boost:
            payload["language_boost"] = params.language_boost
        return AdapterRequest(url=f"{host_root(base_url)}/v1/t2a_v2", payload=payload)

    def extract_audio(self, result: Dict[str, Any]) -> bytes:
        check_base_resp(result)
        audio_hex = (result.get("data") or {}).get("audio", "")
        if not audio_hex:
            raise ValueError(f"语音合成响应中无音频数据: {result}")
        return bytes.fromhex(audio_hex)

    # ------------------------------------------------------------------
    # 长文本异步合成
    # ------------------------------------------------------------------

    def build_async_create_request(self, base_url: str, params: SpeechParams) -> AdapterRequest:
        payload: Dict[str, Any] = {
            "model": params.model,
            "text": params.text,
            "voice_setting": self._voice_setting(params),
            "audio_setting": {"format": params.response_format or "mp3"},
        }
        if params.language_boost:
            payload["language_boost"] = params.language_boost
        return AdapterRequest(url=f"{host_root(base_url)}/v1/t2a_async_v2", payload=payload)

    def extract_async_task_id(self, result: Dict[str, Any]) -> str:
        check_base_resp(result)
        return str(result.get("task_id", ""))

    def build_async_query_request(self, base_url: str, task_id: str) -> AdapterRequest:
        return AdapterRequest(
            url=f"{host_root(base_url)}/v1/query/t2a_async_query_v2",
            method="GET",
            params={"task_id": task_id},
        )

    def parse_async_query(self, result: Dict[str, Any]) -> TtsAsyncTaskState:
        check_base_resp(result)
        status = str(result.get("status", "")).lower()
        if status == "success":
            return TtsAsyncTaskState(status="succeeded", file_id=str(result.get("file_id", "")))
        if status in ("failed", "expired"):
            base_resp = result.get("base_resp") or {}
            return TtsAsyncTaskState(
                status="failed",
                error=base_resp.get("status_msg", "") or f"语音合成任务 {status}",
            )
        return TtsAsyncTaskState(status="processing")

    def build_retrieve_request(self, base_url: str, file_id: str) -> AdapterRequest:
        return AdapterRequest(
            url=f"{host_root(base_url)}/v1/files/retrieve",
            method="GET",
            params={"file_id": file_id},
        )

    def extract_download_url(self, result: Dict[str, Any]) -> str:
        check_base_resp(result)
        file_obj = result.get("file") or {}
        return file_obj.get("download_url", "")

    # ------------------------------------------------------------------
    # 音色管理
    # ------------------------------------------------------------------

    def build_upload_request(self, base_url: str, *, purpose: str) -> AdapterRequest:
        return AdapterRequest(
            url=f"{host_root(base_url)}/v1/files/upload",
            params={"purpose": purpose},
        )

    def parse_upload_file_id(self, result: Dict[str, Any]) -> int:
        check_base_resp(result)
        file_id = (result.get("file") or {}).get("file_id")
        if file_id is None:
            raise ValueError(f"文件上传响应中无 file_id: {result}")
        return int(file_id)

    def build_voice_clone_request(
        self, base_url: str, *, file_id: int, voice_id: str,
        preview_text: str = "", model: str = "",
        prompt_file_id: int = 0, prompt_text: str = "",
        need_noise_reduction: bool = False,
        need_volume_normalization: bool = False,
    ) -> AdapterRequest:
        payload: Dict[str, Any] = {
            "file_id": file_id,
            "voice_id": voice_id,
            "need_noise_reduction": need_noise_reduction,
            "need_volume_normalization": need_volume_normalization,
        }
        if prompt_file_id and prompt_text:
            payload["clone_prompt"] = {
                "prompt_audio": prompt_file_id,
                "prompt_text": prompt_text,
            }
        if preview_text:
            payload["text"] = preview_text
            payload["model"] = model or "speech-2.8-hd"
        return AdapterRequest(url=f"{host_root(base_url)}/v1/voice_clone", payload=payload)

    def parse_voice_clone(self, result: Dict[str, Any]) -> Dict[str, Any]:
        check_base_resp(result)
        return {
            "demo_audio": result.get("demo_audio", ""),
            "input_sensitive": result.get("input_sensitive"),
        }

    def build_voice_design_request(
        self, base_url: str, *, prompt: str, preview_text: str, voice_id: str = "",
    ) -> AdapterRequest:
        payload: Dict[str, Any] = {"prompt": prompt, "preview_text": preview_text}
        if voice_id:
            payload["voice_id"] = voice_id
        return AdapterRequest(url=f"{host_root(base_url)}/v1/voice_design", payload=payload)

    def parse_voice_design(self, result: Dict[str, Any]) -> Dict[str, Any]:
        check_base_resp(result)
        trial_hex = result.get("trial_audio", "")
        return {
            "voice_id": result.get("voice_id", ""),
            "trial_audio": bytes.fromhex(trial_hex) if trial_hex else b"",
        }

    def build_get_voice_request(self, base_url: str, *, voice_type: str) -> AdapterRequest:
        return AdapterRequest(
            url=f"{host_root(base_url)}/v1/get_voice",
            payload={"voice_type": voice_type or "all"},
        )

    def parse_get_voice(self, result: Dict[str, Any]) -> Dict[str, Any]:
        check_base_resp(result)
        return {
            "system_voice": result.get("system_voice", []),
            "voice_cloning": result.get("voice_cloning", []),
            "voice_generation": result.get("voice_generation", []),
        }

    def build_delete_voice_request(
        self, base_url: str, *, voice_type: str, voice_id: str,
    ) -> AdapterRequest:
        return AdapterRequest(
            url=f"{host_root(base_url)}/v1/delete_voice",
            payload={"voice_type": voice_type, "voice_id": voice_id},
        )

    def parse_delete_voice(self, result: Dict[str, Any]) -> Dict[str, Any]:
        check_base_resp(result)
        return {
            "voice_id": result.get("voice_id", ""),
            "created_time": result.get("created_time", ""),
        }
