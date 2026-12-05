"""Bot API 的短期令牌缓存和固定签发方公钥验证。"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

import httpx
import jwt
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicKey
from fastapi import HTTPException


class AccessToken:
    def __init__(self) -> None:
        self.value = ""
        self.until = 0.0
        self._lock = asyncio.Lock()

    async def get(self, fetch: Callable[[], Awaitable[dict[str, Any]]]) -> str:
        async with self._lock:
            if self.value and time.monotonic() < self.until:
                return self.value
            data = await fetch()
            token = str(data.get("access_token") or "")
            if not token:
                raise ValueError("认证服务未返回访问令牌")
            self.value = token
            self.until = time.monotonic() + max(0, int(data.get("expires_in", 3600)) - 60)
            return token


class IssuerKeys:
    def __init__(self, url: str) -> None:
        self.url = url
        self._keys: dict[str, Any] = {}
        self._fetched = float("-inf")
        self._lock = asyncio.Lock()

    async def verify(
        self,
        http: httpx.AsyncClient,
        authorization: str,
        *,
        audience: str,
        issuer: str | Sequence[str],
        endorsement: str = "",
    ) -> dict[str, Any]:
        scheme, _, token = authorization.partition(" ")
        try:
            if scheme.lower() != "bearer" or not token or not audience:
                raise ValueError("missing")
            header = jwt.get_unverified_header(token)
            kid = header["kid"]
            if header.get("alg") != "RS256" or not isinstance(kid, str):
                raise ValueError("invalid algorithm or key")
            async with self._lock:
                age = time.monotonic() - self._fetched
                if age >= 3600 or (kid not in self._keys and age >= 30):
                    resp = await http.get(self.url)
                    resp.raise_for_status()
                    doc = resp.json()
                    self._keys = {j["kid"]: j for j in doc["keys"]} if "keys" in doc else doc
                    self._fetched = time.monotonic()
                key = self._keys[kid]
            if isinstance(key, str):
                public = x509.load_pem_x509_certificate(key.encode()).public_key()
            else:
                if endorsement and endorsement not in key.get("endorsements", []):
                    raise ValueError("missing channel endorsement")
                public = jwt.PyJWK.from_dict(key, algorithm="RS256").key
            if not isinstance(public, RSAPublicKey):
                raise ValueError("expected RSA signing key")
            return jwt.decode(
                token,
                public,
                algorithms=["RS256"],
                audience=audience,
                issuer=issuer,
                leeway=60,
                options={"require": ["exp", "iss", "aud"]},
            )
        except (ValueError, KeyError, TypeError, jwt.PyJWTError) as exc:
            raise HTTPException(401, "平台身份令牌无效") from exc
