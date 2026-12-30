"""原生实时语音客户端协议 — 提供方直连音频通道的统一抽象。

cascade 之外的第二种实时形态：提供方云端直接吃麦克风流、直接产回复
音频流（语音到语音一跳直达，延迟最低；人格/记忆不经思维链路，由
提供方的会话指令注入）。核心层只定义客户端协议与事件模型，各方言
（openai.py / gemini.py / qwen.py）各自实现协议细节。

事件模型（NativeEvent）：
- audio：回复音频块（PCM16，sample_rate 随块声明）；
- transcript：转写文本（role=user/assistant，final 区分定稿）；
- speech_started：提供方检测到用户开口（barge-in 信号，引擎据此打断）；
- turn_complete：一轮回复结束；
- tool_calls / tool_cancel：同一轮的完整函数请求和取消，永不把模型生成的参数当作用户原话；
- error：通道错误（引擎降级/重连判定用）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, AsyncIterator, Protocol, runtime_checkable


@dataclass(frozen=True, slots=True)
class NativeFunction:
    name: str
    call_id: str
    empty_arguments: bool


ToolReplies = list[tuple[NativeFunction, dict[str, Any]]]


@runtime_checkable
class DesktopTransport(Protocol):
    """能区分本地按键轮次并返回原生函数结果的可选协议。"""

    desktop_tools: bool

    def bind_input(self, turn_id: int) -> None: ...
    async def send_tool_results(self, results: ToolReplies, *, resume: bool) -> None: ...


@dataclass(slots=True)
class NativeEvent:
    """原生实时通道事件。"""

    kind: str
    """audio | transcript | speech_started | turn_complete | tool_calls | tool_cancel | error"""
    pcm: bytes = b""
    sample_rate: int = 24000
    role: str = ""
    text: str = ""
    final: bool = False
    message: str = ""
    input_turn: int = 0
    calls: tuple[NativeFunction, ...] = ()
    cancelled: tuple[str, ...] = ()


@runtime_checkable
class NativeRealtimeClient(Protocol):
    """原生实时语音客户端接口（一次会话一个实例）。"""

    input_rate: int
    """客户端期望的麦克风 PCM16 采样率（引擎据此重采样喂入）。"""

    async def connect(self, *, manual: bool = False) -> None:
        """收到提供方的初始化确认后才能收音。manual 为按键划分轮次。"""
        ...

    async def update_mode(self, *, manual: bool) -> bool:
        """在线切换断句方式。需要重建连接时返回 False。"""
        ...

    async def begin_input(self) -> None:
        """有效按键输入的第一块音频即将发送。"""
        ...

    async def send_audio(self, pcm: bytes) -> None:
        """喂入一块麦克风 PCM16（采样率须为 input_rate）。"""
        ...

    async def end_input(self) -> None:
        """提交一次已发送的按键输入。"""
        ...

    def events(self) -> AsyncIterator[NativeEvent]:
        """通道事件流（连接存活期间持续产出）。"""
        ...

    async def interrupt(self) -> None:
        """按键插话时停止当前回复生成。"""
        ...

    async def close(self) -> None:
        """关闭通道（幂等）。"""
        ...


def provider_credentials(*, openai: bool) -> tuple[str, str]:
    """从模型供应商配置取实时通道凭据 (api_key, base_url)。

    openai=True 取 OpenAI 凭据（OpenAI Realtime），否则取 Gemini 凭据
    （Gemini Live）；无匹配供应商返回 ("", "")（调用方判定不可用）。
    """
    from .connection import key_for_endpoint

    base = "https://api.openai.com" if openai else "https://generativelanguage.googleapis.com"
    key = key_for_endpoint(base)
    return (key, base) if key else ("", "")
