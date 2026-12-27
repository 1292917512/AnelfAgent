"""OpenAI 服务等级与本机套餐权限。目录声明、明确拒绝和重新登录只影响对应连接。

模型只收到获选的服务等级。目录查询不产生额外推理 Token，不向提示缓存添加字段。
"""

from __future__ import annotations

import re
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from core.log import warning

from .speed import BOOSTS, SpeedAdapter

if TYPE_CHECKING:
    from .vault import Vault


def _model_key(model: str) -> str:
    return re.sub(r"-\d{4}-\d{2}-\d{2}$", "", model.removeprefix("openai/"))


# 仅登记已知的官方模型。自定义兼容端点由用户按网关实际能力声明，不根据同名模型猜测权限。
OPENAI_SPEED = SpeedAdapter(
    parameter="service_tier",
    model_key=_model_key,
    values={"fast": "fast", "ultrafast": "ultrafast"},
    models={
        "gpt-6.3-astra": ("fast",),
        "gpt-6.2-astra": BOOSTS,
        "gpt-6.2-sol": BOOSTS,
        "gpt-6.1-sol": BOOSTS,
        "gpt-6-astra": BOOSTS,
        "gpt-6.1-terra": ("fast",),
        "gpt-6-luna": ("fast",),
    },
    returned={"default": "standard", "standard": "standard", "priority": "fast",
              "fast": "fast", "ultrafast": "ultrafast"},
    rejection_codes=frozenset({
        "subscription_sharing_unsupported_capability", "unsupported_parameter", "unsupported_value",
        "invalid_service_tier", "unsupported_service_tier",
    }),
)


# 套餐目录中的 fast 是显示档位，HTTP 服务等级由 service_tiers 的标识决定。
CHATGPT_SPEED = replace(OPENAI_SPEED, values={**OPENAI_SPEED.values, "fast": "priority"})


def _catalog_speeds(entry: dict[str, Any]) -> dict[str, str] | None:
    """保留可下发的服务等级。旧目录仅提供显示名，空目录明确禁止加速。"""
    if "service_tiers" not in entry and "additional_speed_tiers" not in entry:
        return None
    raw = entry.get("service_tiers", entry.get("additional_speed_tiers"))
    if not isinstance(raw, list):
        return {}
    tiers: dict[str, str] = {}
    for item in raw:
        key = item.get("id") if isinstance(item, dict) else item
        if not isinstance(key, str):
            continue
        mode = CHATGPT_SPEED.returned.get(key)
        if mode and mode in CHATGPT_SPEED.values:
            preferred = CHATGPT_SPEED.values[mode]
            if mode not in tiers or key == preferred:
                tiers[mode] = key if "service_tiers" in entry else preferred
    return tiers


def account_speeds(connection_id: str, model: str) -> dict[str, str] | None:
    """只读本机账号自己的目录，重新授权或退出后旧目录失效。"""
    from . import ProviderError
    from .openai_oauth import authorized
    from .vault import Vault

    try:
        data = Vault(connection_id).read()
    except ProviderError:
        return {}
    if not authorized(data):
        return {}
    catalog = data.get("speed_catalog")
    limits = catalog.get(model, {}) if isinstance(catalog, dict) else None
    denied = data.get("speed_denied", {}).get(model, [])
    if limits is None and not denied:
        return None
    # 旧缓存只有显示档位列表。只采纳该适配器已登记的档位和对应值。
    if limits is None:
        limits = CHATGPT_SPEED.modes(model)
    if isinstance(limits, (list, tuple)):
        limits = {k: v for k, v in CHATGPT_SPEED.values.items() if k in limits}
    if not isinstance(limits, dict):
        return {}
    return {
        mode: tier for mode, tier in limits.items()
        if mode in CHATGPT_SPEED.values and mode not in denied
        and isinstance(tier, str) and CHATGPT_SPEED.returned.get(tier) == mode
    }


async def save_catalog(vault: Vault, token: str, visible: list[dict[str, Any]]) -> None:
    """同一个有效授权下才可刷新目录并清除已拒绝的档位。"""
    from . import ProviderError

    speeds = {m["slug"]: _catalog_speeds(m) for m in visible}
    async with vault.lock():
        data = vault.read()
        if data.get("access_token") != token:
            raise ProviderError("授权已变化，请重新获取目录")
        if data.get("speed_catalog") != speeds or "speed_denied" in data:
            data.pop("speed_denied", None)
            vault.save({**data, "speed_catalog": speeds})


async def remember_rejection(vault: Vault, token: str, model: str, mode: str) -> None:
    """仅暂时收起这个账号和模型被明确拒绝的档位，重新拉取目录后再判断。"""
    from . import ProviderError

    try:
        async with vault.lock():
            data = vault.read()
            if data.get("access_token") != token:
                return
            denied = data.setdefault("speed_denied", {}).setdefault(model, [])
            if mode not in denied:
                denied.append(mode)
                vault.save(data)
    except (OSError, ProviderError):
        warning("未能记录账号的加速能力变更，请刷新供应商目录", tag="模型")
