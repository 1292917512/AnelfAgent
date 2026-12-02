"""MCP 服务管理 API 路由。"""

from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from services import MCPService

router = APIRouter(prefix="/mcp", tags=["mcp"])

_mcp_svc = MCPService()


class ServerConfigPayload(BaseModel):
    """MCP server 完整配置字段（创建/编辑共用，缺省字段不提交）。"""

    url: Optional[str] = None
    command: Optional[str] = None
    args: Optional[List[str]] = None
    env: Optional[Dict[str, str]] = None
    headers: Optional[Dict[str, str]] = None
    transport: Optional[str] = None
    enabled: Optional[bool] = None
    timeout: Optional[float] = None
    sse_read_timeout: Optional[float] = None
    call_timeout: Optional[float] = None
    max_sse_event_size: int | None = Field(default=None, gt=0, strict=True)


class CreateServerRequest(ServerConfigPayload):
    name: str


class SaveConfigRequest(BaseModel):
    content: str


class ReorderServersRequest(BaseModel):
    names: list[str]


@router.get("/")
async def list_servers() -> List[Dict[str, Any]]:
    return _mcp_svc.list_servers()


@router.get("/config")
async def get_config() -> Dict[str, str]:
    return {"content": _mcp_svc.get_config_json()}


@router.put("/config")
async def save_config(req: SaveConfigRequest) -> Dict[str, str]:
    try:
        await asyncio.to_thread(_mcp_svc.save_config_json, req.content)
        return {"status": "ok"}
    except Exception as e:
        raise HTTPException(400, str(e)) from e


@router.post("/")
async def add_server(req: CreateServerRequest) -> Dict[str, Any]:
    name = req.name.strip()
    if not name:
        raise HTTPException(400, "服务器名称不能为空")
    patch = req.model_dump(exclude={"name"}, exclude_none=True)
    try:
        return await asyncio.to_thread(_mcp_svc.create_server, name, patch)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.get("/oauth-status")
async def oauth_status_all() -> Dict[str, Any]:
    """全部 server 的 OAuth 状态（凭据存在性 + 待授权链接），供列表页一次性渲染。"""
    return await _mcp_svc.oauth_status()


@router.post("/reorder")
async def reorder_servers(req: ReorderServersRequest) -> Dict[str, str]:
    """仅更新 JSON 服务条目顺序，不变更连接或凭据。"""
    try:
        await asyncio.to_thread(_mcp_svc.reorder_servers, req.names)
        return {"status": "ok"}
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/{name}")
async def get_server(name: str) -> Dict[str, Any]:
    cfg = _mcp_svc.get_server_config(name, mask_secrets=True)
    if cfg is None:
        raise HTTPException(404, f"服务器 '{name}' 不存在")
    return cfg


@router.put("/{name}")
async def update_server(name: str, req: ServerConfigPayload) -> Dict[str, Any]:
    patch = req.model_dump(exclude_unset=True)
    try:
        result = await asyncio.to_thread(
            _mcp_svc.update_server_config, name, patch,
        )
        # 响应同样脱敏，避免把真实密钥回显给前端
        result["before"] = _mcp_svc.mask_secrets(result["before"])
        result["after"] = _mcp_svc.mask_secrets(result["after"])
        return result
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@router.delete("/{name}")
async def remove_server(name: str) -> Dict[str, str]:
    try:
        await asyncio.to_thread(_mcp_svc.remove_server, name)
        return {"status": "ok"}
    except ValueError as e:
        raise HTTPException(404, str(e)) from e


@router.put("/{name}/toggle")
async def toggle_server(name: str) -> Dict[str, Any]:
    # asyncio.shield 防止 HTTP 连接中断时 CancelledError 污染底层 MCP 操作
    try:
        return await asyncio.shield(asyncio.to_thread(_mcp_svc.toggle_server, name))
    except asyncio.CancelledError:
        raise HTTPException(503, "操作被中断，请重试") from None


class StayAwakeRequest(BaseModel):
    enabled: bool


@router.put("/{name}/stay-awake")
async def set_stay_awake(name: str, req: StayAwakeRequest) -> Dict[str, Any]:
    """设置该服务是否常驻（stay_awake）：常驻组工具始终出现在 schema，
    非常驻组沉睡（仅目录 brief，需要时 AI 唤醒）。即时应用，无需重连。"""
    try:
        await asyncio.to_thread(
            _mcp_svc.update_server_config, name,
            {"stay_awake": req.enabled}, replace=False, reload=False,
        )
    except ValueError as e:
        raise HTTPException(404, str(e)) from e
    applied = _mcp_svc.apply_sleep_policy(name)
    return {"status": "ok", "stay_awake": req.enabled, "applied": applied}


@router.get("/{name}/tools")
async def get_server_tools(name: str) -> List[Dict[str, Any]]:
    return _mcp_svc.get_server_tool_details(name)


@router.get("/{name}/oauth")
async def oauth_status(name: str) -> Dict[str, Any]:
    """OAuth 授权状态：凭据快照 + 待授权链接（供前端展示授权入口）。"""
    return await _mcp_svc.oauth_status(name)


@router.post("/{name}/oauth")
async def oauth_authorize(name: str) -> Dict[str, Any]:
    """主动发起 OAuth 授权：返回授权 URL，回调在后台等待，成功后自动重连。"""
    try:
        return await asyncio.shield(asyncio.to_thread(_mcp_svc.authorize_server, name))
    except asyncio.CancelledError:
        raise HTTPException(503, "操作被中断，请重试") from None


@router.delete("/{name}/oauth")
async def oauth_logout(name: str) -> Dict[str, Any]:
    """清除 OAuth 凭据（下次连接重新授权）。"""
    return await _mcp_svc.oauth_logout(name)
