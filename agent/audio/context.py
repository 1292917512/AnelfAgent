"""音频上下文提供者 — 将声纹身份名单与未读动态注入 PFC volatile 层。

AI 每轮推理时即可感知"音频库里有哪些已确认说话人、谁的声纹关联到
哪个实体画像、有多少待确认新声纹、有多少条未读语音记录"，无需主动
调用工具就能自然地引用音频库。摘要走 store 内存缓存（写路径置脏），
稳态零 I/O。

Model Experience：
- 模型看到身份、绑定、待处理计数及最新未读片段来源、编号、时长和录制时间，按编号查询或回听。
- 最新片段提示约 40 token，不自动附加转写或音频。
- 名称与绑定只渲染一次，总预算仍为 300 token；待处理计数优先。
- 位于工具链后的动态区，摘要未变时复用内存，不改稳定前缀。
"""

from __future__ import annotations

import time
from typing import Optional

from core.context_provider import ProviderSnapshot, context_provider
from core.tags import tag_label

from .channels import CAPTURE_SOURCES
from .store import get_audio_store


@context_provider(
    name="audio_status", priority=20, max_tokens=300,
    group="audio", inject_key="audio_context_inject",
)
class AudioStatusProvider:
    """注入音频库摘要：说话人名单 + 声纹-实体关联 + 待确认数 + 未读片段数。"""

    async def provide(self, scope: str) -> Optional[ProviderSnapshot]:
        store = get_audio_store()
        summary = await store.summary()
        identities = summary["identities"]
        pending = summary["pending_count"]
        unread = summary["unread_count"]
        if not identities and not pending and not unread:
            return None

        lines = []
        parts = []
        if pending:
            parts.append(f"待确认新声纹 {pending} 人，可用 speaker_segments 核对、speaker_update 确认归属")
        if unread:
            parts.append(f"未读语音记录 {unread} 条，可用 transcript_search 检索")
        if parts:
            lines.append("[音频库] " + "；".join(parts))
        if latest := summary.get("latest_unread"):
            age = (time.time_ns() - latest["ts_ns"]) // 1_000_000_000
            if latest["ts_ns"] <= 0:
                when = "录制时间未知"
            elif age < 0:
                when = "录制时间晚于本机时间"
            elif age < 60:
                when = f"录于 {age} 秒前"
            elif age < 3600:
                when = f"录于 {age // 60} 分钟前"
            else:
                when = "录于 " + time.strftime("%Y-%m-%d %H:%M", time.localtime(latest["ts_ns"] // 1_000_000_000))
            duration = f"，{latest['duration_ms']}ms" if latest["duration_ms"] else ""
            source = CAPTURE_SOURCES.get(latest.get("device_source", ""))
            origin = f"{source}，仅作观察素材，" if source else ""
            listen = "，原音可用时用 voice_listen 回听" if latest["has_recording"] else ""
            lines.append(f"最新未读 segment_id={latest['id']}（{origin}{when}{duration}），"
                         f"可用 segment_context 查上下文{listen}。")
        if identities:
            roster = []
            for identity in identities:
                label = identity["name"] + (f"({identity['role']})" if identity["role"] else "")
                binding = tag_label("speaker_scope", identity["entity_scope"]) if identity["entity_scope"] else ""
                roster.append(f"#{identity['id']} {label}{binding}")
            lines.append("[音频库] 近期登记身份（绑定关联实体画像，不代表当前正在说话）: " + "；".join(roster))
        return ProviderSnapshot(content="\n".join(lines), ready=True)
