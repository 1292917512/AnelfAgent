"""语音协议公共契约、请求参数和异步任务状态。"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from agent.llm.adapter_base import AdapterRequest


@dataclass(slots=True)
class SpeechParams:
    """一次语音合成的参数集合（适配器按协议取用）。"""

    model: str
    text: str
    voice: str = ""
    response_format: str = "mp3"
    emotion: str = ""
    speed: Optional[float] = None
    vol: Optional[float] = None
    pitch: Optional[int] = None
    language_boost: str = ""
    references: Optional[List[Dict[str, str]]] = None
    extra_body: Dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class TtsAsyncTaskState:
    """归一化的异步语音任务状态。"""

    status: str  # processing / succeeded / failed
    file_id: str = ""
    error: str = ""


class SpeechAdapter(ABC):
    """语音协议适配器基类。"""

    name: str = ""
    supports_async: bool = False
    supports_voice_mgmt: bool = False
    binary_response: bool = False  # True 表示合成接口直接返回音频字节流（非 JSON）
    pcm_stream_rate: int = 0  # 原生流式 PCM16 的采样率；其余协议从完整 WAV 读取实际格式

    @abstractmethod
    def build_tts_request(self, base_url: str, params: SpeechParams) -> AdapterRequest:
        """构建同步语音合成请求。"""

    def extract_audio(self, result: Dict[str, Any]) -> bytes:
        """从 JSON 合成响应提取音频字节（binary_response=True 的协议不经过此方法）。"""
        raise NotImplementedError(f"语音协议 '{self.name}' 不支持 JSON 音频解析")

    def extract_audio_url(self, result: Dict[str, Any]) -> str:
        """从 JSON 合成响应提取音频下载地址；协议返回内联音频时返回空串。"""
        return ""

    # ------------------------------------------------------------------
    # 长文本异步合成（可选）
    # ------------------------------------------------------------------

    def build_async_create_request(self, base_url: str, params: SpeechParams) -> AdapterRequest:
        """构建异步合成任务创建请求；协议未实现时默认不支持。"""
        raise NotImplementedError(f"语音协议 '{self.name}' 不支持异步合成")

    def extract_async_task_id(self, result: Dict[str, Any]) -> str:
        """从异步创建响应提取任务 ID。"""
        raise NotImplementedError(f"语音协议 '{self.name}' 不支持异步合成")

    def build_async_query_request(self, base_url: str, task_id: str) -> AdapterRequest:
        """构建异步任务查询请求。"""
        raise NotImplementedError(f"语音协议 '{self.name}' 不支持异步合成")

    def parse_async_query(self, result: Dict[str, Any]) -> TtsAsyncTaskState:
        """解析异步任务查询响应为归一化状态。"""
        raise NotImplementedError(f"语音协议 '{self.name}' 不支持异步合成")

    def build_retrieve_request(self, base_url: str, file_id: str) -> AdapterRequest:
        """构建文件下载地址获取请求（按 file_id 换取下载 URL 的协议使用）。"""
        raise NotImplementedError(f"语音协议 '{self.name}' 不支持文件检索")

    def extract_download_url(self, result: Dict[str, Any]) -> str:
        """从文件检索响应提取下载 URL。"""
        raise NotImplementedError(f"语音协议 '{self.name}' 不支持文件检索")

    # ------------------------------------------------------------------
    # 音色管理（可选）
    # ------------------------------------------------------------------

    def build_upload_request(self, base_url: str, *, purpose: str) -> AdapterRequest:
        """构建文件上传请求（音色复刻参考音频，multipart 发送）。

        url 为上传端点；params 作为 multipart 表单字段；协议未实现时默认不支持。
        """
        raise NotImplementedError(f"语音协议 '{self.name}' 不支持文件上传")

    def parse_upload_file_id(self, result: Dict[str, Any]) -> int:
        """从文件上传响应提取 file_id。"""
        raise NotImplementedError(f"语音协议 '{self.name}' 不支持文件上传")

    def build_voice_clone_request(
        self, base_url: str, *, file_id: int, voice_id: str,
        preview_text: str = "", model: str = "",
        prompt_file_id: int = 0, prompt_text: str = "",
        need_noise_reduction: bool = False,
        need_volume_normalization: bool = False,
    ) -> AdapterRequest:
        """构建音色复刻请求；协议未实现时默认不支持。"""
        raise NotImplementedError(f"语音协议 '{self.name}' 不支持音色复刻")

    def parse_voice_clone(self, result: Dict[str, Any]) -> Dict[str, Any]:
        """解析音色复刻响应。"""
        raise NotImplementedError(f"语音协议 '{self.name}' 不支持音色复刻")

    def build_voice_design_request(
        self, base_url: str, *, prompt: str, preview_text: str, voice_id: str = "",
    ) -> AdapterRequest:
        """构建音色设计请求；协议未实现时默认不支持。"""
        raise NotImplementedError(f"语音协议 '{self.name}' 不支持音色设计")

    def parse_voice_design(self, result: Dict[str, Any]) -> Dict[str, Any]:
        """解析音色设计响应（含 voice_id 与试听音频字节）。"""
        raise NotImplementedError(f"语音协议 '{self.name}' 不支持音色设计")

    def build_get_voice_request(self, base_url: str, *, voice_type: str) -> AdapterRequest:
        """构建音色查询请求；协议未实现时默认不支持。"""
        raise NotImplementedError(f"语音协议 '{self.name}' 不支持音色查询")

    def parse_get_voice(self, result: Dict[str, Any]) -> Dict[str, Any]:
        """解析音色查询响应。"""
        raise NotImplementedError(f"语音协议 '{self.name}' 不支持音色查询")

    def build_delete_voice_request(
        self, base_url: str, *, voice_type: str, voice_id: str,
    ) -> AdapterRequest:
        """构建音色删除请求；协议未实现时默认不支持。"""
        raise NotImplementedError(f"语音协议 '{self.name}' 不支持音色删除")

    def parse_delete_voice(self, result: Dict[str, Any]) -> Dict[str, Any]:
        """解析音色删除响应。"""
        raise NotImplementedError(f"语音协议 '{self.name}' 不支持音色删除")
