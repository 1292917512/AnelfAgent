"""wcauto 出站发送 — 文本分块/@转换/媒体 base64 化，经桥 RPC 落地。

与 QQ 发送器的差异：微信侧无消息段概念，@ 只能走「@成员弹层 + 正文」
一次成形（at_member），多 @ 时首个走真 @，其余降级为文本「@昵称」。
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

from agent.channel.channel_types import _err
from agent.channel.schemas import SegmentType
from agent.channel.utils.formatter import normalize_at_mentions
from channels._shared.messaging import Part, send_parts
from channels._shared.text import split_text

from .bridge.wcauto_bridge import protocol

if TYPE_CHECKING:
    from .adapter import WcautoChannel

_MAX_OUTBOUND_BYTES = 100 * 1024 * 1024  # 出站文件上限（桥侧同样兜底）


def _read_file_base64(path: str) -> str:
    size = os.path.getsize(path)
    if size > _MAX_OUTBOUND_BYTES:
        raise ValueError(f"文件过大（{size / 1024 / 1024:.1f}MB），超过出站上限 100MB: {path}")
    with open(path, "rb") as f:
        return base64.b64encode(f.read()).decode()


class WcautoSender:
    """wcauto 出站发送器（注入频道引用，经桥 RPC 发送）。"""

    def __init__(self, channel: "WcautoChannel") -> None:
        self._ch = channel

    # ------------------------------------------------------------------
    # 文本
    # ------------------------------------------------------------------

    async def send_text(self, chat_id: str, text: str, **kwargs: Any) -> str:
        """发送文本：长文本分块（换行边界），群内 [at_uid:] 转真 @。"""
        return await self._deliver(chat_id, text, group=kwargs.get("channel_type") == "group")

    async def _deliver(
        self, chat_id: str, text: str, *, group: bool = False, attachment: Part | None = None, data_b64: str = "",
    ) -> str:
        """桥只支持首段一次原生点名，其他名字就地转为可读文本。"""
        verify = bool(self._ch._cfg("send_verify", True))
        self_names = set(self._ch._self_names()) if group else set()
        members: list[str] = []

        def mention(uid: str) -> str:
            uid = uid.strip()
            if not uid or uid in self_names:
                return ""
            if uid not in members:
                members.append(uid)
            return "" if uid == members[0] else f"@{uid}"

        body = normalize_at_mentions(text, mention if group else None).strip()
        plan = [attachment] if attachment else []
        if body:
            try:
                plan.extend(Part(chunk) for chunk in split_text(body, int(self._ch._cfg("text_chunk_length", 1500))))
            except ValueError as exc:
                return _err(str(exc))
        elif members:
            plan.append(Part(" "))
        if not plan:
            return _err("发送内容为空")

        async def post(part: Part) -> str | None:
            first = part is plan[0]
            if not first:
                await asyncio.sleep(1.0)
            params: dict[str, Any] = {"chat": chat_id, "verify": verify}
            if part.file:
                method = protocol.RPC_SEND_IMAGE if part.kind == SegmentType.IMAGE else protocol.RPC_SEND_FILE
                params.update(filename=part.file.name, data_b64=data_b64)
            elif first and members:
                method = protocol.RPC_SEND_AT
                params.update(member=members[0], text=part.text)
            else:
                method = protocol.RPC_SEND_MSG
                params["text"] = part.text
            data = await self._ch._transport.call_rpc(method, params)
            if data is None:
                raise ValueError("微信桥未确认发送")
            detail = data.get("data", data) if isinstance(data, dict) else None
            mid = detail.get("local_id") if isinstance(detail, dict) else None
            return str(mid) if mid else None

        receipt = await send_parts(plan, post)
        result = receipt.model_dump(exclude_none=True)
        if members and (receipt.success or receipt.parts_completed):
            result["submitted_mention"] = members[0]
            if len(members) > 1:
                result["text_mentions"] = members[1:]
            if receipt.confirmed_content:
                result["confirmed_content"] = f"@{members[0]} {receipt.confirmed_content}"
        return json.dumps({"chat_id": chat_id, **result}, ensure_ascii=False)

    # ------------------------------------------------------------------
    # 媒体
    # ------------------------------------------------------------------

    async def send_photo(self, chat_id: str, photo: str, caption: str = "",
                         **kwargs: Any) -> str:
        """发送图片（本地文件 base64 化经桥上送）。"""
        return await self._send_media(chat_id, photo, caption, image=True)

    async def send_video(self, chat_id: str, video: str, caption: str = "",
                         **kwargs: Any) -> str:
        """发送视频（微信桌面端以文件形态发送 mp4）。"""
        return await self._send_media(chat_id, video, caption, image=False)

    async def send_file(self, chat_id: str, file_path: str, caption: str = "",
                        **kwargs: Any) -> str:
        """发送文件（本地文件 base64 化经桥上送）。"""
        return await self._send_media(chat_id, file_path, caption, image=False)

    async def _send_media(self, chat_id: str, path: str, caption: str,
                          *, image: bool) -> str:
        resolved = self._resolve_path(path)
        if not resolved:
            return _err(f"发送失败: 本地文件不存在: {path}")
        try:
            data_b64 = await asyncio.to_thread(_read_file_base64, resolved)
        except (OSError, ValueError) as exc:
            return _err(f"发送失败: {exc}")
        attachment = Part("[图片]" if image else "[文件]", Path(resolved), SegmentType.IMAGE if image else SegmentType.FILE)
        return await self._deliver(chat_id, caption, attachment=attachment, data_b64=data_b64)

    @staticmethod
    def _resolve_path(path: str) -> str:
        """解析媒体路径：绝对路径 / workspace 相对路径。"""
        raw = (path or "").strip()
        if not raw or raw.startswith(("http://", "https://", "data:", "base64://")):
            return ""
        expanded = os.path.expandvars(os.path.expanduser(raw))
        if os.path.isabs(expanded) and os.path.isfile(expanded):
            return expanded
        try:
            from core.config import ConfigManager
            ws = str(ConfigManager.get("workspace_root", "workspace") or "workspace")
        except Exception:
            ws = "workspace"
        for cand in (expanded, os.path.join(ws, expanded)):
            if os.path.isfile(cand):
                return os.path.abspath(cand)
        return ""
