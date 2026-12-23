"""实时通话上下文注入 — 通话进行期间向 volatile 层同步频道实时状态。

模型看到通话模式、收音、转写和播放进度，自行决定是否插入回应及回应长短。
Token 开销仅在通话中约 80 至 140 个，不含逐帧电平、音频或重复字幕。
缓存仅更新 volatile 动态区，不改稳定前缀。
"""

from __future__ import annotations

from core.context_provider import context_provider

from .engine import get_realtime_engine


@context_provider(
    name="realtime_call", priority=15, max_tokens=220,
    group="voice", inject_key="realtime_context_inject",
)
class RealtimeCallProvider:
    """只给出连接与声音的现状，回复时机由 Anelf 决定。"""

    async def provide(self, scope: str):
        engine = get_realtime_engine()
        session = engine.session_for_scope(scope)
        if session is None or session.closed:
            return None
        state = {
            "listening": "收听中",
            "thinking": "思考中（本轮回复生成中）",
            "speaking": "播报中",
        }.get(session.state.value, session.state.value)
        if not session.connected:
            state = "断线等待重连"
        elif session.receiving_voice:
            state = "用户正在说话" if not session.ptt_active else "用户按住说话中"
        elif session.receipt:
            state = "音频已下发，等待浏览器播完"
        elif session.finalizers and session.state.value == "listening":
            state = "语音定稿中"
        playback = "上一段语音未完整确认。" if session.last_playback in {
            "incomplete", "disconnected", "failed", "empty",
        } else ""
        from core.context_provider import ProviderSnapshot

        return ProviderSnapshot(
            f"[实时通话] 频道={session.delivery.adapter_key} 会话={scope} "
            f"模式={session.call_mode.value} 状态={state}。{playback}"
            "send_message 发往本会话的消息会自动以语音播出，文字保留在聊天记录。"
            "用户说话期间只发文字。可按对话需要决定是否先回应或稍后一起说明。")
