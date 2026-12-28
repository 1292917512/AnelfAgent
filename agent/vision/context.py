"""视觉上下文提供者 — 各视觉源状态与最新画面注入 PFC volatile 层。

变化驱动注入：每个执行请求独立记录成功投送的画面，同一请求内只补充变化帧与尚未投送的画面；
首次读取最多附带三个活跃源，后续逐轮补齐，最多保留 200 个请求的轨迹。
无活跃源时不注入；静态推送按接收时间判活，不因长期未变化而消失。
注入轨迹（最近注入时间/来源/帧）记录于 provider 实例，供视觉页签展示。

Model Experience：
- 模型看到什么：有活跃视觉源时每轮看到"[视觉]"状态行（system 消息），
  首次读取或画面变化时看到带来源标签的图片（每轮最多三帧），本机截图随图附定位引用（约 40 token）；
- token 影响：状态行约 30-80 token；画面帧经 ensure_base64_report 压缩，
  同一请求不重复携带未变化的画面；
- 缓存影响：位于 volatile 尾部动态区（工具链后、exec_context 前），
  不触碰 stable/conversation 前缀缓存。
"""

from __future__ import annotations

import time
from collections import OrderedDict
from typing import Any, Dict, Optional

from agent.messages.media import media_reference
from core.context_provider import ContextMedia, ProviderSnapshot, context_provider
from core.tool_context import request_trace

from .buffer import SourceLifetime, VisionFrame, get_vision_buffer
from .watcher import get_vision_watcher


@context_provider(
    name="vision", priority=32, max_tokens=200,
    group="vision", inject_key="vision_context_inject",
)
class VisionProvider:
    """注入视觉源状态与最新画面（有活跃源时）。"""

    def __init__(self) -> None:
        self._seen: OrderedDict[tuple[str, str], dict[str, int | None]] = OrderedDict()
        # 注入轨迹（页签"注入情况"展示）：最近一次文本/画面注入
        self._last_text_inject_at: float = 0.0
        self._last_media_inject: Dict[str, Any] = {}

    def injection_status(self) -> Dict[str, Any]:
        """注入情况快照（视觉页签展示用）。"""
        return {
            "last_text_inject_at": self._last_text_inject_at or None,
            "last_media_inject": self._last_media_inject or None,
        }

    async def provide(self, scope: str) -> Optional[ProviderSnapshot]:
        from .framework import disabled_sources
        watcher = get_vision_watcher()
        buffer = get_vision_buffer()
        disabled = disabled_sources()
        watching = set(watcher.watching_sources()) - disabled
        # 活跃源 = 监视中 或 近 10 分钟内有帧汇入（外部推送源的画面也有时效）；
        # 已停用源不参与注入
        active = set(watching)
        now = time.time()
        active.update(src for src, state in buffer.sources.items() if src not in disabled and state.received_recently(now))
        if not active:
            return None

        parts: list[str] = []
        for src in sorted(active):
            state = buffer.sources.get(src)
            if state is None:
                parts.append(f"{src}: 监视中（尚未捕获到画面）")
                continue
            src_frame = state.latest
            ago = max(0, int(now - src_frame.captured_at))
            line = f"{src}: 画面捕获于 {ago} 秒前（{src_frame.width}x{src_frame.height}）"
            if src in watching:
                err = watcher.source_status(src).get("last_error")
                if err:
                    line += f"；最近捕获错误: {err}"
            parts.append(line)
        text = "[视觉] 活跃视觉源 —— " + "；".join(parts)
        states = [state for src, state in buffer.sources.items() if src in active]
        if states:
            last_change = max(state.last_change.captured_at for state in states)
            text += f"；最近画面变化于 {max(0, int(now - last_change))} 秒前"

        identity = (scope, request_trace().get("request_id", ""))
        seen = self._seen.setdefault(identity, {})
        self._seen.move_to_end(identity)
        while len(self._seen) > 200:
            self._seen.popitem(last=False)
        for key in seen.keys() - active:
            del seen[key]
        # 先补齐本请求尚未看过的源，再按上次展示顺序轮换，避免高频直播占满三张配额。
        order = {key: index for index, key in enumerate(seen)}
        states.sort(key=lambda state: state.latest.capture_order, reverse=True)
        states.sort(key=lambda state: order.get(state.latest.source, -1))
        changed: list[tuple[VisionFrame, int, SourceLifetime]] = []
        for state in states:
            frame = state.latest
            if seen.get(frame.source) == state.revision:
                continue
            if frame.capture and frame.capture.file_stamp and not frame.capture.file_current():
                continue
            changed.append((frame, state.revision, buffer.track(frame.source)))
            target = frame.capture.stream_note if frame.capture else ""
            if frame.source == "screen" and frame.frame_ref and frame.screen_capture is not None:
                crop = "局部图" if frame.screen_capture.region else "原图"
                target = (f" 屏幕 {frame.screen_capture.monitor}，desktop_act 按{crop}像素定位，"
                          f"frame_ref={frame.frame_ref}")
            text += f"\n{frame.source}{target} " + media_reference("image", frame.path)
            if len(changed) == 3:
                break

        def presented(indices: frozenset[int]) -> None:
            if self._seen.get(identity) is not seen:
                return
            self._last_text_inject_at = time.time()
            delivered: list[VisionFrame] = []
            for index, (candidate, revision, lifetime) in enumerate(changed):
                if lifetime.revoked:
                    continue
                # 状态行也会给出原图引用，只有模型收到该行后才保留临时文件。
                candidate.retain()
                source = candidate.source
                previous = seen.pop(source, None)
                # 未呈现的候选仍可重试，排到队尾，让其他源有机会替换坏图。
                if index in indices:
                    delivered.append(candidate)
                    current = buffer.sources.get(source)
                    if current is not None and current.revision == revision:
                        previous = revision
                seen[source] = previous
            if delivered and len(delivered) < len(changed):
                # 多个提供者竞争固定采样位置时，轮换首位，避免同一变化源每轮都落选。
                first = changed[0][0].source
                if first in seen:
                    seen[first] = seen.pop(first)
            if delivered:
                self._last_media_inject = {
                    "at": self._last_text_inject_at, "source": delivered[0].source, "path": delivered[0].path,
                    "scope": scope, "sources": [frame.source for frame in delivered],
                }

        media = [ContextMedia.image(frame.path, label=frame.source) for frame, _, _ in changed]
        return ProviderSnapshot(content=text, media=media, ready=True, on_presented=presented)
