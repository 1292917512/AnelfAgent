"""实时语音 AI 工具面：通话状态查询。

语音的呈现形态归频道：AI 统一经 send_message 发消息，通话中的会话由
出口层自动 TTS 播报（用户说话中不插播，消息仍以文字送达）。本模块
只保留状态查询；通话入口在工作区（频道实时形态）。

模型按当前会话查询收音、转写与浏览器播完回执，不展示连接标识或逐帧内容。
Token 开销约 100 至 180 个，随状态查询产生。
缓存仅涉及工具结果，不改稳定前缀。
"""

from __future__ import annotations

import json
from typing import Any

from core.config import get_config
from core.conversation_scope import current_scope
from core.tool_errors import error_from_exception
from core.tool_registry import deferred_tool

from .engine import get_realtime_engine


def _dump(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, default=str)


@deferred_tool(group="voice", tags=["always"], concurrency_safe=True)
async def realtime_status() -> str:
    """查看实时语音通话状态：活跃会话/状态（收听/思考/说话）/端点档位/默认音色。

    通话中你发的消息会自动以语音播出（send_message 即可，无需专用工具）。
    """
    try:
        from agent.tts.voice import realtime_preset, realtime_voice

        engine = get_realtime_engine()
        scope = current_scope()
        status = engine.status()
        session = (engine.active_session() if scope == "_global" and status["sessions"] == 1
                   else engine.session_for_scope(scope))
        preset = realtime_preset()
        return _dump({
            "sessions": status["sessions"],
            "endpoint": status["endpoint"],
            "current_call": {
                "state": session.state.value, "call_mode": session.call_mode.value,
                "connected": session.connected, "user_speaking": session.receiving_voice,
                "finalizing": len(session.finalizers), "awaiting_playback": session.receipt is not None,
                "last_playback": session.last_playback,
            } if session else None,
            "mode": get_config("realtime_mode", "cascade"),
            "barge_in": get_config("realtime_barge_in", True),
            "enabled": get_config("realtime_enabled", True),
            "default_voice": realtime_voice(),
            "voice_preset": preset.name if preset else "",
            "last_say_error": session.last_say_error if session else "",
            "note": "confirmed 表示浏览器播完，sent 表示旧客户端已下发。均无法判断对方是否听见。",
        })
    except Exception as e:
        return error_from_exception(e, action="查看实时语音状态")
