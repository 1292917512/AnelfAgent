"""统一输出工具 -- AI 通过这些工具向任意频道发送消息和媒体。

所有发送操作通过 ChannelManager 路由到具体频道实例。
发送成功后 AI 的回复会以 assistant 角色写入对话历史（主流做法），
使 AI 在后续对话中能看到自己说过什么，避免重复回复和上下文断裂。

频道能力工具由 ``tool_bridge`` 负责：适配器用 ``@channel_tool`` 标记方法，
频道注册时自动扫描注册（通用能力跨频道共享路由，特有方法按频道 tag 注入）。

模型可见：发送回执保留目标子会话、频道返回的媒体引用及历史保存状态；地址冲突返回参数错误。
Token 影响：回执增加少量目标与媒体字段，无额外模型调用。
缓存影响：仅工具结果，不改变稳定前缀。
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Optional

from agent.messages import build_entity_scope
from agent.messages.media import MediaMessage
from core.entity import EntityRegistry
from core.latebind import LateBinding
from core.log import log
from core.tags import strip_message_meta_tags
from core.tool_errors import ErrorCause, error_from_exception
from core.tool_registry import deferred_tool
from core.tool_results import extract_error_text

from .delivery import DeliveryMode, confirm_delivery, delivery_inputs, delivery_tags
from .outbound_guard import guard_empty_conversation, guard_outbound, note_outbound

EntityRegistry.register_group_order("output", 0)

if TYPE_CHECKING:
    from agent.storage.data_center import ConversationData

#: 会话记录端口（将 AI 回复写入对话历史；工具 import 时注册、拿不到
#: DataCenter 构造参数，由 agent.runtime.wiring 统一施绑）
conversation_data_port: LateBinding["ConversationData"] = LateBinding("channel.output")


def inherit_current_session(adapter_key: str, resolved_target_id: str) -> str:
    """发送调用未显式带 session 时，从当前思维 scope 继承子会话后缀。

    AI 调 send_* 工具只给 channel/target（webui + web_user），不带多会话
    chat_id——不继承则回复持久化进默认 scope、SSE 帧路由到默认会话窗口
    （非默认会话中回复串台到默认窗口）。仅当目标基准与当前会话一致时
    继承（给他人发消息绝不挂本会话后缀）。
    """
    try:
        from agent.messages import parse_entity_scope
        from agent.mind.tool_activation import ToolActivationManager
        thinker = ToolActivationManager.current_scope()
        if not thinker:
            return ""
        _scope_type, adapter, base_id, session_id = parse_entity_scope(thinker)
    except Exception:
        return ""
    if not session_id or adapter != adapter_key or base_id != str(resolved_target_id):
        return ""
    return session_id


def _resolve_conversation_scope(
    adapter_key: str, target_id: str, channel_type: str, session_id: str = "",
) -> tuple[str, str]:
    """解析发送目标的规范会话 (scope_type, scope_id)。

    频道自决议钩子：会话标识与用户标识不一致的频道（飞书 p2p 等）把发送
    目标归一到与入站消息相同的规范 scope，避免历史撕裂；无钩子频道按
    channel_type + adapter 前缀派生。scope_id 含 adapter 前缀（与 entity_scope
    规则一致），出站哨兵与历史入库共用本解析保证 scope 对齐。
    """
    from agent.messages import build_scope_id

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
    base_id = str(target_id)
    suffix = f"#{session_id}" if session_id and session_id != base_id else ""
    return scope_type, build_scope_id(adapter_key, base_id, suffix)


async def _record_sent_reply(
    target_id: str,
    content: str,
    channel_type: str,
    session_id: str = "",
    adapter_key: str = "",
    media: MediaMessage | None = None,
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
        scope_type, scope_id = _resolve_conversation_scope(
            adapter_key, target_id, channel_type, session_id,
        )
        await conversation_data.router.append(
            StorageDomain.CONVERSATION,
            scope_type=scope_type, scope_id=scope_id,
            role="assistant", content=content,
            adapter_key=adapter_key,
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
        from agent.messages import parse_entity_scope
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


def _resolve_send_target(channel_id: str, target_id: str) -> tuple[str, str, str]:
    """解析原生 ID、会话类型与显式子会话；拒绝冲突的频道地址。"""
    from agent.messages import parse_entity_scope

    raw = (str(target_id) if target_id is not None else "").strip()
    _kind, adapter, _base, _session = parse_entity_scope(raw)
    if not adapter and ":" in raw:
        from .manager import get_channel_manager
        prefix = raw.split(":", 1)[0].lower()
        if prefix in get_channel_manager().list_channels():
            adapter = prefix
    if adapter and adapter != channel_id:
        raise ValueError(f"目标频道 {adapter} 与 channel_id={channel_id} 不一致")
    resolved, forced_ct = _normalize_target_id(raw)
    final_target, separator, session = resolved.partition("#")
    if not final_target or (separator and not session):
        raise ValueError("目标 ID 或子会话不能为空")
    channel_type = forced_ct or _resolve_channel_type(channel_id, final_target)
    return final_target, channel_type, session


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
    confirmed = parsed.get("success") is True or parsed.get("ok") is True
    ok = confirmed and not error and parsed.get("outcome") != "unknown"
    parsed["success"] = ok
    if not ok and not error:
        parsed["error"] = "频道未返回可确认的发送回执，消息是否送达未知"
        parsed["outcome"] = "unknown"
        parsed["retryable"] = False
        parsed["hint"] = "先核验目标会话或频道状态，不要把本次调用视为已送达，也不要盲目重发"
    if not ok and _is_network_unavailable(str(parsed.get("error", ""))):
        parsed.setdefault("cause", ErrorCause.NETWORK.value)
        parsed["retryable"] = False
        parsed["hint"] = "频道网络连接不可达，请先恢复连接；不要重复发送或把内部正文视为已送达"
    return parsed, ok


def _delivery_rejection(result: str, scope: str = "", mode: DeliveryMode = "channel") -> str:
    """为尚未进入频道发送的拒绝结果附加投递状态。"""
    payload = json.loads(result)
    payload["delivery"] = delivery_tags(mode, "failed", scope)
    return json.dumps(payload, ensure_ascii=False)


async def execute_send_action(
        *,
        channel_id: str,
        target_id: str,
        operation: str,
        invoke: Callable[[Any, str, str, str], Awaitable[Any]],
        enrich: Optional[Callable[[dict, bool], None]] = None,
        success_suffix: str = "",
        outbound_preview: str = "",
        record_content: str = "",
        session_id: str = "",
        delivery_mode: DeliveryMode = "channel",
        file_path: str = "",
        reply_to_message_id: str = "",
) -> str:
    """统一发送执行管道：校验 → 目标解析 → 出站事实面 → 调用频道 → 历史固化 → 日志。

    outbound_preview 为本次发送内容的短摘要（供出站事实面的近期窗口与等价
    判定、回执展示），空串时退化为操作名；record_content 非空时发送成功以
    assistant 角色固化对话历史（全管道统一在此固化，调用方不再各自记录）。
    """
    ch, err = _validate_channel(channel_id)
    if err:
        return _delivery_rejection(err, mode=delivery_mode)

    target_scope = ""
    try:
        resolved_target_id, channel_type, target_session = _resolve_send_target(channel_id, target_id)
        if session_id and target_session and session_id != target_session:
            raise ValueError("目标子会话与 session_id 不一致")
        session_id = target_session or session_id or inherit_current_session(channel_id, resolved_target_id)
        scope_type, scope_id = _resolve_conversation_scope(
            channel_id, resolved_target_id, channel_type, session_id,
        )
        target_scope = build_entity_scope(scope_type, "", scope_id)
        from agent.mind.tool_activation import ToolActivationManager
        thinker = ToolActivationManager.current_scope()
        # 空会话拦截：目标会话从未收到过对方消息时拒绝（对空会话发起
        # 对话是突兀的；回复周期由真实用户消息触发，命中即为主动搭话）
        rejection = await guard_empty_conversation(target_scope, thinker)
        if rejection:
            return _delivery_rejection(rejection, target_scope, delivery_mode)
        rejection = guard_outbound(target_scope, thinker)
        if rejection:
            return _delivery_rejection(rejection, target_scope, delivery_mode)
        observed = delivery_inputs(target_scope, reply_to_message_id=reply_to_message_id)
        raw = await invoke(ch, resolved_target_id, channel_type, session_id)
        parsed, ok = _check_send_result(raw, channel_id, target_id)
        parsed["delivery"] = delivery_tags(
            delivery_mode, "sent" if ok else "unknown" if parsed.get("outcome") == "unknown" else "failed",
            target_scope,
        )
        _attach_target_resolution_meta(
            parsed,
            original_target_id=target_id,
            resolved_target_id=resolved_target_id,
            resolved_channel_type=channel_type,
        )
        if enrich:
            enrich(parsed, ok)

        if ok:
            if file_path:
                from agent.artifacts import confirm_file_delivery
                confirm_file_delivery(file_path, target_scope, parsed.get("message_id"))
            await confirm_delivery(target_scope, observed)
            note_outbound(target_scope, thinker, outbound_preview or operation)
            media = MediaMessage.model_validate(parsed["media"]) if parsed.get("media") else None
            if record_content or media is not None:
                saved = await _record_sent_reply(
                    resolved_target_id, record_content or (media.caption or "[媒体]" if media else ""), channel_type,
                    session_id=session_id, adapter_key=channel_id,
                    **({"media": media} if media is not None else {}),
                )
                if media is not None:
                    parsed["history_saved"] = saved
                    if not saved:
                        parsed["warning"] = "媒体已推送，但聊天历史保存失败，刷新后无法恢复；不要重复发送。"
            log(f"{operation}已发送: [{channel_id}] -> {target_id}{success_suffix}", tag="通道")
        else:
            log(f"{operation}发送失败: [{channel_id}] -> {target_id}: {parsed.get('error', '?')}", "WARNING", tag="通道")
        return json.dumps(parsed, ensure_ascii=False)
    except Exception as e:
        payload = json.loads(error_from_exception(e, action=f"发送{operation}"))
        payload["success"] = False
        payload["channel_id"] = channel_id
        payload["target_id"] = target_id
        payload["delivery"] = delivery_tags(delivery_mode, "failed", target_scope)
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
) -> str:
    """向指定频道发送文本消息，是答复、澄清和告知进度的默认方式。content 不能为空。

    不经过普通正文的自动审核，不结束当前执行。以返回的目标会话与送达状态确认成功；
    失败应处理原因，结果未知先核对会话。发送成功后不要再输出同一份普通正文。

    在 content 中使用 [at_uid:用户uid] 格式可 @ 提及用户，
    uid 取自消息标签中的 [uid:xxx]。例如 [at_uid:12345]。
    @ 全体成员使用 [at_uid:all]。

    Args:
        channel_id: 频道标识（通过 list_channels 获取）
        target_id: 目标会话 ID（用户 uid 或群组 group_id，来自消息标签）
        content: 消息文本内容（支持 [at_uid:xxx] 格式 @ 提及用户）
        reply_to_message_id: 可选，指定回复引用的消息 ID（为空则普通发送）
    """
    return await send_text_to_channel(channel_id, target_id, content, reply_to_message_id)


async def send_text_to_channel(
    channel_id: str, target_id: str, content: str, reply_to_message_id: str = "", *,
    session_id: str = "", delivery_mode: DeliveryMode = "channel",
) -> str:
    """工具与会话正文共用的文本出口，统一清洗、路由、回执、历史与语音。"""
    # 剥离 LLM 可能模仿历史格式带入的元数据标签（[message_id:xxx] 等），
    # 清洗结果同时用于发送与对话历史入库，保证所见即所存
    content = strip_message_meta_tags(content or "").strip()
    if not content:
        return json.dumps({
            "success": False,
            "error": "content 参数不能为空，请提供要发送的消息内容",
            "cause": ErrorCause.PARAM.value,
            "delivery": delivery_tags(delivery_mode, "failed"),
        }, ensure_ascii=False)

    resolved_channel_type = "private"
    resolved_target = target_id

    async def _invoke(ch: Any, resolved_target_id: str, channel_type: str, session: str) -> Any:
        nonlocal resolved_channel_type, resolved_target
        resolved_channel_type = channel_type
        resolved_target = resolved_target_id
        log(f"调用 {channel_id}.send_text({resolved_target_id}, {channel_type}, {content[:50]}...)", "DEBUG", tag="通道")
        kwargs: dict[str, Any] = {"channel_type": channel_type}
        if reply_to_message_id:
            kwargs["reply_to"] = reply_to_message_id
        if session:
            kwargs["session_id"] = session
        return await ch.send_text(resolved_target_id, content, **kwargs)

    def _enrich(parsed: dict, _: bool) -> None:
        parsed["content"] = content[:200]
        if reply_to_message_id:
            parsed["reply_to_message_id"] = reply_to_message_id

    result = await execute_send_action(
        channel_id=channel_id,
        target_id=target_id,
        operation="消息",
        invoke=_invoke,
        enrich=_enrich,
        success_suffix=f" ({len(content)}字)",
        outbound_preview=content[:80],
        record_content=content,
        reply_to_message_id=reply_to_message_id,
        session_id=session_id,
        delivery_mode=delivery_mode,
    )

    # 通话自动语音路由：该会话正在实时通话中时，消息同时 TTS 播给电话
    spoken_note = ""
    try:
        if json.loads(result).get("success") is True:
            spoken_note = await _speak_if_on_call(channel_id, resolved_target, content)
    except (json.JSONDecodeError, TypeError):
        log("_speak_if_on_call 判定异常已忽略", "DEBUG")
    if spoken_note:
        try:
            parsed_result = json.loads(result)
            if isinstance(parsed_result, dict):
                parsed_result["voice"] = spoken_note
                result = json.dumps(parsed_result, ensure_ascii=False)
        except json.JSONDecodeError:
            pass
    return result


async def _speak_if_on_call(channel_id: str, target_id: str, content: str) -> str:
    """目标会话在通话中则把消息同步播出；返回给 AI 的状态注记（空=无需注记）。

    呈现形态归频道：AI 只管发消息，通话感知由出口层完成——用户说话中
    不插播（消息以文字送达），其余状态经播报车道依序播出（回复流优先）。
    voice_spoken 由引擎在实际播出完成时广播（取消/失败不标记）。
    """
    try:
        from agent.realtime.engine import get_realtime_engine

        engine = get_realtime_engine()
        scope_type, scope_id = _resolve_conversation_scope(
            channel_id, target_id, "private", "",
        )
        # 规范 entity scope（user_webui:u1 形态；引擎侧基座匹配吸收 #session 后缀）
        target_scope = build_entity_scope(scope_type, "", scope_id) if scope_type and scope_id else scope_id
        out = await engine.speak_to_scope(target_scope, content)
        if out.get("spoken"):
            return "spoken" + ("-appended" if out.get("appending") else "")
        return ""
    except Exception as exc:
        log(f"通话语音路由异常（忽略，消息已文字送达）: {exc}", "DEBUG", tag="通道")
    return ""


@deferred_tool(group="output", tags=["send_photo"], source="channel.output")
async def send_photo(channel_id: str, target_id: str, photo: str, caption: str = "") -> str:
    """向指定频道发送图片。

    Args:
        channel_id: 频道标识（通过 list_channels 获取）
        target_id: 目标会话 ID（用户 uid 或群组 group_id）
        photo: 图片文件路径或 URL
        caption: 图片说明文字
    """
    async def _invoke(ch: Any, resolved_target_id: str, channel_type: str, session: str) -> Any:
        kwargs: dict[str, Any] = {"caption": caption, "channel_type": channel_type}
        if session:
            kwargs["session_id"] = session
        return await ch.send_photo(resolved_target_id, photo, **kwargs)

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
        outbound_preview=caption or "图片",
        record_content=caption or "[图片]",
    )


@deferred_tool(group="output", tags=["send_voice"], source="channel.output")
async def send_voice(channel_id: str, target_id: str, voice: str) -> str:
    """向指定频道发送语音消息。

    Args:
        channel_id: 频道标识（通过 list_channels 获取）
        target_id: 目标会话 ID（用户 uid 或群组 group_id）
        voice: 语音文件路径
    """
    async def _invoke(ch: Any, resolved_target_id: str, channel_type: str, session: str) -> Any:
        kwargs: dict[str, Any] = {"channel_type": channel_type}
        if session:
            kwargs["session_id"] = session
        return await ch.send_voice(resolved_target_id, voice, **kwargs)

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
        outbound_preview="语音",
        record_content="[语音]",
    )


@deferred_tool(group="output", tags=["send_file"], source="channel.output")
async def send_file(channel_id: str, target_id: str, file_path: str, caption: str = "") -> str:
    """向指定频道发送文件。

    Args:
        channel_id: 频道标识（通过 list_channels 获取）
        target_id: 目标会话 ID（用户 uid 或群组 group_id）
        file_path: 文件路径
        caption: 文件说明文字
    """
    async def _invoke(ch: Any, resolved_target_id: str, channel_type: str, session: str) -> Any:
        kwargs: dict[str, Any] = {"caption": caption, "channel_type": channel_type}
        if session:
            kwargs["session_id"] = session
        return await ch.send_file(resolved_target_id, file_path, **kwargs)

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
        outbound_preview=caption or "文件",
        record_content=caption or "[文件]",
    )
