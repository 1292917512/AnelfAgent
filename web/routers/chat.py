"""聊天 API 路由 -- 消息发送、文件上传、历史加载、SSE 流式推送。"""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, File, HTTPException, Query, Request, UploadFile
from pydantic import BaseModel, Field
from sse_starlette.sse import EventSourceResponse

from core.path import upload_url_for
from services import ChatService, UiService
from services.chat import UPLOAD_DIR as _UPLOAD_DIR
from services.chat import (
    MemoryMode,
    ReplyPreference,
    ReplyPreferencePatch,
    RequestConflict,
    clean_message_for_display,
    normalize_web_scope_id,
)
from services.chat import classify_file_type as _classify_file
from services.workspace_context import WorkspaceContext
from web.routers._errors import server_error

router = APIRouter(prefix="/chat", tags=["chat"])

_chat_svc = ChatService()
_ui_svc = UiService()

_FILE_TYPES = {"image", "audio", "video", "file"}

# 强制以下载形式响应的扩展名（防存储型 XSS）
_ATTACHMENT_EXTS = {".html", ".htm", ".svg"}


def _upload_max_bytes() -> int:
    """上传大小上限（字节），配置 upload_max_mb，默认 50MB。"""
    try:
        from core.config import ConfigManager
        max_mb = float(ConfigManager.get("upload_max_mb", 50))
    except Exception:
        max_mb = 50.0
    return max(1, int(max_mb)) * 1024 * 1024

from core import realtime_hub  # noqa: E402  实时枢纽在 core 层（频道侧也要用）


def broadcast_chat_event(event: Dict[str, Any]) -> None:
    """向所有实时订阅者（SSE + WebSocket）推送聊天事件。"""
    if isinstance(event, realtime_hub.WebDeliveryFrame):
        event.web_deliveries = realtime_hub.publish(event, count_kind="web")
    else:
        realtime_hub.publish(event)


def _setup_chat_broadcast_bridge() -> None:
    """订阅聊天广播事件并桥接到 SSE 流（WebUI 频道经此事件推帧，不反向依赖 web 层）。"""
    from core.event_bus import EVENT_CHAT_BROADCAST, event_bus

    @event_bus.on(EVENT_CHAT_BROADCAST, owner="webui")
    async def _forward_chat_broadcast(payload: Dict[str, Any]) -> None:
        broadcast_chat_event(payload)


def _setup_ui_command_bridge() -> None:
    """订阅界面命令事件并桥接到聊天 SSE 流。"""
    from core.event_bus import EVENT_UI_COMMAND, event_bus

    @event_bus.on(EVENT_UI_COMMAND, owner="webui")
    async def _forward_ui_command(payload: Dict[str, Any]) -> None:
        broadcast_chat_event({"event": "ui_command", **payload})


_setup_chat_broadcast_bridge()
_setup_ui_command_bridge()


class UiAnswerRequest(BaseModel):
    ask_id: str
    answer: str


@router.post("/ui-answer")
async def ui_answer(req: UiAnswerRequest) -> Dict[str, Any]:
    """前端提交 ui_ask 弹窗的回答，解决后端挂起的提问。"""
    ok = _ui_svc.resolve_ask(req.ask_id, req.answer)
    return {"status": "ok" if ok else "expired"}


class UiStateRequest(BaseModel):
    state: Dict[str, Any]


@router.post("/ui-state")
async def post_ui_state(req: UiStateRequest) -> Dict[str, str]:
    """前端上报工作台状态快照（供 ui_get_state 工具查询）。"""
    _ui_svc.update_ui_state(req.state)
    return {"status": "ok"}


class ReplySettingsRequest(ReplyPreferencePatch):
    chat_id: str = Field(min_length=1)
    model_id: str = Field(min_length=1, max_length=512)


@router.put("/reply-reasoning")
@router.patch("/reply-preference")
async def update_reply_preference(req: ReplySettingsRequest) -> Dict[str, bool]:
    """更新工作区会话的进行中回复，不修改模型配置或历史。"""
    if not req.model_fields_set.intersection({"effort", "speed"}):
        raise HTTPException(422, "请指定要更新的回复偏好")
    try:
        _chat_svc.update_reply_preference(req.chat_id, req.model_id, req)
    except ValueError as exc:
        raise HTTPException(400, "无效的会话回复偏好") from exc
    except RuntimeError as exc:
        raise HTTPException(503, "对话服务尚未就绪") from exc
    return {"ok": True}


class SendMessageRequest(BaseModel):
    message: str
    message_id: str = Field(default="", max_length=64)
    reply_reasoning: ReplyPreference | None = None
    user_id: str = "web_user"
    user_name: str = "用户"
    chat_id: Optional[str] = None  # 前端多会话标识，落到 Everything.session_id 参与 scope 隔离
    images: Optional[List[str]] = None
    files: Optional[List[str]] = None
    workspace_context: WorkspaceContext | None = None


class SendMessageResponse(BaseModel):
    ok: bool = True
    error: str = ""
    status: str = "queued"
    row_id: int | None = None
    turn_id: str = ""


class ChatMemoryRequest(BaseModel):
    user_id: str = "web_user"
    chat_id: str = Field(min_length=1)
    mode: MemoryMode


@router.get("/memory-mode")
async def get_memory_mode(chat_id: str = Query("default", min_length=1), user_id: str = "web_user") -> MemoryMode:
    return await _chat_svc.memory_mode(chat_id, user_id=user_id)


@router.put("/memory-mode")
async def set_memory_mode(req: ChatMemoryRequest) -> MemoryMode:
    return await _chat_svc.memory_mode(req.chat_id, req.mode, req.user_id)


@router.get("/receipt")
async def message_receipt(message_id: str = Query(min_length=1, max_length=64),
                          chat_id: str = "default", user_id: str = "web_user") -> SendMessageResponse:
    receipt = await _chat_svc.receipt(chat_id, message_id, user_id)
    return SendMessageResponse(**receipt)


@router.post("/upload", form_limits={"max_files": 1, "max_fields": 0})
async def upload_file(file: UploadFile = File(...)) -> Dict[str, Any]:
    """Upload a file to workspace/uploads/{type}/, return metadata."""
    filename = os.path.basename(file.filename or f"upload_{int(time.time())}")
    if not filename or ".." in filename:
        raise HTTPException(400, "Invalid filename")
    ext = Path(filename).suffix.lower()
    file_type = _classify_file(ext)

    max_bytes = _upload_max_bytes()
    content = await file.read(max_bytes + 1)
    if len(content) > max_bytes:
        raise HTTPException(413, f"File too large (limit {max_bytes // (1024 * 1024)}MB)")

    sub_dir = _UPLOAD_DIR / file_type

    ts = int(time.time() * 1000)
    safe_name = f"{ts}_{filename}"
    dest = sub_dir / safe_name

    def _write_upload() -> None:
        sub_dir.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)

    await asyncio.to_thread(_write_upload)

    return {
        "path": str(dest),
        "name": filename,
        "type": file_type,
        "size": len(content),
        "url": upload_url_for(file_type, safe_name),
    }


@router.get("/files/{file_type}/{filename}")
async def serve_uploaded_file(file_type: str, filename: str) -> Any:
    """Serve an uploaded file."""
    from starlette.responses import FileResponse
    if file_type not in _FILE_TYPES:
        raise HTTPException(404, "File not found")
    fp = (_UPLOAD_DIR / file_type / os.path.basename(filename)).resolve()
    if not str(fp).startswith(str(_UPLOAD_DIR) + os.sep) or not fp.is_file():
        raise HTTPException(404, "File not found")
    headers = None
    if fp.suffix.lower() in _ATTACHMENT_EXTS:
        headers = {"Content-Disposition": "attachment"}
    return FileResponse(str(fp), headers=headers)


@router.post("/send", response_model=SendMessageResponse)
async def send_message(req: SendMessageRequest) -> SendMessageResponse:
    try:
        receipt = await _chat_svc.send_web_message(
            req.message,
            images=req.images,
            files=req.files,
            user_id=req.user_id,
            user_name=req.user_name,
            chat_id=req.chat_id,
            workspace_context=req.workspace_context,
            message_id=req.message_id,
            reply_reasoning=req.reply_reasoning,
        )
        return SendMessageResponse(**receipt)
    except RequestConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        raise server_error("发送消息", exc) from exc


@router.get("/history")
async def get_history(
    scope_id: str = Query("webui:web_user", description="基础 scope（不含 adapter 前缀时自动补 webui:）"),
    chat_id: Optional[str] = Query(None, description="多会话 chat_id，拼接为 scope_id#{chat_id}"),
    limit: int = Query(50, ge=1, le=500),
    before_id: Optional[int] = Query(None, description="分页游标：仅取 id 早于该值的消息"),
    after_id: Optional[int] = Query(None, ge=0, description="增量游标：按 id 升序获取后续消息"),
) -> List[Dict[str, Any]]:
    if before_id is not None and after_id is not None:
        raise HTTPException(422, "before_id and after_id cannot be combined")
    effective_scope = normalize_web_scope_id(scope_id, chat_id)
    raw = await _chat_svc.load_history(scope_id=effective_scope, limit=limit, before_id=before_id, after_id=after_id)
    return [clean_message_for_display(m) for m in raw]


@router.get("/work-history")
async def get_work_history(chat_id: str = Query("default", min_length=1)) -> list[dict[str, Any]]:
    try:
        return await _chat_svc.work_history(chat_id)
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from exc


class FoldRequest(BaseModel):
    from_message_id: int
    scope_id: str = "webui:web_user"
    chat_id: Optional[str] = None


class UnfoldRequest(BaseModel):
    fold_id: int


@router.post("/fold")
async def fold_conversation(req: FoldRequest) -> Dict[str, Any]:
    """换向折叠：from_message_id 之后的消息折叠出上下文（DB 保留可恢复）。"""
    try:
        return await _chat_svc.fold_conversation(
            scope_id=normalize_web_scope_id(req.scope_id, req.chat_id),
            from_message_id=req.from_message_id,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/unfold")
async def unfold_conversation(req: UnfoldRequest) -> Dict[str, Any]:
    """恢复折叠段：消息重新进入上下文。"""
    ok = await _chat_svc.restore_conversation_fold(req.fold_id)
    if not ok:
        raise HTTPException(404, "折叠不存在或已恢复")
    return {"ok": True}


@router.get("/folds")
async def list_folds(
    scope_id: str = Query("webui:web_user"),
    chat_id: Optional[str] = Query(None),
) -> Dict[str, Any]:
    """列出该会话生效中的折叠段（前端折叠 chip 数据源）。"""
    folds = await _chat_svc.list_conversation_folds(
        scope_id=normalize_web_scope_id(scope_id, chat_id)
    )
    return {"folds": folds}


@router.get("/chats")
async def list_chats(
    user_id: str = Query("web_user"),
) -> Dict[str, Any]:
    """列出该用户在 webui 频道下出现过的所有 chat_id（基于 conversation_messages 表去重）。"""
    try:
        return {"chats": await _chat_svc.list_chats(user_id)}
    except Exception as exc:
        raise server_error("查询会话列表", exc) from exc


@router.get("/bot-name")
async def get_bot_name() -> Dict[str, str]:
    return {"name": _chat_svc.get_bot_name()}


class CancelPlanRequest(BaseModel):
    chat_id: str
    plan_id: str


@router.post("/cancel-plan")
async def cancel_plan(req: CancelPlanRequest) -> Dict[str, Any]:
    """用户从前端 计划卡片点击"取消"：标记 cancelled + interrupt scope + 发射事件。"""
    ok = await _chat_svc.cancel_plan(req.chat_id, req.plan_id)
    if not ok:
        return {"status": "error", "error": "plan 不存在或已结束"}
    return {"status": "ok"}


class InterruptRequest(BaseModel):
    message_id: str = Field(default="", max_length=64)
    user_id: str = "web_user"
    chat_id: str = "default"


@router.post("/interrupt")
async def interrupt_chat(req: InterruptRequest) -> Dict[str, Any]:
    """中断 Web 回复与所属后台工作，在途模型和工具通过协作式取消收束。"""
    return await _chat_svc.interrupt_chat(req.chat_id, req.message_id, req.user_id)


@router.get("/delegations")
async def list_delegations(
    chat_id: str = Query("default"),
) -> Dict[str, Any]:
    """列出该会话运行中的子代理委托（前端刷新后恢复 DelegationCard 进度）。"""
    return {"running": _chat_svc.list_delegations(chat_id)}


@router.post("/delegations/{delegation_id}/cancel")
async def cancel_delegation(delegation_id: str) -> Dict[str, Any]:
    """取消运行中的子代理委托（DelegationCard 取消按钮）。"""
    ok = _chat_svc.cancel_delegation(delegation_id)
    if ok is None:
        return {"status": "error", "error": "runtime 未就绪"}
    if not ok:
        return {"status": "error", "error": "委托不存在或已结束"}
    return {"status": "ok"}


@router.get("/stream")
async def chat_stream(request: Request) -> EventSourceResponse:
    """SSE 端点：推送聊天消息事件（实时枢纽的 web 客户端视图）。"""
    from services.activity_stream import ActivityStreamEncoder

    sub = realtime_hub.subscribe(client_kind="web")
    encoder = ActivityStreamEncoder()

    async def event_generator():
        try:
            while True:
                if sub.dead or await request.is_disconnected():
                    break
                try:
                    async with asyncio.timeout(30):
                        raw = await sub.queue.get()
                except TimeoutError:
                    yield {"event": "ping", "data": ""}
                    continue
                msg = encoder.encode(raw)
                yield {"event": msg.get("event", "message"), "data": json.dumps(msg, ensure_ascii=False)}
        finally:
            realtime_hub.unsubscribe(sub)

    return EventSourceResponse(event_generator())
