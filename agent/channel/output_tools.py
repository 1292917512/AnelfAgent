"""统一输出工具 -- AI 通过这些工具向任意频道发送消息和媒体。

所有发送操作通过 ChannelManager 路由到具体频道实例。
发送成功后 AI 的回复会以 assistant 角色写入对话历史（主流做法），
使 AI 在后续对话中能看到自己说过什么，避免重复回复和上下文断裂。

频道能力工具由 ``tool_bridge`` 负责：适配器用 ``@channel_tool`` 标记方法，
频道注册时自动扫描注册（通用能力跨频道共享路由，特有方法按频道 tag 注入）。

模型可见：文本和媒体可选择来信短引用；新话题不核销跨会话来信。回执保留实际投递结果。
Token 影响：引用参数与失败回执增加少量字段，正确引用无需额外查询工具。
缓存影响：工具定义固定，投递状态只进入工具结果，不按来信改变前缀。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Optional

from agent.messages import build_entity_scope, build_session_scope_id, parse_entity_scope, parse_scope_id
from agent.messages.media import MediaMessage
from core.conversation_scope import current_scope
from core.entity import EntityRegistry
from core.latebind import LateBinding
from core.log import log
from core.tags import strip_message_meta_tags, tag_label
from core.tool_context import current_call_id
from core.tool_errors import ErrorCause, error_from_exception, tool_error
from core.tool_registry import deferred_tool
from core.tool_results import extract_error_text

from .delivery import (
    DeliveryMode,
    DeliveryStatus,
    confirm_delivery,
    confirms_send,
    delivery_inputs,
    delivery_tags,
    displayed_references,
    native_message_ids,
    pending_delivery_inputs,
)
from .outbound_guard import guard_empty_conversation, guard_outbound, note_outbound
from .receipts import track_submission
from .references import resolve_reply
from .reply_policy import ReplyPolicy
from .schemas import TextRelay

EntityRegistry.register_group_order("output", 0)

if TYPE_CHECKING:
    from agent.channel.base import BaseChannel
    from agent.storage.data_center import ConversationData

#: 会话记录端口（将 AI 回复写入对话历史；工具 import 时注册、拿不到
#: DataCenter 构造参数，由 agent.runtime.wiring 统一施绑）
conversation_data_port: LateBinding["ConversationData"] = LateBinding("channel.output")


def inherit_current_session(adapter_key: str, resolved_target_id: str, channel_type: str = "") -> str:
    """仅当频道、对象与会话类型都匹配时继承当前话题。"""
    kind, adapter, base, session = parse_entity_scope(current_scope())
    if adapter != adapter_key or base != str(resolved_target_id):
        return ""
    if channel_type and channel_type != ("group" if kind == "group" else "private"):
        return ""
    return session


def _resolve_conversation_scope(
    adapter_key: str, target_id: str, channel_type: str, session_id: str = "",
) -> tuple[str, str]:
    """解析发送目标的规范会话 (scope_type, scope_id)。

    频道自决议钩子：会话标识与用户标识不一致的频道（飞书 p2p 等）把发送
    目标归一到与入站消息相同的规范 scope，避免历史撕裂；无钩子频道按
    channel_type + adapter 前缀派生。scope_id 含 adapter 前缀（与 entity_scope
    规则一致），出站哨兵与历史入库共用本解析保证 scope 对齐。
    """
    resolved_scope: Optional[tuple[str, str]] = None
    if adapter_key:
        ch = _get_channel(adapter_key)
        if ch is not None:
            try:
                resolved_scope = ch.conversation_scope_for_target(str(target_id), channel_type)
            except Exception as exc:
                log(f"频道 scope 解析钩子异常（回退通用规则）: {exc}", "DEBUG", tag="通道")
    if resolved_scope is not None:
        return resolved_scope
    scope_type = "group" if channel_type == "group" else "user"
    return scope_type, build_session_scope_id(adapter_key, str(target_id), session_id)


async def _record_sent_reply(
    target_id: str,
    content: str,
    channel_type: str,
    session_id: str = "",
    adapter_key: str = "",
    media: MediaMessage | None = None,
    resolved_scope: tuple[str, str] | None = None,
    message_ids: tuple[str, ...] = (),
    reply_to: str = "",
) -> bool:
    """将 AI 发送的回复记录到对话历史（assistant 角色）。

    主流做法：对话历史应同时包含用户消息与 AI 回复，
    否则 AI 在历史中看不到自己说过什么，导致重复回复/上下文断裂。
    内容原样入库，不附加元数据标签——assistant 消息带标签会
    诱发模型模仿标签格式并泄漏到出站文本。
    session_id 非空时写入对应子会话分桶；scope_id 含 adapter 前缀（与 entity_scope 规则一致）。
    """
    if not conversation_data_port.bound or (not content and media is None):
        return False
    conversation_data = conversation_data_port.get()
    try:
        from agent.storage.storage_router import StorageDomain
        scope_type, scope_id = resolved_scope or _resolve_conversation_scope(
            adapter_key, target_id, channel_type, session_id,
        )
        await conversation_data.router.append(
            StorageDomain.CONVERSATION,
            scope_type=scope_type, scope_id=scope_id,
            role="assistant", content=content,
            adapter_key=adapter_key, message_ids=message_ids, reply_to=reply_to,
            **({"media": media} if media is not None else {}),
        )
        return True
    except Exception as exc:
        log(f"回复记录失败: {exc}", "WARNING", tag="通道")
        return False


def _get_channel(channel_id: str):
    from .manager import get_channel_manager
    return get_channel_manager().get(channel_id)


def _resolve_channel_type(channel_id: str, target_id: str) -> str:
    from .manager import get_channel_manager
    return get_channel_manager().resolve_channel_type(channel_id, target_id)


def _normalize_target_id(target_id: str) -> tuple[str, Optional[str]]:
    """标准化目标会话 ID：归一各种 AI 可能产生的写法，输出频道原生 ID。

    兼容形式：
    - ``user:123`` / ``group:456`` —— 显式类型前缀
    - ``user_qq:123`` / ``group_qq:456`` —— 完整 entity_scope（AI 从会话上下文复制）
    - ``qq:123`` / ``telegram:456`` —— scope_id 的 adapter 前缀形式（泄漏到目标）
    - ``123`` / ``456`` —— 裸原生 ID（标准形式）

    LLM 可能将纯数字 ID 按 JSON number 传递，此处统一转 str 容错。
    """
    raw = (str(target_id) if target_id is not None else "").strip()
    if not raw:
        return raw, None

    # 完整 entity_scope 形式：剥离为原生 ID + 明确类型
    if raw.startswith(("user_", "group_")):
        scope_type, _adapter, base_id, session = parse_entity_scope(raw)
        if scope_type and base_id:
            return base_id + (f"#{session}" if session else ""), "group" if scope_type == "group" else "private"

    if ":" not in raw:
        return raw, None

    prefix, rest = raw.split(":", 1)
    value = rest.strip()
    if not value:
        return raw, None

    p = prefix.strip().lower()
    if p in {"user", "uid", "private", "friend", "dm"}:
        return value, "private"
    if p in {"group", "gid"}:
        return value, "group"
    # adapter 前缀形式（scope_id 泄漏）：频道原生 ID 不含冒号，命中已知频道即剥离
    from .manager import get_channel_manager
    if p in get_channel_manager().list_channels():
        return value, None
    return raw, None


def _resolve_send_target(
    channel_id: str, target_id: str, channel: BaseChannel | None = None,
) -> tuple[str, str, str]:
    """解析完整地址、带类型的原生目标和同会话简写。显式地址优先。"""
    raw = str(target_id if target_id is not None else "").strip()
    forced: str | None
    kind, adapter, base, session = parse_entity_scope(raw)
    if kind:
        forced = "group" if kind == "group" else "private"
    else:
        normalized, forced = _normalize_target_id(raw)
        if not forced and normalized != raw:
            adapter, base, session = parse_scope_id(raw)
            adapter = adapter.lower()
        elif normalized.startswith("#") and len(normalized) > 1:
            # 原生频道名可含井号。带子会话时使用完整作用域。
            base, session = normalized, ""
        else:
            base, _, session = normalized.partition("#")
    if adapter and adapter != channel_id:
        raise ValueError(f"目标频道 {adapter} 与 channel_id={channel_id} 不一致")
    if not base or (raw.endswith("#") and not session and not base.startswith("#")):
        raise ValueError("目标 ID 或子会话不能为空")
    if channel is not None:
        base = getattr(channel, "qualify_target", str)(base)
    if not forced:
        active_kind, active_channel, active_base, _ = parse_entity_scope(current_scope())
        if active_kind and active_channel == channel_id and active_base == base:
            forced = "group" if active_kind == "group" else "private"
    return base, forced or _resolve_channel_type(channel_id, base), session


def _attach_target_resolution_meta(
        parsed: dict,
        *,
        original_target_id: str,
        resolved_target_id: str,
        resolved_channel_type: str,
) -> None:
    """在返回结果中附加目标规范化信息（仅当发生转换时）。"""
    if resolved_target_id != original_target_id:
        parsed["resolved_target_id"] = resolved_target_id
        parsed["resolved_channel_type"] = resolved_channel_type


def _list_running_channels() -> list[str]:
    """列出所有状态为 RUNNING 的频道 ID。"""
    from .channel_types import ChannelStatus
    from .manager import get_channel_manager
    return [
        cid for cid, ch in get_channel_manager().list_channels().items()
        if ch.status == ChannelStatus.RUNNING
    ]


def _validate_channel(channel_id: str) -> tuple[Any, Optional[str]]:
    """验证频道可用性。返回 (channel, error_json)。error_json 非 None 时表示不可用。"""
    from .channel_types import ChannelStatus

    if not channel_id:
        return None, json.dumps({
            "success": False,
            "error": "channel_id 参数不能为空",
            "cause": ErrorCause.PARAM.value,
            "available_channels": _list_running_channels(),
            "hint": "请使用 list_channels 获取可用频道",
        }, ensure_ascii=False)

    ch = _get_channel(channel_id)
    if not ch:
        return None, json.dumps({
            "success": False,
            "error": f"频道 '{channel_id}' 不存在",
            "cause": ErrorCause.NOT_FOUND.value,
            "available_channels": _list_running_channels(),
            "hint": "请使用 list_channels 获取可用频道",
        }, ensure_ascii=False)

    if ch.status != ChannelStatus.RUNNING:
        return None, json.dumps({
            "success": False,
            "error": f"频道 '{channel_id}' 未就绪（当前状态: {ch.status.value}）",
            "cause": ErrorCause.STATE.value,
            "hint": "频道未启动或连接已断开",
        }, ensure_ascii=False)

    return ch, None


_NETWORK_UNAVAILABLE_KEYWORDS = (
    "connecterror", "networkerror", "connectionerror",
    "网络连接失败", "频道服务不可达",
    "connection refused", "connect call failed",
    "all connection attempts failed",
)


def _is_network_unavailable(error_msg: str) -> bool:
    lower = error_msg.lower()
    return any(k in lower for k in _NETWORK_UNAVAILABLE_KEYWORDS)


def _check_send_result(raw: Any, channel_id: str, target_id: str) -> tuple[dict, bool]:
    """解析频道发送结果。返回 (result_dict, is_success)。"""
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except (json.JSONDecodeError, TypeError):
        parsed = {"raw": str(raw)}
    if not isinstance(parsed, dict):
        parsed = {"raw": str(parsed)}
    parsed["channel_id"] = channel_id
    parsed["target_id"] = target_id
    error = extract_error_text(parsed)
    ok = confirms_send(parsed)
    parsed["success"] = ok
    if (not ok and parsed.get("outcome") == "pending" and native_message_ids(parsed)
            and parsed.get("status") in {"accepted", "scheduled", "queued", "pending", "sending"}
            and not parsed.get("error")):
        parsed["retryable"] = False
        parsed["hint"] = "平台已受理，等待发送回执，避免重复提交"
        return parsed, False
    if not ok and parsed.get("outcome") in {"unknown", "partial"}:
        parsed["retryable"] = False
        guidance = "请先核对平台已受理的分段和未确认结果，避免整条重发"
        parsed["hint"] = f"{guidance}。{parsed['hint']}" if parsed.get("hint") else guidance
    if not ok and (not error or parsed.get("outcome") == "pending"):
        parsed["error"] = "频道未返回可确认的发送回执，消息是否送达未知"
        parsed["outcome"] = "unknown"
        parsed["retryable"] = False
        parsed["hint"] = "先核验目标会话或频道状态，不要把本次调用视为已送达，也不要盲目重发"
    if (not ok and parsed.get("outcome") not in {"unknown", "partial"}
            and _is_network_unavailable(str(parsed.get("error", "")))):
        parsed.setdefault("cause", ErrorCause.NETWORK.value)
        parsed["retryable"] = False
        parsed["hint"] = "频道网络连接不可达，请先恢复连接；不要重复发送或把内部正文视为已送达"
    return parsed, ok


def _delivery_rejection(result: str, scope: str = "", mode: DeliveryMode = "channel") -> str:
    """为尚未进入频道发送的拒绝结果附加投递状态。"""
    payload = json.loads(result)
    payload["delivery"] = delivery_tags(mode, "failed", scope)
    return json.dumps(payload, ensure_ascii=False)


@dataclass(frozen=True, slots=True)
class SendTarget:
    """一次投递的最终地址与原生引用，所有发送入口共享同一次解析。"""

    address: str
    channel_type: str
    session_id: str
    reply_to: str = ""

    def options(self) -> dict[str, str]:
        options = {"channel_type": self.channel_type}
        if self.session_id:
            options["session_id"] = self.session_id
        if self.reply_to:
            options["reply_to"] = self.reply_to
        return options


async def execute_send_action(
        *,
        channel_id: str,
        target_id: str,
        operation: str,
        invoke: Callable[[Any, SendTarget], Awaitable[Any]],
        enrich: Optional[Callable[[dict, bool], None]] = None,
        success_suffix: str = "",
        outbound_preview: str = "",
        record_content: str = "",
        speak_on_call: bool = False,
        session_id: str = "",
        delivery_mode: DeliveryMode = "channel",
        interim: bool = False,
        file_path: str = "",
        reply_to_message_id: str = "",
        new_topic: bool = False,
        relay_from: str = "",
) -> str:
    """统一发送执行管道：校验 → 目标解析 → 出站事实面 → 调用频道 → 历史固化 → 日志。

    outbound_preview 为本次发送内容的短摘要（供出站事实面的近期窗口与等价
    判定、回执展示），空串时退化为操作名；record_content 非空时发送成功以
    assistant 角色固化对话历史（全管道统一在此固化，调用方不再各自记录）。
    """
    ch, err = _validate_channel(channel_id)
    if err and not channel_id:
        return _delivery_rejection(err, mode=delivery_mode)

    target_scope = ""
    parsed: dict = {}
    confirmed = False
    try:
        resolved_target_id, channel_type, target_session = _resolve_send_target(channel_id, target_id, ch)
        if session_id and target_session and session_id != target_session:
            raise ValueError("目标子会话与 session_id 不一致")
        session_id = target_session or session_id or inherit_current_session(channel_id, resolved_target_id, channel_type)
        scope_type, scope_id = _resolve_conversation_scope(
            channel_id, resolved_target_id, channel_type, session_id,
        )
        target_scope = build_entity_scope(scope_type, "", scope_id)
        if err:
            return _delivery_rejection(err, target_scope, delivery_mode)
        thinker = current_scope()
        # 空会话拦截：目标会话从未收到过对方消息时拒绝（对空会话发起
        # 对话是突兀的；回复周期由真实用户消息触发，命中即为主动搭话）
        rejection = await guard_empty_conversation(target_scope, thinker)
        if rejection:
            return _delivery_rejection(rejection, target_scope, delivery_mode)
        rejection = guard_outbound(target_scope, thinker)
        if rejection:
            return _delivery_rejection(rejection, target_scope, delivery_mode)
        reply_scope = relay_from or target_scope
        native = reply_to_message_id
        shown = displayed_references(reply_scope)
        if not relay_from and (reply_to_message_id or new_topic or shown):
            async def lookup(row_id: int, message_id: str) -> str:
                if not conversation_data_port.bound:
                    return ""
                return await conversation_data_port.get().router.sqlite.reply_message_id(
                    scope_type, scope_id, row_id=row_id, message_id=message_id,
                )

            native, rejection = await resolve_reply(
                reply_to_message_id, scope=target_scope, new_topic=new_topic, lookup=lookup,
                policy=ReplyPolicy.from_channel(ch), shown=shown,
            )
            if rejection:
                return _delivery_rejection(rejection, target_scope, delivery_mode)
        # 频道只收原生 ID，核销保留调用方所选引用，以区分沿用同一平台 ID 的不同版本。
        observed = frozenset() if new_topic else delivery_inputs(reply_scope, reply_to_message_id=reply_to_message_id)
        frozen = frozenset() if interim else pending_delivery_inputs(reply_scope, observed)
        target = SendTarget(resolved_target_id, channel_type, session_id, "" if relay_from else native)
        raw = await invoke(ch, target)
        if isinstance(raw, TextRelay):
            if relay_from:
                raise ValueError("转述必须指向能直接投递的频道")
            return await send_text_to_channel(
                raw.channel_id, raw.target_id, raw.content, reply_to_message_id, delivery_mode=delivery_mode,
                interim=interim, relay_from=target_scope, new_topic=new_topic,
            )
        parsed, confirmed = _check_send_result(raw, channel_id, target_id)
        voice_cid = parsed.pop("_voice_cid", "")
        prefix = parsed.pop("confirmed_content", "") or ""
        partial = parsed.get("outcome") == "partial"
        ids = native_message_ids(parsed)
        receipt_status, tracked = await track_submission(
            getattr(ch, "track_delivery", None), parsed, target_scope, frozen, record_content, relay_from=relay_from,
        )
        parsed["delivery"] = delivery_tags(delivery_mode, receipt_status, target_scope)
        confirmed = receipt_status == "sent"
        if confirmed:
            # 回执处理器已经保存正文并核销冻结的输入，本轮只补记发送事实。
            await confirm_delivery(reply_scope, frozenset() if tracked else observed, interim=interim)
            note_outbound(target_scope, thinker, outbound_preview or operation)
        _attach_target_resolution_meta(
            parsed,
            original_target_id=target_id,
            resolved_target_id=resolved_target_id,
            resolved_channel_type=channel_type,
        )
        if reply_to_message_id:
            parsed["requested_reply_to"] = reply_to_message_id
        if enrich:
            enrich(parsed, confirmed)

        if confirmed:
            if file_path:
                from agent.artifacts import confirm_file_delivery
                confirm_file_delivery(file_path, target_scope, parsed.get("message_id"))
            media = MediaMessage.model_validate(parsed["media"]) if parsed.get("media") else None
            if not tracked and (record_content or media is not None):
                saved = await _record_sent_reply(
                    resolved_target_id, record_content or (media.caption or "[媒体]" if media else ""), channel_type,
                    session_id=session_id, adapter_key=channel_id, resolved_scope=(scope_type, scope_id),
                    message_ids=native_message_ids(parsed), reply_to=str(parsed.get("submitted_reply_to") or ""),
                    **({"media": media} if media is not None else {}),
                )
                if media is not None or not saved:
                    parsed["history_saved"] = saved
                if not saved:
                    parsed["warning"] = " ".join(filter(None, (
                        parsed.get("warning"), "频道已确认送达，聊天历史未保存，不要重复发送。",
                    )))
            if speak_on_call:
                spoken = await _speak_if_on_call(target_scope, record_content, voice_cid)
                if spoken:
                    parsed["voice"] = spoken
            log(f"{operation}已发送: [{channel_id}] -> {target_id}{success_suffix}", tag="通道")
        elif receipt_status == "accepted":
            log(f"{operation}已受理: [{channel_id}] -> {target_id}", tag="通道")
        elif partial:
            if prefix and not tracked:
                parsed["history_saved"] = await _record_sent_reply(
                    resolved_target_id, prefix, channel_type, adapter_key=channel_id,
                    resolved_scope=(scope_type, scope_id), message_ids=ids,
                    reply_to=str(parsed.get("submitted_reply_to") or ""),
                )
                parsed["confirmed_chars"] = len(prefix)
        if receipt_status not in ("sent", "accepted"):
            call_id = current_call_id()
            label = tag_label("call_id", call_id) if call_id else ""
            status_text = "部分提交" if partial else "发送失败"
            log(f"{operation}{status_text}{label}: [{channel_id}] -> {target_id}: {parsed.get('error', '?')}",
                "DEBUG" if call_id else "WARNING", tag="通道")
        return json.dumps(parsed, ensure_ascii=False)
    except Exception as e:
        if confirmed:
            # 本地历史、附件或回执整理失败不能推翻已确认的外部效果。
            log(f"{operation}已送达，后续处理异常: {e}", "WARNING", tag="通道")
            receipt = {
                "success": True, "channel_id": channel_id, "target_id": target_id,
                "delivery": delivery_tags(delivery_mode, "sent", target_scope),
                "warning": "频道已确认送达，本地记录可能不完整，请勿重复发送。",
            }
            if isinstance(parsed.get("message_id"), (int, str)):
                receipt["message_id"] = parsed["message_id"]
            return json.dumps(receipt, ensure_ascii=False)
        payload = json.loads(error_from_exception(e, action=f"发送{operation}"))
        payload["success"] = False
        payload["channel_id"] = channel_id
        payload["target_id"] = target_id
        status: DeliveryStatus = "unknown" if payload.get("outcome") == "unknown" else "failed"
        payload["delivery"] = delivery_tags(delivery_mode, status, target_scope)
        if payload.get("cause") == ErrorCause.NETWORK.value:
            payload["retryable"] = False
            payload["hint"] = "频道网络连接不可达，请先恢复连接；不要重复发送或把内部正文视为已送达"
        return json.dumps(payload, ensure_ascii=False)


# ── 工具实现 ─────────────────────────────────────────────────────────

@deferred_tool(group="output", tags=["core"], source="channel.output")
def list_channels() -> str:
    """列出所有通信频道及其能力和状态（含已配置但未启用的频道）。"""
    try:
        from .manager import get_channel_display, get_channel_manager, list_configured_channels
        cm = get_channel_manager()
        channels = cm.list_channels()
        result = [ch.get_status_info() for ch in channels.values()]
        # 补充已配置但未注册（enabled=false 启动期被跳过）的频道，供 start_channel 发现
        for cid, enabled in list_configured_channels().items():
            if cid not in channels:
                result.append({
                    "key": cid,
                    "name": get_channel_display(cid)[0],
                    "status": "stopped",
                    "enabled": enabled,
                    "capabilities": [],
                })
        if not result:
            return json.dumps({"channels": [], "hint": "当前无已配置频道"}, ensure_ascii=False)
        return json.dumps({
            "channels": result,
            "total": len(result),
            "usage": "使用 send_message(channel_id, target_id, content) 发送消息；"
                     "使用 start_channel / stop_channel 启停频道",
        }, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="列出频道")


@deferred_tool(group="output", tags=["always", "send_text"], source="channel.output")
async def send_message(
        channel_id: str,
        target_id: str,
        content: str = "",
        reply_to_message_id: str = "",
        new_topic: bool = False,
) -> str:
    """向指定频道发送文本消息，是答复、澄清和告知进度的默认方式。content 不能为空。

    不经过普通正文的自动审核，不结束当前执行。以返回的目标会话与送达状态确认成功；
    失败应处理原因，结果未知先核对会话。发送成功后不要再输出同一份普通正文。

    在 content 中使用 [at_uid:用户uid] 格式可 @ 提及用户，
    uid 取自消息标签中的 [uid:xxx]。例如 [at_uid:12345]。
    @ 全体成员使用 [at_uid:all]。

    Args:
        channel_id: 频道标识（通过 list_channels 获取）
        target_id: 目标会话，优先沿用完整 scope，裸 ID 同号时可指定 user: 或 group:
        content: 消息文本内容（支持 [at_uid:xxx] 格式 @ 提及用户）
        reply_to_message_id: 回复指定来信优先填该条 reply_ref，也可填原生 message_id
        new_topic: 跨会话主动另起话题，不引用或结清对方来信
    """
    return await send_text_to_channel(channel_id, target_id, content, reply_to_message_id, new_topic=new_topic)


async def _submit_text(channel: Any, target: SendTarget, content: str) -> Any:
    if not content:
        return tool_error("content 参数不能为空，请提供要发送的消息内容", cause=ErrorCause.PARAM)
    resolver = getattr(channel, "resolve_text_relay", None)
    if resolver is not None:
        relay = resolver(target.address, content)
        if isinstance(relay, TextRelay):
            return relay
    return await channel.send_text(target.address, content, **target.options())


async def send_test_text(channel_id: str, target_id: str, text: str, *, relay_from: str = "") -> dict[str, Any]:
    """管理页测试共用生产寻址与回执解析，不登记为 Anelf 的对话或触发语音。"""
    channel, error = _validate_channel(channel_id)
    if error:
        return json.loads(error)
    address, kind, session = _resolve_send_target(channel_id, target_id, channel)
    raw = await _submit_text(channel, SendTarget(address, kind, session), strip_message_meta_tags(text).strip())
    if isinstance(raw, TextRelay):
        if relay_from:
            raise ValueError("转述必须指向能直接投递的频道")
        scope_type, scope_id = _resolve_conversation_scope(channel_id, address, kind, session)
        source = build_entity_scope(scope_type, "", scope_id)
        return await send_test_text(raw.channel_id, raw.target_id, raw.content, relay_from=source)
    parsed, _ = _check_send_result(raw, channel_id, target_id)
    parsed.pop("confirmed_content", None)
    parsed.pop("accepted_parts", None)
    if relay_from:
        parsed["relay_from"] = relay_from
    parsed.update(resolved_target_id=address, resolved_channel_type=kind, session_id=session)
    return parsed


async def send_text_to_channel(
    channel_id: str, target_id: str, content: str, reply_to_message_id: str = "", *,
    session_id: str = "", delivery_mode: DeliveryMode = "channel", interim: bool = False, relay_from: str = "",
    new_topic: bool = False,
) -> str:
    """工具与会话正文共用的文本出口，统一清洗、路由、回执、历史与语音。"""
    # 剥离 LLM 可能模仿历史格式带入的元数据标签（[message_id:xxx] 等），
    # 清洗结果同时用于发送与对话历史入库，保证所见即所存
    content = strip_message_meta_tags(content or "").strip()

    async def _invoke(ch: Any, target: SendTarget) -> Any:
        return await _submit_text(ch, target, content)

    def _enrich(parsed: dict, _: bool) -> None:
        parsed["content"] = content[:200]

    result = await execute_send_action(
        channel_id=channel_id,
        target_id=target_id,
        operation="消息",
        invoke=_invoke,
        enrich=_enrich,
        success_suffix=f" ({len(content)}字)",
        outbound_preview=content[:80],
        record_content=content,
        speak_on_call=True,
        reply_to_message_id=reply_to_message_id,
        new_topic=new_topic,
        session_id=session_id,
        delivery_mode=delivery_mode, interim=interim, relay_from=relay_from,
    )
    if not relay_from:
        return result
    payload = json.loads(result)
    payload["relay_from"] = relay_from
    return json.dumps(payload, ensure_ascii=False)


async def _speak_if_on_call(target_scope: str, content: str, cid: str) -> str:
    """文字送达后复用同一会话和回执播报。播出失败不改变文字送达结果。"""
    try:
        from agent.realtime.engine import get_realtime_engine

        out = await get_realtime_engine().speak_to_scope(target_scope, content, cid=cid)
        if out.get("spoken"):
            return "spoken" + ("-appended" if out.get("appending") else "")
        return ""
    except Exception as exc:
        log(f"通话语音路由异常（忽略，消息已文字送达）: {exc}", "DEBUG", tag="通道")
    return ""


@deferred_tool(group="output", tags=["send_photo"], source="channel.output")
async def send_photo(
    channel_id: str, target_id: str, photo: str, caption: str = "", reply_to_message_id: str = "",
) -> str:
    """向指定频道发送图片。

    Args:
        channel_id: 频道标识（通过 list_channels 获取）
        target_id: 目标会话 ID（用户 uid 或群组 group_id）
        photo: 图片文件路径或 URL
        caption: 图片说明文字
        reply_to_message_id: 要回复的来信 reply_ref 或 message_id
    """
    async def _invoke(ch: Any, target: SendTarget) -> Any:
        return await ch.send_photo(target.address, photo, caption=caption, **target.options())

    def _enrich(parsed: dict, ok: bool) -> None:
        parsed["media_path"] = photo
        if caption:
            parsed["caption"] = caption
        if ok:
            parsed["sent_media"] = f"[media_type:image][media_path:{photo}]"

    return await execute_send_action(
        channel_id=channel_id,
        target_id=target_id,
        operation="图片",
        invoke=_invoke,
        enrich=_enrich,
        reply_to_message_id=reply_to_message_id,
        outbound_preview=caption or "图片",
        record_content=caption or "[图片]",
    )


@deferred_tool(group="output", tags=["send_voice"], source="channel.output")
async def send_voice(
    channel_id: str, target_id: str, voice: str, reply_to_message_id: str = "",
) -> str:
    """向指定频道发送语音消息。

    Args:
        channel_id: 频道标识（通过 list_channels 获取）
        target_id: 目标会话 ID（用户 uid 或群组 group_id）
        voice: 语音文件路径
        reply_to_message_id: 要回复的来信 reply_ref 或 message_id
    """
    async def _invoke(ch: Any, target: SendTarget) -> Any:
        return await ch.send_voice(target.address, voice, **target.options())

    def _enrich(parsed: dict, ok: bool) -> None:
        parsed["media_path"] = voice
        if ok:
            parsed["sent_media"] = f"[media_type:voice][media_path:{voice}]"

    return await execute_send_action(
        channel_id=channel_id,
        target_id=target_id,
        operation="语音",
        invoke=_invoke,
        enrich=_enrich,
        reply_to_message_id=reply_to_message_id,
        outbound_preview="语音",
        record_content="[语音]",
    )


@deferred_tool(group="output", tags=["send_file"], source="channel.output")
async def send_file(
    channel_id: str, target_id: str, file_path: str, caption: str = "", reply_to_message_id: str = "",
) -> str:
    """向指定频道发送文件。

    Args:
        channel_id: 频道标识（通过 list_channels 获取）
        target_id: 目标会话 ID（用户 uid 或群组 group_id）
        file_path: 文件路径
        caption: 文件说明文字
        reply_to_message_id: 要回复的来信 reply_ref 或 message_id
    """
    async def _invoke(ch: Any, target: SendTarget) -> Any:
        return await ch.send_file(target.address, file_path, caption=caption, **target.options())

    def _enrich(parsed: dict, ok: bool) -> None:
        parsed["media_path"] = file_path
        if caption:
            parsed["caption"] = caption
        if ok:
            parsed["sent_media"] = f"[media_type:file][media_path:{file_path}]"

    return await execute_send_action(
        channel_id=channel_id,
        target_id=target_id,
        operation="文件",
        file_path=file_path,
        invoke=_invoke,
        enrich=_enrich,
        reply_to_message_id=reply_to_message_id,
        outbound_preview=caption or "文件",
        record_content=caption or "[文件]",
    )
