"""视觉源控制面。Web 和模型共用目录、启停与监视规则。

模型看到：源的能力、监视状态与最新采样时间，沿用现有工具回执。
Token：按需查询，不在对话中重复注入目录。
缓存：状态只进入动态结果，不改变稳定前缀。
"""

from __future__ import annotations

import time
from typing import Any

from .buffer import get_vision_buffer
from .framework import all_sources, disabled_sources, get_source, set_enabled, validate_source_name
from .watcher import get_vision_watcher


def source_catalog(*, disabled: set[str] | None = None) -> list[dict[str, Any]]:
    """一次读取停用清单，保持整份目录状态一致。"""
    watcher = get_vision_watcher()
    buffer = get_vision_buffer()
    if disabled is None:
        disabled = disabled_sources()
    now = time.time()
    out = []
    for src in all_sources(disabled=disabled):
        state = buffer.sources.get(src.key) if src.key not in disabled else None
        watching = src.key not in disabled and watcher.watching(src.key)
        out.append({
            "key": src.key,
            "display_name": src.display_name,
            "description": src.description,
            "pollable": src.poll_interval > 0 and src.can_capture,
            "can_capture": src.can_capture,
            "enabled": src.key not in disabled,
            "watching": watching,
            "active": watching or (state is not None and state.received_recently(now)),
            "latest_at": state.latest.captured_at if state else None,
        })
    return out


async def change_source_state(source: str, enabled: bool) -> None:
    """停用即撤销监视，重新启用时由调用方决定是否再启动监视。"""
    if source.startswith("external:"):
        # 外部设备可能尚未上线，允许在首帧到达之前停用其推送。
        source = f"external:{validate_source_name(source.removeprefix('external:'))}"
    elif get_source(source) is None:
        raise ValueError(f"视觉源不存在: {source}")
    set_enabled(source, enabled)
    if not enabled:
        await get_vision_watcher().stop(source)


async def watch_source(action: str, source: str, interval: float = 0) -> dict[str, Any]:
    """操控监视，不隐式激活已停用的源。"""
    watcher = get_vision_watcher()
    if action == "start":
        error = await watcher.start(source, interval)
        if error:
            raise ValueError(error)
    elif action == "stop":
        await watcher.stop(source)
    elif action == "status":
        return watcher.status()
    else:
        raise ValueError(f"未知 action: {action}")
    return {"watching": watcher.watching_sources()}
