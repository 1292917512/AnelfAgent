"""AcFun 直播状态上下文注入 — 直播模式开启时向 volatile 层注入实时房间快照。

经 core.context_provider 注册（channels → core 合法依赖方向），落在 provider 层
（VOL_SESSION+4，历史之后的尾部动态区），一轮滞后的后台快照、<1s 超时、异常
fail-open 跳过——直播模式关闭时返回 None，本轮完全不注入；
注入总开关为频道配置 context_inject（框架 inject_key 门控，关闭即停止采集与注入）。
内容纯读 LiveSessionManager 内存（零 I/O），计数/相对时间为 volatile 区合法内容。

模型看到：当前直播间展示场次、观众弹幕与采集时间，其他会话只显示短概况与展开入口。
Token：只在所在房间展开至多 8 条样本，其他房间每个仅约 20 个 token，不重复注入诊断。
缓存：仅动态提供者层，稳定前缀不变。
"""

from __future__ import annotations

import time
from typing import Any, Optional

from agent.messages import parse_entity_scope
from core.context_provider import ContextProviderRegistry, ProviderMeta
from core.log import log

_PROVIDER_NAME = "acfun_live_status"


def _format_duration(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}分钟"
    return f"{seconds // 3600}小时{max(seconds % 3600 // 60, 1)}分"


def _format_age(age: Optional[float]) -> str:
    if age is None:
        return "-"
    if age < 5:
        return "刚刚"
    return f"{_format_duration(age)}前"


def _room_details(room: dict[str, Any]) -> list[str]:
    uid = room["uid"]
    name = str(room.get("user_name") or "")[:24]
    title = str(room.get("title") or "")[:40]
    header = f"live:{uid} {name}《{title}》" if title else f"live:{uid} {name}"
    session = room.get("stream_session")
    if session:
        header += f" 场次={session}"
    if room["state"] == "connected":
        header += f" 已连接 {_format_duration(room['uptime'])}"
        if room.get("watching"):
            header += f" 观众≈{room['watching']}"
    else:
        header += f" {room['state']} {str(room.get('detail', ''))[:60]}"
    lines = [header]
    media = room.get("media")
    if media and media.get("stream_session") != session:
        lines.append("音视频与当前弹幕场次不同，不能合并判断。")
    elif media:
        visual = f"画面={media['source']}（vision_look）" if media["enabled"] else "画面已停用"
        lines.append(f"{visual} 语音用 acfun_live_listen(uid, seconds)")
        ages = [f"{label}{_format_age(media[key])}" for label, key in
                (("画面", "frame_age"), ("听取", "listen_age")) if media.get(key) is not None]
        if ages:
            lines.append("本地采集 " + " · ".join(ages) + "，直播传输有延迟，不能认定同步。")
    comments = room.get("recent_danmaku", [])
    if room.get("danmaku_recent"):
        lines.append(f"近5分钟弹幕 {room['danmaku_recent']} 条，保留 {room['danmaku_retained']} 条，展示 {len(comments)} 条")
        now = time.time()
        for item in comments:
            age = _format_age(max(0, now - item["ts"]))
            author = (item["name"] or item["uid"])[:14]
            body = " ".join(item["text"].splitlines())
            lines.append(f"· {age} {author}  {body[:40]}" + ("…" if len(body) > 40 else ""))
    if gifts := room.get("recent_gifts"):
        lines.append("礼物 " + "；".join(gifts[-3:])[:120])
    return lines


def _render_live_status(scope: str = "") -> Optional[str]:
    """只在正在交谈的直播间展开样本。其他房间可由 Anelf 主动查看。"""
    try:
        from agent.channel.manager import get_channel_manager

        channel = get_channel_manager().get("acfun")
        if channel is None:
            return None
        manager = getattr(channel, "live_manager", None)
        if manager is None or not manager.mode_enabled:
            return None
        snap = manager.snapshot()
        rooms = snap.get("rooms") or []
        if not rooms:
            return None

        kind, channel_id, target, _ = parse_entity_scope(scope)
        current = target if kind == "group" and channel_id == "acfun" else ""
        lines = [f"[AcFun 直播] {len(rooms)} 个观察房间"]
        others = []
        for room in rooms:
            room_id = f"live:{room['uid']}"
            if room_id == current:
                lines.extend(_room_details(room))
            else:
                others.append(f"{room_id} {room['state']} 近5分钟{room['danmaku_recent']}条")
        if others:
            lines.append(" · ".join(others[:3]) + "，详情可查 acfun_live_status")
        return "\n".join(lines)
    except Exception as exc:
        log(f"AcFun直播: 上下文注入渲染失败（fail-open 跳过）: {exc}", "DEBUG", tag="通道")
        return None


def register_live_context_provider() -> None:
    """注册直播状态 provider（幂等，channels.acfun.adapter 导入时调用）。"""
    if any(meta.name == _PROVIDER_NAME for meta in ContextProviderRegistry.get_all()):
        return
    ContextProviderRegistry.register(ProviderMeta(
        name=_PROVIDER_NAME,
        priority=30,
        max_tokens=450,
        scope_filter=None,
        group=None,  # 全局常驻；直播模式关闭时 provide 内部返回 None 实现零注入
        inject_key="acfun_context_inject",  # 频道配置面开关（adapter/acfun 组）
        provide_fn=_render_live_status,
        description="AcFun 直播模式开启时的实时房间状态与最近弹幕注入",
    ))
