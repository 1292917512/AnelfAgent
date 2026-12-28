"""AcFun 通知轮询 — 周期性拉取通知中心，增量派发为入站消息。

AcFun 无实时私信/通知推送（acfunsdk-ws 的 IM reader 为空桩且长期失修），
入站采用轮询：reply/at（对 Bot 的评论回复与提及）始终触发思维；
like/gift/system 按频道配置决定记录或触发。

防重放设计：每类通知的已见键集合持久化（PollCursorStore），
某类首次轮询只播种不派发，重启后也不会把历史通知重新推给思维。
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any, List, Optional

from acfunsdk.exceptions import NotInCar

from channels._shared.poller import _STOP, BaseNotificationPoller
from core.log import log

from .parser import dedup_key, notification_to_message
from .state import poll_state_path

if TYPE_CHECKING:
    from .adapter import AcfunChannel

class NotificationPoller(BaseNotificationPoller):
    """AcFun 通知中心轮询器（骨架在 channels._shared.poller）。"""

    def __init__(self, channel: "AcfunChannel") -> None:
        super().__init__(channel, channel_name="AcFun", cursor_path=poll_state_path())
        self.last_gap_at: dict[str, float] = {}

    async def _handle_loop_error(self, exc: Exception, interval: int) -> Optional[str]:
        if isinstance(exc, NotInCar):
            log("AcFun: 登录态失效，轮询停止", "WARNING", tag="通道")
            await self._channel.live_manager.stop()
            self._channel.on_login_expired()
            return _STOP
        return None

    # ------------------------------------------------------------------

    def _enabled_kinds(self) -> List[str]:
        cfg = self._channel.config
        kinds = ["reply", "at"]
        if cfg.notify_like:
            kinds.append("like")
        if cfg.notify_gift:
            kinds.append("gift")
        if cfg.notify_system:
            kinds.extend(["notice", "system"])
        return kinds

    async def _read_pending(self, kind: str) -> tuple[dict[str, dict[str, Any]], str]:
        """从最新页回溯到最近的已知键。网络异常不提交半批，重复页和页数上限报告缺口。"""
        client = self._channel.client
        pending: dict[str, dict[str, Any]] = {}
        for page in range(1, self._channel.config.poll_max_pages + 1):
            items = await client.run(client.get_notifications, kind, page)
            if not self._cursors.is_seeded(kind):
                self._cursors.collect_pending(kind, [dedup_key(kind, item) for item in items])
                return {}, ""
            if not items:
                gap = bool(pending) and self._cursors.has_history(kind)
                return pending, "未找到上次通知" if gap else ""
            before = len(pending)
            for item in items:
                key = dedup_key(kind, item)
                if self._cursors.is_seen(kind, key):
                    return pending, ""
                pending.setdefault(key, item)
            if len(pending) == before:
                return pending, "平台重复返回同一页"
        return pending, "达到补页上限"

    async def _deliver(self, kind: str, key: str, item: dict[str, Any]) -> None:
        cfg = self._channel.config
        if not self._whitelist_allows(item.get("uid")):
            return
        if kind == "like" and not cfg.like_trigger_mind:
            self.like_count += 1
            return
        message = notification_to_message(
            kind, item, like_trigger_mind=cfg.like_trigger_mind, gift_trigger_mind=cfg.gift_trigger_mind,
        )
        if message is not None:
            # 通知自身用稳定事件键判重，平台评论 ID 仍只作 reply_to_id。
            message.message_id = key
            await self._channel.on_message(message)
            self.dispatch_count += 1

    async def _poll_once(self) -> None:
        if not self._channel.client.is_logined:
            raise NotInCar()
        kinds = self._enabled_kinds()
        errors: list[str] = []
        failed = 0
        try:
            for kind in kinds:
                try:
                    pending, gap = await self._read_pending(kind)
                    if gap:
                        self.last_gap_at[kind] = time.time()
                        errors.append(f"{kind}: 通知可能有缺口（{gap}）")
                        log(f"AcFun: {errors[-1]}", "WARNING", tag="通道")
                    # 先旧后新。失败时停在同一类别的上一条，下一轮可跨页追溯到它。
                    for key in reversed(pending):
                        await self._deliver(kind, key, pending[key])
                        self._cursors.mark(kind, key)
                except NotInCar:
                    raise
                except Exception as exc:
                    failed += 1
                    errors.append(f"{kind}: {exc}")
                    log(f"AcFun: 通知拉取或派发失败 {errors[-1]}", "WARNING", tag="通道")
        finally:
            self._cursors.save()
        self.last_error = "；".join(errors)
        if failed and failed == len(kinds):
            raise RuntimeError(f"全部通知类别拉取失败: {self.last_error}")
        self.last_poll_at = time.time()
