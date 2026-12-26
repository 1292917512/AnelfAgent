"""本机公共客户端 OAuth 登录事务。浏览器只访问系统授权页与一次性回调。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import secrets
import webbrowser
from dataclasses import dataclass, field
from typing import Awaitable, Callable, ClassVar
from urllib.parse import urlencode

from aiohttp import web

from agent.llm.changes import models_changed

from . import ProviderError

_Callback = Callable[[str, str, str, str, str], Awaitable[None]]


@dataclass
class Login:
    key: str
    exchange: _Callback
    current_id: str = ""
    state: str = field(default_factory=lambda: secrets.token_urlsafe(32), repr=False)
    nonce: str = field(default_factory=lambda: secrets.token_urlsafe(32), repr=False)
    verifier: str = field(default_factory=lambda: secrets.token_urlsafe(64), repr=False)
    redirect: str = ""
    consumed: bool = False
    runner: web.AppRunner | None = None
    timer: asyncio.TimerHandle | None = None
    pending: ClassVar[dict[str, Login]] = {}
    errors: ClassVar[dict[str, str]] = {}

    async def open(self, endpoint: str, params: dict[str, str]) -> None:
        if self.key in self.pending:
            raise ProviderError("请完成或取消正在进行的授权")
        self.pending[self.key] = self
        self.errors.pop(self.key, None)
        models_changed()
        app = web.Application()
        app.router.add_get("/auth/callback", self.callback, allow_head=False)
        self.runner = web.AppRunner(app, access_log=None, shutdown_timeout=5)
        try:
            await self.runner.setup()
            await web.TCPSite(self.runner, "127.0.0.1", 0).start()
            self.redirect = f"http://127.0.0.1:{self.runner.addresses[0][1]}/auth/callback"
            challenge = base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode()).digest()).decode().rstrip("=")
            params = {
                **params,
                "redirect_uri": self.redirect,
                "state": self.state,
                "nonce": self.nonce,
                "code_challenge_method": "S256",
                "code_challenge": challenge,
                "response_type": "code",
            }
            url = endpoint + "?" + urlencode(params)
            if not await asyncio.to_thread(webbrowser.open, url):
                raise ProviderError("未能打开系统浏览器，请检查默认浏览器")
            if not self.consumed:
                self.timer = asyncio.get_running_loop().call_later(300, self._expire)
        except BaseException:
            await self.close()
            raise

    def _expire(self) -> None:
        if not self.consumed:
            self.errors[self.key] = "授权已超时，请重新登录"
            asyncio.create_task(self.close())

    async def close(self) -> None:
        self.consumed = True
        if self.timer:
            self.timer.cancel()
        if self.runner:
            await self.runner.cleanup()
        if self.pending.get(self.key) is self:
            self.pending.pop(self.key, None)
            models_changed()

    @classmethod
    async def cancel(cls, key: str) -> None:
        txn = cls.pending.get(key)
        if txn:
            if txn.consumed:
                raise ProviderError("正在完成授权，请稍后操作")
            await txn.close()
        cls.errors.pop(key, None)

    async def callback(self, request: web.Request) -> web.Response:
        headers = {
            "Cache-Control": "no-store",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": "default-src 'none'",
        }
        q = request.query
        if (
            self.consumed
            or len(q.getall("state", [])) != 1
            or not secrets.compare_digest(q.get("state", "").encode(), self.state.encode())
        ):
            return web.Response(status=400, text="无效或已过期的登录请求。", headers=headers)
        self.consumed = True
        try:
            if "error" in q:
                raise ProviderError("未授权，请返回 AnelfAgent 重试")
            issued = q.get("client_id", self.current_id)
            if (
                not issued
                or issued == "dynamic_agent_client"
                or (self.current_id and self.current_id != issued)
                or not q.get("code")
                or len(q.getall("code")) != 1
                or len(q.getall("client_id", [])) > 1
            ):
                raise ProviderError("授权回调不完整或账号注册不匹配")
            await self.exchange(issued, q["code"], self.redirect, self.verifier, self.nonce)
        except ProviderError as exc:
            self.errors[self.key] = str(exc)
        except Exception:
            self.errors[self.key] = "授权验证失败，请检查网络与系统时间后重试"
        finally:
            # 先让回调响应发完，再关闭监听器。
            asyncio.get_running_loop().call_soon(lambda: asyncio.create_task(self.close()))
        error = self.errors.get(self.key)
        return web.Response(
            status=400 if error else 200,
            headers=headers,
            text=error or "登录已完成。请返回 AnelfAgent 查看会员权限并选择模型。可以关闭此页。",
        )
