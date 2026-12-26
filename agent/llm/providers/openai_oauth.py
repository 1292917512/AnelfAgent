"""OpenAI 公共客户端动态注册和令牌轮换。每个供应商实例绑定一份注册。"""

from __future__ import annotations

import asyncio
import math
import time
from typing import Any
from urllib.parse import urlsplit

import httpx
import jwt

from core.network import ProxyMode, async_network_client

from . import ProviderError
from .loopback import Login
from .vault import Vault, host_id

ISSUER = "https://auth.openai.com"
RESOURCE = "https://api.openai.com/v1"
TOKEN = ISSUER + "/api/accounts/oauth/token"
PLAN = "chatgpt.tokens.use.direct"
_REVOKED = {
    "invalid_grant",
    "invalid_refresh_token",
    "token_expired",
    "refresh_token_expired",
    "refresh_token_invalidated",
    "refresh_token_reused",
}


def _json(response: httpx.Response) -> dict[str, Any]:
    try:
        result = response.json()
        if isinstance(result, dict):
            return result
    except ValueError:
        pass
    raise ProviderError(f"授权服务返回异常 (HTTP {response.status_code})")


def _session(data: dict[str, Any], old: dict[str, Any]) -> dict[str, Any]:
    if not data.get("access_token") or str(data.get("token_type", "")).lower() != "bearer":
        raise ProviderError("登录服务未签发有效令牌")
    ttl = float(data["expires_in"])
    if not math.isfinite(ttl) or ttl <= 0:
        raise ProviderError("登录服务返回的有效期无效")
    return {
        **old,
        "access_token": data["access_token"],
        "expires": time.time() + ttl,
        "refresh_token": data.get("refresh_token", old.get("refresh_token", "")),
        "earliest": data.get("earliest_refresh_at"),
        "scope": data.get("scope", old.get("scope", "")),
    }


def _signed_out(record: dict[str, Any]) -> dict[str, Any]:
    # 留下同一账号重新授权所需的注册、账号绑定与限额状态，清除所有令牌和展示邮箱。
    return {k: record[k] for k in ("host", "client_id", "sub", "paused", "until") if k in record}


def authorized(record: dict[str, Any]) -> bool:
    return bool(record.get("access_token") and PLAN in record.get("scope", "").split())


def paused(record: dict[str, Any]) -> bool:
    return bool(record.get("paused") and (not record.get("until") or time.time() < record["until"]))


async def validate_id(http: httpx.AsyncClient, raw: str, issued: str, nonce: str) -> dict[str, Any]:
    keys = await http.get(ISSUER + "/.well-known/jwks.json")
    keys.raise_for_status()
    header = jwt.get_unverified_header(raw)
    algo = header.get("alg")
    if algo not in {"RS256", "ES256"} or not header.get("kid"):
        raise ProviderError("无法验证账号签名")
    key = jwt.PyJWKSet.from_dict(_json(keys))[header["kid"]]
    if key.algorithm_name != algo or key.public_key_use not in (None, "sig"):
        raise ProviderError("账号签名密钥不匹配")
    claims = jwt.decode(
        raw,
        key.key,
        algorithms=[algo],
        audience=issued,
        issuer=ISSUER,
        options={"require": ["exp", "iat", "sub", "nonce", "aud", "iss"]},
    )
    if claims["nonce"] != nonce or not claims["sub"] or claims.get("azp", issued) != issued:
        raise ProviderError("登录验证信息不匹配")
    return claims


class OpenAISession:
    def __init__(self, key: str, proxy_mode: ProxyMode) -> None:
        self.vault = Vault(key)
        self.proxy_mode = proxy_mode

    def http(self, timeout: float = 15) -> httpx.AsyncClient:
        return async_network_client(proxy_mode=self.proxy_mode, timeout=timeout, follow_redirects=False)

    def status(self) -> dict[str, Any]:
        data = self.vault.read()
        return {
            "pending": self.vault.key in Login.pending,
            "error": Login.errors.get(self.vault.key, ""),
            "signed_in": bool(data.get("access_token")),
            "authorized": authorized(data),
            "account": data.get("email", "") if data.get("access_token") else "",
            "paused": paused(data),
            "until": data.get("until", 0),
        }

    async def login(self) -> None:
        async with self.vault.lock():
            data = self.vault.read()
            if not data.get("host"):
                data["host"] = await host_id()
                self.vault.save(data)
        issued = data.get("client_id", "")
        params = {
            "client_id": issued or "dynamic_agent_client",
            "ext_agent_host_id": data["host"],
            "scope": f"openid profile email offline_access resource.invoke {PLAN}",
            "resource": RESOURCE,
        }
        if not issued:
            params["agent_name_hint"] = "AnelfAgent"
        else:
            if data.get("id_token"):
                params["id_token_hint"] = data["id_token"]
            if data.get("access_token") and not authorized(data):
                params["prompt"] = "consent"
        await Login(self.vault.key, self._exchange, issued).open(ISSUER + "/api/accounts/authorize", params)

    async def cancel(self) -> None:
        await Login.cancel(self.vault.key)

    async def _exchange(self, issued: str, code: str, redirect: str, verifier: str, nonce: str) -> None:
        async with self.vault.lock(), self.http() as http:
            old = self.vault.read()
            if old.get("client_id", issued) != issued:
                raise ProviderError("注册已变化，请重新登录")
            response = await http.post(
                TOKEN,
                data={
                    "grant_type": "authorization_code",
                    "client_id": issued,
                    "code": code,
                    "code_verifier": verifier,
                    "resource": RESOURCE,
                    "redirect_uri": redirect,
                },
            )
            data = _json(response)
            if not response.is_success:
                if data.get("error") == "invalid_grant" and not old.get("client_id"):
                    self.vault.save({**old, "client_id": issued})
                raise ProviderError(f"登录失败 (HTTP {response.status_code})，请重新授权")
            identity = await validate_id(http, data["id_token"], issued, nonce)
            if old.get("sub", identity["sub"]) != identity["sub"]:
                raise ProviderError("账号不匹配，请为其他账号新建供应商")
            self.vault.save(
                _session(
                    data,
                    {
                        **_signed_out(old),
                        "client_id": issued,
                        "id_token": data["id_token"],
                        "sub": identity["sub"],
                        "email": identity.get("email", ""),
                    },
                )
            )

    async def token(self, *, catalog: bool = False) -> str:
        async with self.vault.lock():
            data = self.vault.read()
            if not authorized(data):
                raise ProviderError("请先登录并允许使用 ChatGPT 套餐")
            if not catalog and paused(data):
                raise ProviderError("会员请求已暂停，请检查用量后恢复", code="quota_paused", fallback=True)
            now = time.time()
            if data["expires"] > now + 90:
                return str(data["access_token"])
            earliest = data.get("earliest")
            if isinstance(earliest, (float, int)) and earliest > now and data["expires"] > now:
                return str(data["access_token"])
            if not data.get("refresh_token"):
                if data["expires"] > now:
                    return str(data["access_token"])
                self.vault.save(_signed_out(data))
                raise ProviderError("账号已过期，请重新授权")
            async with self.http() as http:
                response = await http.post(
                    TOKEN,
                    data={
                        "grant_type": "refresh_token",
                        "client_id": data["client_id"],
                        "resource": RESOURCE,
                        "refresh_token": data["refresh_token"],
                    },
                )
            body = _json(response)
            if not response.is_success:
                error = body.get("error")
                if isinstance(error, dict):
                    error = error.get("code")
                if error in _REVOKED:
                    self.vault.save(_signed_out(data))
                    raise ProviderError("账号授权已失效，请重新登录")
                raise ProviderError(
                    f"暂时无法续期 (HTTP {response.status_code})",
                    fallback=response.status_code == 429 or response.status_code >= 500,
                )
            updated = _session(body, data)
            self.vault.save(updated)
            if not authorized(updated):
                raise ProviderError("账号未授权使用会员额度")
            return str(updated["access_token"])

    async def pause(self, wait: float | None) -> None:
        async with self.vault.lock():
            data = self.vault.read()
            data.update(paused=True, until=time.time() + wait if wait and math.isfinite(wait) and wait > 0 else 0)
            self.vault.save(data)

    async def resume(self) -> None:
        async with self.vault.lock():
            self.vault.save({**self.vault.read(), "paused": False, "until": 0})

    async def logout(self) -> bool:
        await self.cancel()
        async with self.vault.lock():
            data = self.vault.read()
            confirmed = not data.get("access_token")
            try:
                if data.get("refresh_token"):
                    async with self.http(5) as http:
                        for i in range(2):
                            try:
                                discovery = await http.get(ISSUER + "/.well-known/openid-configuration")
                                endpoint = _json(discovery).get("revocation_endpoint", "")
                                url = urlsplit(endpoint)
                                if url.scheme != "https" or url.netloc != "auth.openai.com":
                                    break
                                reply = await http.post(
                                    endpoint,
                                    data={
                                        "token": data["refresh_token"],
                                        "token_type_hint": "refresh_token",
                                        "client_id": data["client_id"],
                                    },
                                )
                                confirmed = reply.status_code == 200 and not reply.content.strip()
                                if reply.status_code < 500:
                                    break
                            except (httpx.HTTPError, ProviderError):
                                pass
                            if not i:
                                await asyncio.sleep(0.5)
            finally:
                self.vault.save(_signed_out(data))
            return confirmed
