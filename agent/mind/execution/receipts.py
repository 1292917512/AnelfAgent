"""异步回执回到原会话，只有已发送的正文能结算当时看到的来信。

模型可见：原会话的一条受理事实、实际发送的正文，或失败核对提示。
Token 影响：只在异步发送状态变化时增加简短事实。
缓存影响：不改系统前缀，不重排历史。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from agent.channel.delivery import delivery_tags
from agent.channel.receipts import DeliveryWatch, ReceiptState
from agent.messages import build_session_scope_id, parse_entity_scope

if TYPE_CHECKING:
    from agent.mind.mind import Mind


async def apply_receipt(mind: Mind, watch: DeliveryWatch, state: ReceiptState) -> None:
    """重放时以原生 ID、角色和提交时间去重。写库或结算失败可再次处理，不重新发送。"""
    scope = watch.scope
    kind, channel, address, session = parse_entity_scope(scope)
    reply_scope = watch.relay_from or scope
    mid = watch.message_ids[0]
    if state in {"failed", "unknown"}:
        reason = "平台报告投递失败" if state == "failed" else "回执到期，投递结果未知"
        affected = "、".join(watch.message_ids[:4])
        if len(watch.message_ids) > 4:
            affected += f" 等 {len(watch.message_ids)} 段"
        prompt = f"{delivery_tags('channel', state, scope)}{reason}（{affected}）。请核对原会话和分段结果后决定如何处理。"
        await mind.pfc.enqueue_reply(reply_scope, parse_entity_scope(reply_scope)[1], reason, prompt)
        mind.driver.request_cycle()
        return

    sent = state == "sent"
    content = watch.content if sent else (
        f"{delivery_tags('channel', 'accepted', scope)}平台已受理（{mid}），等待回执，避免重复提交。"
    )
    if content:
        db = mind.conversation_data.router.sqlite
        scope_id = build_session_scope_id(channel, address, session)
        if not sent:
            # 受理通知不能占用原生消息 ID。频道串行对账，以固定提交时间核对跨库提交间的重放。
            existing = await db.fetch_conversation_with_id(
                scope_type=kind, scope_id=scope_id, ts_from_ns=watch.created_ns, ts_to_ns=watch.created_ns,
                keyword=content, limit=1,
            )
            if existing and existing[0]["role"] == "system" and existing[0]["content"] == content:
                return
        await db.insert_conversation(
            scope_type=kind, scope_id=scope_id, ts_ns=None if sent else watch.created_ns,
            role="assistant" if sent else "system", content=content, adapter_key=channel,
            message_id=mid if sent else "", message_ids=watch.message_ids if sent else (),
            reply_to=watch.reply_to if sent else "", source_ts_ns=watch.created_ns,
            trigger_mind=False,
        )
    if sent and watch.inputs:
        await mind.pfc.acknowledge_delivery(reply_scope, watch.inputs)
