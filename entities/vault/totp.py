"""TOTP 验证器：pyotp 封装（RFC 6238，兼容 Google Authenticator / Authy）。

支持裸 base32 secret 与 otpauth:// URI 两种输入形态。
"""

from __future__ import annotations

import time
from typing import Dict

import pyotp

INVALID_SECRET_MESSAGE = (
    "TOTP 配置无效，请从签发服务重新绑定有效的密钥或 otpauth URI"
    f"（密钥解码后至少 {pyotp.TOTP.min_secret_length_bits} 位）"
)


class TotpError(ValueError):
    """TOTP secret 无效。"""


def _parse(secret: str) -> pyotp.TOTP:
    text = (secret or "").strip()
    if not text:
        raise TotpError("TOTP secret 为空")
    try:
        if text.lower().startswith("otpauth://"):
            parsed = pyotp.parse_uri(text)
            if not isinstance(parsed, pyotp.TOTP):
                raise TotpError("仅支持 TOTP（不支持 HOTP）")
            return parsed
        return pyotp.TOTP(text.replace(" ", "").upper())
    except TotpError:
        raise
    except Exception as exc:
        raise TotpError(INVALID_SECRET_MESSAGE) from exc


def validate_secret(secret: str) -> bool:
    """校验 secret 是否可用于生成验证码。"""
    try:
        _parse(secret)
        return True
    except TotpError:
        return False


def current_code(secret: str) -> Dict[str, object]:
    """生成当前验证码 + 剩余有效秒数。"""
    totp = _parse(secret)
    interval = int(totp.interval)
    now = int(time.time())
    remaining = interval - now % interval
    return {"code": totp.at(now), "period": interval, "remaining": remaining}
