"""频道管理面。允许自动读取授权人，通讯录、群列表和消息权限探测须显式发起。"""

from __future__ import annotations

import time
from collections.abc import Awaitable
from typing import TypeVar

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from agent.channel import get_channel_manager

from . import cli, protocol
from .identity import Member
from .login import login

T = TypeVar("T")


class Search(BaseModel):
    name: str = Field(min_length=1, max_length=64)


class Probe(BaseModel):
    name: str = Field(default="", max_length=128)
    userid: str = Field(default="", max_length=512)
    groups: bool = True
    peers: str = Field(default="", max_length=8192)


async def _result(action: Awaitable[T]) -> T:
    try:
        return await action
    except cli.CliError as exc:
        raise HTTPException(409, str(exc)) from None


def build_router() -> APIRouter:
    router = APIRouter()

    @router.get("/setup")
    async def setup() -> cli.Data:
        state = await cli.inspect()
        instance = get_channel_manager().get("wecom")
        state["status"] = instance.status.value if instance else "stopped"
        state["installing"] = login.installing
        state["connection_error"] = (
            instance.get_status_info().get("detail", "") if instance and state["status"] == "error" else ""
        )
        return state

    @router.post("/install")
    async def install() -> cli.Data:
        return await _result(login.install())

    @router.post("/identity")
    async def identity() -> Member:
        if login.busy:
            raise HTTPException(409, "请等待企业微信安装或扫码授权完成")
        return await _result(protocol.employee_profile())

    @router.post("/qr/start")
    async def start() -> dict[str, str]:
        return await _result(login.start())

    @router.get("/qr/{sid}/status")
    async def status(sid: str) -> dict[str, str]:
        return login.status(sid)

    @router.delete("/qr/{sid}")
    async def cancel(sid: str) -> dict[str, str]:
        await login.close(sid)
        return {"status": "ok"}

    @router.post("/contacts")
    async def contacts(query: Search) -> list[dict[str, str]]:
        if not query.name.strip():
            raise HTTPException(400, "请填写成员姓名")
        await _result(cli.check_login())
        return await _result(protocol.search_users(query.name.strip()))

    @router.post("/groups")
    async def groups() -> list[dict[str, str]]:
        await _result(cli.check_login())
        now = int(time.time())
        rows = await _result(protocol.history(now - 86400, now, limit=100))
        return [
            {"userid": row["chat_id"], "name": row.get("chat_name") or row["chat_id"]}
            for row in rows
            if isinstance(row.get("chat_id"), str) and row["chat_id"]
        ]

    @router.post("/check")
    async def check(body: Probe) -> dict[str, bool]:
        me = await _result(protocol.employee(body.userid.strip(), body.name.strip()))
        peers = protocol.identifiers(body.peers) - {me}
        await _result(protocol.check_access(body.groups, peers))
        return {"groups": body.groups, "direct": bool(peers)}

    return router
