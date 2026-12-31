"""SSH 实体的 HTTP 路由（自动挂载到 /api/entity/ssh）。

经 web/server.py 的 _mount_entity_routers 扫描发现。
- 连接配置 CRUD（出站一律脱敏，仅暴露 has_password/has_key 标记）
- 连接/断开/测试/执行命令
- /stream SSE 实时推送连接状态变更（前端面板实时刷新）
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Coroutine
from typing import Any, Dict, List

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from sse_starlette.sse import EventSourceResponse

from core.log import log

from .key_store import KeyStorageError
from .manager import SshCommandInterrupted, get_ssh_manager, subscribe_status, unsubscribe_status
from .schemas import (
    ConnectionCreateRequest,
    ConnectionListResult,
    ConnectionOut,
    ConnectionUpdateRequest,
    ExecRequest,
    ExecResult,
    SetDefaultRequest,
)
from .store import get_ssh_store


class _SshRoute(APIRoute):
    """校验失败时仅返回错误位置与原因，避免缺字段时将整个凭据请求原样回显。"""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await handler(request)
            except KeyStorageError as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            except RequestValidationError as exc:
                detail = [{key: error[key] for key in ("type", "loc", "msg")} for error in exc.errors()]
                raise HTTPException(status_code=422, detail=detail) from None

        return handle


def _build_out(profile: Dict[str, Any], snapshot: Dict[str, Any]) -> ConnectionOut:
    """合并配置与实时状态为出站模型（脱敏）。"""
    return ConnectionOut(
        name=str(profile.get("name", "")),
        host=str(profile.get("host", "")),
        port=int(profile.get("port", 22)),
        username=str(profile.get("username", "")),
        description=str(profile.get("description", "")),
        status=str(snapshot.get("status", "disconnected")),
        auto_connect=profile.get("auto_connect") is True,
        proxy_mode=snapshot.get("proxy_mode", "direct"),
        last_error=str(snapshot.get("last_error", "")),
        connected_at=int(snapshot.get("connected_at", 0)),
        last_used_at=int(snapshot.get("last_used_at", 0)),
        is_default=bool(snapshot.get("is_default", False)),
        has_password=bool(str(profile.get("password", "")).strip()),
        has_key=bool(profile.get("key_path") or profile.get("key_ref")),
    )


def build_router() -> APIRouter:
    router = APIRouter(route_class=_SshRoute)

    # ── 连接配置 CRUD ────────────────────────────────────────────────

    @router.get("/connections", response_model=ConnectionListResult)
    async def list_connections() -> ConnectionListResult:
        """列出所有连接配置及其实时状态（脱敏）。"""
        store = get_ssh_store()
        manager = get_ssh_manager()
        outs: List[ConnectionOut] = []
        for profile in store.list_profiles():
            name = str(profile.get("name", ""))
            snapshot = manager.get_snapshot(name) or {}
            outs.append(_build_out(profile, snapshot))
        return ConnectionListResult(default=store.get_default_name(), connections=outs)

    @router.post("/connections", response_model=ConnectionOut)
    async def create_connection(req: ConnectionCreateRequest) -> ConnectionOut:
        """新增连接配置。"""
        manager = get_ssh_manager()
        try:
            profile = await manager.save_profile(req.model_dump())
        except FileExistsError as e:
            raise HTTPException(status_code=409, detail=str(e)) from e
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        snapshot = manager.get_snapshot(profile["name"]) or {}
        return _build_out(profile, snapshot)

    @router.put("/connections/{name}", response_model=ConnectionOut)
    async def update_connection(name: str, req: ConnectionUpdateRequest) -> ConnectionOut:
        """更新连接配置（未传或 null 的字段保持不变，可重命名）。"""
        manager = get_ssh_manager()
        try:
            profile = await manager.save_profile(req.model_dump(exclude_none=True), update_name=name)
        except KeyError as e:
            raise HTTPException(status_code=404, detail=f"连接不存在: {name}") from e
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        snapshot = manager.get_snapshot(profile["name"]) or {}
        return _build_out(profile, snapshot)

    @router.delete("/connections/{name}")
    async def delete_connection(name: str) -> dict:
        """删除连接配置并断开连接。"""
        removed = await get_ssh_manager().remove_profile(name)
        if not removed:
            raise HTTPException(status_code=404, detail=f"连接不存在: {name}")
        return {"status": "ok", "name": name}

    # ── 连接生命周期 ─────────────────────────────────────────────────

    @router.post("/connections/{name}/connect", response_model=ConnectionOut)
    async def connect(name: str) -> ConnectionOut:
        """建立连接。"""
        manager = get_ssh_manager()
        try:
            await manager.connect(name)
        except KeyStorageError:
            raise
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e)) from e
        except OSError as e:
            # 含网络失败 / 认证失败 / 密钥文件缺失（均属远端或配置问题）
            raise HTTPException(status_code=502, detail=str(e)) from e
        profile = get_ssh_store().get(name) or {}
        snapshot = manager.get_snapshot(name) or {}
        return _build_out(profile, snapshot)

    @router.post("/connections/{name}/disconnect", response_model=ConnectionOut)
    async def disconnect(name: str) -> ConnectionOut:
        """断开连接。"""
        manager = get_ssh_manager()
        await manager.disconnect(name)
        profile = get_ssh_store().get(name) or {}
        snapshot = manager.get_snapshot(name) or {}
        return _build_out(profile, snapshot)

    @router.post("/default")
    async def set_default(req: SetDefaultRequest) -> dict:
        """设置默认连接。"""
        try:
            await get_ssh_store().set_default(req.name)
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e)) from e
        return {"status": "ok", "default": req.name}

    # ── 命令执行 ─────────────────────────────────────────────────────

    @router.post("/connections/{name}/exec", response_model=ExecResult)
    async def exec_command(name: str, req: ExecRequest) -> ExecResult:
        """在指定连接上执行命令（Web 端）。"""
        manager = get_ssh_manager()
        if req.raw and req.work_dir.strip():
            raise HTTPException(status_code=422, detail="原样执行不能同时指定 work_dir")
        try:
            result = await manager.execute(
                req.command, name=name, timeout=float(req.timeout), work_dir=req.work_dir, proxy_mode=req.proxy_mode, raw=req.raw,
            )
        except SshCommandInterrupted as exc:
            return ExecResult(connection=exc.connection, elapsed_ms=exc.elapsed_ms, error=str(exc),
                              stdout=exc.stdout, stderr=exc.stderr, truncated=exc.truncated,
                              hint="命令可能已提交，请先核实远端状态再决定是否重试。")
        except KeyStorageError:
            raise
        except ValueError as e:
            raise HTTPException(status_code=404, detail=str(e)) from e
        except Exception as e:
            log(f"SSH Web 执行失败: {name} - {e}", "WARNING", tag="SSH")
            raise HTTPException(status_code=502, detail=str(e)) from e
        return ExecResult(**result)

    # ── SSE 实时状态流 ───────────────────────────────────────────────

    @router.get("/stream")
    async def status_stream(request: Request) -> EventSourceResponse:
        """SSE 推送连接状态变更（前端 EventSource 订阅）。"""
        queue = subscribe_status()

        async def event_generator():
            try:
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        msg = await asyncio.wait_for(queue.get(), timeout=30.0)
                        yield {
                            "event": msg.get("event", "status"),
                            "data": json.dumps(msg, ensure_ascii=False),
                        }
                    except asyncio.TimeoutError:
                        yield {"event": "ping", "data": ""}
            finally:
                unsubscribe_status(queue)

        return EventSourceResponse(event_generator())

    return router
