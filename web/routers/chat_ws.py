"""聊天 WebSocket 端点 — 双向实时通道（桌面壳/新客户端的统一入口）。

协议（envelope）：
- 客户端→服务端：文本帧 JSON ``{"action": ..., "request_id"?: ...}``；
  二进制帧仅承载麦克风 PCM（帧头格式见 core/audio_frames）；
- 服务端→客户端：``{"type": ..., ...}`` 数据帧（事件名与 SSE 帧一致，
  两种传输共享 realtime_hub 同一事件面）+ ``{"type": "status",
  "message": {"code", "details"}}`` 结构化错误帧；
- request_id 关联：每个请求类 action 的 ack/status 帧回带请求方 id
  （多窗口下 ack 到达的窗口不一定是请求方）；
- 连接仲裁：client=desktop 单槽位"最新连接赢"（重连/多开防双写），
  失势连接收 CONNECTION_SUPERSEDED 状态帧后关闭；client=web 多开不踢。

action 清单（v1）：ping / send_message / interrupt / ui_answer /
ui_state_report / voice_start / voice_end；音频会话别名
start_session(input_type=audio) / end_session。

鉴权：本端点在 WebSocket 握手时自行校验，使用与 HTTP 面同一
token 体系（cookie _anelf_token 或 ?token= 查询参数）。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, Optional

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from core import realtime_hub
from core.audio_frames import ALLOWED_SAMPLE_RATES, AudioFrameError, decode_audio_frame
from core.log import log
from services.activity_stream import ActivityStreamEncoder

router = APIRouter(prefix="/chat", tags=["chat-ws"])

_LOG_TAG = "ChatWS"

# 结构化错误码（封闭集，前端分支依据；新增码需同步文档）
ERR_UNAUTHORIZED = "UNAUTHORIZED"
ERR_UNKNOWN_ACTION = "UNKNOWN_ACTION"
ERR_INVALID_PAYLOAD = "INVALID_PAYLOAD"
ERR_BAD_AUDIO_FRAME = "BAD_AUDIO_FRAME"
ERR_VOICE_SESSION_BUSY = "VOICE_SESSION_BUSY"
ERR_CONNECTION_SUPERSEDED = "CONNECTION_SUPERSEDED"
ERR_RUNTIME_NOT_READY = "RUNTIME_NOT_READY"
ERR_SERVER_ERROR = "SERVER_ERROR"

# client=desktop 的单槽位连接（kind → (connection_id, websocket)）
_desktop_slot: Dict[str, Any] = {}


def _is_droppable_frame(item: Dict[str, Any]) -> bool:
    """语音会话下行帧的可丢判定：音频帧与 partial 是实时展示帧（丢旧保新
    无状态损失）；状态/定稿/错误帧不可丢（丢了前端永远停在旧状态）。"""
    return bool(item.get("__audio__")) or item.get("event") == "rt_partial"


def _status(code: str, details: str, request_id: Optional[str] = None) -> Dict[str, Any]:
    frame: Dict[str, Any] = {"type": "status", "message": {"code": code, "details": details}}
    if request_id:
        frame["request_id"] = request_id
    return frame


def _check_auth(websocket: WebSocket) -> bool:
    """与 HTTP 面同一密码体系：cookie 或 ?token= 任一命中即放行（未设密码全放行）。"""
    from web.server import AuthConfigurationError, _load_auth_password, _make_token
    try:
        password = _load_auth_password()
    except AuthConfigurationError:
        return False
    if not password:
        return True
    token = websocket.query_params.get("token") or websocket.cookies.get("_anelf_token", "")
    return token == _make_token(password)


@router.websocket("/ws")
async def chat_ws(websocket: WebSocket) -> None:
    if not _check_auth(websocket):
        await websocket.close(code=4401)
        return

    client_kind = websocket.query_params.get("client", "web")
    if client_kind not in ("web", "desktop"):
        client_kind = "web"
    user_id = websocket.query_params.get("user_id", "web_user")
    user_name = websocket.query_params.get("user_name", "用户")
    chat_id = websocket.query_params.get("chat_id", "")

    await websocket.accept()
    sub = realtime_hub.subscribe(client_kind=client_kind)
    conn_id = sub.connection_id

    # desktop 单槽位仲裁：新连接顶掉旧连接（防重连/多开双写）
    if client_kind == "desktop":
        old = _desktop_slot.get("desktop")
        if old is not None and old[0] != conn_id:
            try:
                await old[1].send_json(_status(
                    ERR_CONNECTION_SUPERSEDED, "新的桌面客户端已接管连接",
                ))
                await old[1].close(code=4000)
            except Exception:
                pass
        _desktop_slot["desktop"] = (conn_id, websocket)

    downstream = asyncio.create_task(
        _pump_downstream(websocket, sub), name=f"chat_ws.down.{conn_id}",
    )
    try:
        await _pump_upstream(websocket, conn_id, sub, user_id, user_name, chat_id)
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        log(f"WS 上行泵异常: {exc}", "DEBUG", tag=_LOG_TAG)
    finally:
        downstream.cancel()
        realtime_hub.unsubscribe(sub)
        if _desktop_slot.get("desktop", (None, None))[0] == conn_id:
            _desktop_slot.pop("desktop", None)
        from services.voice import get_voice_service
        await get_voice_service().drop_connection(conn_id)


async def _pump_downstream(websocket: WebSocket, sub: realtime_hub.Subscriber) -> None:
    """枢纽事件 → WS 数据帧（{"type": 事件名, ...}；事件面与 SSE 一致）。

    dead 判定带超时轮询：判死后不再有新帧入队，阻塞在 queue.get() 上
    会永远等不到——30s 无帧即复查 dead/连接活性。
    """
    encoder = ActivityStreamEncoder()
    try:
        while True:
            if sub.dead:
                await websocket.send_json(_status(
                    ERR_SERVER_ERROR, "事件积压超限，连接重置（请重连后重同步）",
                ))
                await websocket.close(code=1013)
                return
            try:
                async with asyncio.timeout(30):
                    raw = await sub.queue.get()
            except TimeoutError:
                continue  # 回到循环头复查 dead/连接状态
            event = encoder.encode(raw)
            # 下行音频帧（实时语音）：二进制 PCM 帧直发（audio_chunk 数据面）
            if event.get("__audio__"):
                from core.audio_frames import encode_audio_frame
                await websocket.send_bytes(
                    encode_audio_frame(event["pcm"], int(event["rate"])))
                continue
            payload = {k: v for k, v in event.items() if k != "event"}
            await websocket.send_json({"type": event.get("event", "message"), **payload})
    except (WebSocketDisconnect, RuntimeError, asyncio.CancelledError):
        return
    except Exception as exc:
        log(f"WS 下行泵异常: {exc}", "DEBUG", tag=_LOG_TAG)


async def _pump_upstream(
    websocket: WebSocket,
    conn_id: str,
    sub: realtime_hub.Subscriber,
    user_id: str,
    user_name: str,
    chat_id: str,
) -> None:
    """WS 帧 → action 分发（文本帧 JSON 控制面 / 二进制帧音频数据面）。"""
    while True:
        message = await websocket.receive()
        if message.get("type") == "websocket.disconnect":
            raise WebSocketDisconnect(message.get("code", 1000))
        if message.get("bytes") is not None:
            await _handle_binary(websocket, conn_id, message["bytes"])
            continue
        text = message.get("text")
        if text is None:
            continue
        try:
            frame = json.loads(text)
        except ValueError:
            await websocket.send_json(_status(ERR_INVALID_PAYLOAD, "文本帧必须是 JSON"))
            continue
        if not isinstance(frame, dict):
            await websocket.send_json(_status(ERR_INVALID_PAYLOAD, "帧必须是 JSON 对象"))
            continue
        await _dispatch(websocket, conn_id, sub, frame, user_id, user_name, chat_id)


async def _handle_binary(websocket: WebSocket, conn_id: str, data: bytes) -> None:
    """二进制帧 = 音频数据面（PCM 帧）；坏帧只丢帧不关连接。"""
    try:
        frame = decode_audio_frame(data)
        from services.voice import get_voice_service
        await get_voice_service().accept_frame(conn_id, frame)
    except AudioFrameError as exc:
        from services.voice import get_voice_service
        get_voice_service().input_gap(conn_id)
        log(f"坏音频帧: {exc}", "DEBUG", tag=_LOG_TAG)


async def _dispatch(
    websocket: WebSocket,
    conn_id: str,
    sub: realtime_hub.Subscriber,
    frame: Dict[str, Any],
    user_id: str,
    user_name: str,
    chat_id: str,
) -> None:
    """action 分发；请求类 action 的响应帧一律回带 request_id。"""
    action = str(frame.get("action", ""))
    request_id = frame.get("request_id")

    async def ack(frame_type: str, **fields: Any) -> None:
        payload: Dict[str, Any] = {"type": frame_type, **fields}
        if request_id:
            payload["request_id"] = request_id
        await websocket.send_json(payload)

    try:
        if action == "ping":
            await ack("pong")

        elif action == "send_message":
            message = str(frame.get("message", "") or "")
            images = frame.get("images")
            files = frame.get("files")
            if not message and not images and not files:
                await websocket.send_json(_status(
                    ERR_INVALID_PAYLOAD, "message/images/files 至少一项非空", request_id,
                ))
                return
            from services import ChatService
            from services.chat import ReplyPreference
            preference = frame.get("reply_reasoning")
            await ChatService().send_web_message(
                message,
                reply_reasoning=ReplyPreference.model_validate(preference) if preference is not None else None,
                images=images if isinstance(images, list) else None,
                files=files if isinstance(files, list) else None,
                user_id=str(frame.get("user_id") or user_id),
                user_name=str(frame.get("user_name") or user_name),
                chat_id=str(frame.get("chat_id") or chat_id) or None,
            )
            await ack("send_ack", ok=True)

        elif action == "interrupt":
            from services import ChatService
            result = await ChatService().interrupt_chat(str(frame.get("chat_id") or chat_id or "default"))
            await ack("interrupt_ack", **result)

        elif action == "ui_answer":
            from services import UiService
            ok = UiService().resolve_ask(
                str(frame.get("ask_id", "")), str(frame.get("answer", "")),
            )
            await ack("ui_answer_ack", ok=ok)

        elif action == "ui_state_report":
            state = frame.get("state")
            if not isinstance(state, dict):
                await websocket.send_json(_status(ERR_INVALID_PAYLOAD, "state 必须是对象", request_id))
                return
            from services import UiService
            UiService().update_ui_state(state)
            await ack("ui_state_ack", ok=True)

        elif action in ("voice_start", "start_session"):
            # 别名 action：start_session 仅接受 audio 会话（其余 input_type 显式拒绝）
            input_type = str(frame.get("input_type", "audio"))
            if action == "start_session" and input_type not in ("audio", ""):
                await websocket.send_json(_status(
                    ERR_INVALID_PAYLOAD, f"暂不支持的 input_type: {input_type}", request_id,
                ))
                return
            from services.voice import CallMode, VoiceLeaseBusy, get_voice_service
            realtime = frame.get("mode") == "realtime"
            sample_rate = frame.get("sample_rate", 16000 if realtime else 48000)
            if not isinstance(sample_rate, int) or sample_rate not in ALLOWED_SAMPLE_RATES:
                await websocket.send_json(_status(ERR_INVALID_PAYLOAD, "不支持的音频采样率", request_id))
                return
            try:
                if realtime:
                    raw_call_mode = str(frame.get("call_mode", "free") or "free")
                    if raw_call_mode not in ("free", "ptt"):
                        await websocket.send_json(_status(
                            ERR_INVALID_PAYLOAD,
                            f"非法通话模式: {raw_call_mode}（可选 free/ptt）", request_id,
                        ))
                        return
                    # 实时对话：sink 直接挂在本连接的订阅队列上（JSON 事件走
                    # 下行泵，音频帧以 __audio__ 标记转二进制帧）
                    from services.voice import RealtimeSink

                    # 下行帧统一经枢纽的保最新原语：队列满时先丢可丢帧
                    # （音频帧/partial）腾位，状态/定稿帧不静默消失
                    async def _send_audio(pcm: bytes, rate: int) -> None:
                        realtime_hub.offer_latest(
                            sub.queue, {"__audio__": True, "pcm": pcm, "rate": rate},
                            _is_droppable_frame)

                    async def _send_event(name: str, payload: Dict[str, Any]) -> None:
                        if name == "audio_done" and payload.get("interrupted"):
                            realtime_hub.remove_superseded(
                                sub.queue, lambda event: bool(event.get("__audio__")))
                        item = {"event": name, **payload}
                        if not _is_droppable_frame(item):
                            item = realtime_hub.TerminalFrame(item)
                        realtime_hub.offer_latest(sub.queue, item, _is_droppable_frame)

                    await get_voice_service().start_realtime(
                        conn_id,
                        sink=RealtimeSink(
                            send_audio=_send_audio, send_event=_send_event,
                            playback_ack=frame.get("playback_ack") is True),
                        sample_rate=sample_rate,
                        user_id=str(frame.get("user_id") or user_id),
                        user_name=str(frame.get("user_name") or user_name),
                        chat_id=str(frame.get("chat_id") or chat_id),
                        call_mode=CallMode(raw_call_mode),
                    )
                else:
                    await get_voice_service().start(
                        conn_id,
                        sample_rate=sample_rate,
                        user_id=str(frame.get("user_id") or user_id),
                        user_name=str(frame.get("user_name") or user_name),
                        chat_id=str(frame.get("chat_id") or chat_id),
                    )
            except VoiceLeaseBusy as exc:
                await websocket.send_json(_status(ERR_VOICE_SESSION_BUSY, str(exc), request_id))
                return
            await ack("voice_ack", ok=True, active=True)

        elif action == "voice_play_end":
            from services.voice import get_voice_service

            key, turn_id, samples = frame.get("playback_id"), frame.get("turn_id"), frame.get("samples")
            if (not isinstance(key, str) or not 1 <= len(key) <= 64
                    or type(turn_id) is not int or turn_id < 0
                    or type(samples) is not int or samples < 0):
                await websocket.send_json(_status(ERR_INVALID_PAYLOAD, "无效的播放回执", request_id))
                return
            accepted = get_voice_service().playback_finished(conn_id, turn_id, key, samples)
            if request_id:
                await ack("voice_play_end_ack", ok=accepted)

        elif action == "call_mode":
            # 通话中切换自由/点按模式
            raw_mode = str(frame.get("call_mode", "") or "")
            if raw_mode not in ("free", "ptt"):
                await websocket.send_json(_status(
                    ERR_INVALID_PAYLOAD,
                    f"非法通话模式: {raw_mode}（可选 free/ptt）", request_id,
                ))
                return
            from services.voice import CallMode, get_voice_service
            await get_voice_service().set_call_mode(conn_id, CallMode(raw_mode))
            await ack("call_mode_ack", ok=True, call_mode=raw_mode)

        elif action == "ptt_state":
            # 点按通话按键：active=True 按下开始收音，False 松开收束
            from services.voice import get_voice_service
            active = frame.get("active")
            if not isinstance(active, bool):
                await websocket.send_json(_status(ERR_INVALID_PAYLOAD, "active 必须是布尔值", request_id))
                return
            await get_voice_service().ptt_event(conn_id, active)
            await ack("ptt_state_ack", ok=True)

        elif action == "voice_gap":
            from services.voice import get_voice_service
            get_voice_service().input_gap(conn_id)
            if request_id:
                await ack("voice_gap_ack", ok=True)

        elif action == "voice_desktop_mode":
            from services.voice import get_voice_service
            enabled = frame.get("enabled")
            if not isinstance(enabled, bool):
                await websocket.send_json(_status(ERR_INVALID_PAYLOAD, "enabled 必须是布尔值", request_id))
                return
            accepted = get_voice_service().desktop_mode(conn_id, enabled)
            await ack("rt_desktop_mode", ok=accepted, enabled=accepted and enabled)

        elif action == "voice_desktop_stop":
            from services.voice import get_voice_service
            operation_id = frame.get("operation_id")
            if not isinstance(operation_id, str) or not 1 <= len(operation_id) <= 64:
                await websocket.send_json(_status(ERR_INVALID_PAYLOAD, "操作编号无效", request_id))
                return
            accepted = get_voice_service().stop_desktop(conn_id, operation_id)
            await ack("voice_desktop_stop_ack", operation_id=operation_id, ok=accepted)

        elif action in ("voice_end", "end_session"):
            from services.voice import get_voice_service
            await get_voice_service().end(conn_id)
            await ack("voice_ack", ok=True, active=False)

        else:
            await websocket.send_json(_status(ERR_UNKNOWN_ACTION, f"未知 action: {action}", request_id))
    except WebSocketDisconnect:
        raise  # 正常断链（如 voice_end 的 ack 与客户端 close 竞速）：走上行泵断连收尾
    except Exception as exc:
        log(f"action 处理异常: {action} - {exc}", "DEBUG", tag=_LOG_TAG)
        try:
            await websocket.send_json(_status(ERR_SERVER_ERROR, str(exc), request_id))
        except Exception:
            pass  # 连接已在关闭途中，错误帧无处投递
