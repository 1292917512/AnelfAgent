"""用 SDK 会话读取直播元数据和 startPlay，不加载用户主页或举报目录。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

from acfunsdk.source import AcSource

from .stream import Playback, select_playback


def broadcast_key(live_id: str) -> str:
    """同场音画及弹幕共用的公开短标识，不暴露进房参数。"""
    return hashlib.sha256(live_id.encode()).hexdigest()[:12] if live_id else ""


@dataclass(slots=True)
class EnterParams:
    """仅供房间内部使用的一次进房结果，空 live_id 表示未开播。"""

    live_id: str = field(default="", repr=False)
    tickets: list[str] = field(default_factory=list, repr=False)
    enter_room_attach: str = field(default="", repr=False)
    is_author: bool = False
    title: str = ""
    user_name: str = ""
    playback: Playback | None = field(default=None, repr=False)


def _playback(raw: object) -> Playback | None:
    """播放清单缺失或损坏时仍允许接收弹幕。"""
    if not isinstance(raw, str) or len(raw) > 512 * 1024:
        return None
    try:
        manifests = json.loads(raw)["liveAdaptiveManifest"]
        return select_playback(manifests[0]["adaptationSet"]["representation"])
    except (ValueError, TypeError, IndexError, KeyError, RecursionError):
        return None


def fetch_enter_params(acer: Any, uid: str) -> EnterParams:
    """共享 SDK 的凭据与网络连接，只读取该场次所需的两个接口。"""
    info = acer.client.get(AcSource.apis["live_info"], params={"authorId": uid}, timeout=8).json()
    if info.get("result") != 0 or str(info.get("authorId")) != uid:
        raise RuntimeError("直播间信息不可用")
    entry = EnterParams(title=str(info.get("title") or ""), user_name=str((info.get("user") or {}).get("name") or ""))
    if not info.get("liveId"):
        return entry
    params = acer.update_token({
        "subBiz": "mainApp", "kpn": "ACFUN_APP", "kpf": "PC_WEB", "userId": acer.uid, "did": acer.did,
    })
    result = acer.client.post(
        AcSource.apis["live_play"], params=params, data={"authorId": uid, "pullStreamType": "FLV"},
        headers={"Referer": AcSource.routes["live_index"]}, timeout=8,
    ).json()
    if result.get("result") == 129004:
        return entry
    data = result.get("data") or {}
    if result.get("result") != 1 or not data.get("liveId"):
        raise RuntimeError("直播间进房请求未获确认")
    entry.live_id = str(data["liveId"])
    entry.tickets = [str(t) for t in data.get("availableTickets") or []]
    entry.enter_room_attach = str(data.get("enterRoomAttach") or "")
    entry.is_author = str(acer.uid) == uid
    entry.title = str(data.get("caption") or entry.title)
    entry.playback = _playback(data.get("videoPlayRes"))
    return entry


def ws_credentials(acer: Any) -> dict[str, Any] | None:
    """从当前 SDK 会话读取进房凭据，不写盘。"""
    tokens = acer.tokens or {}
    token = tokens.get("api_st") or tokens.get("visitor_st")
    if not tokens.get("ssecurity") or not token or not acer.did:
        return None
    return {
        "uid": int(acer.uid or 0), "did": str(acer.did),
        "ssecurity": str(tokens["ssecurity"]), "token": str(token),
    }
