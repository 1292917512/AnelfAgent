"""频道工具桥接 — @channel_tool 装饰器 + 自动注册/注销 + 通用路由。

设计：适配器用 ``@channel_tool`` 标记希望暴露给 AI 的方法，
``ChannelManager.register()`` 时由 ``register_channel_tools()`` 扫描并注册：

- **通用能力工具**：方法名命中 ``ChannelCapability``（经 ``CAPABILITY_METHOD_ALIAS``
  别名映射）时，跨频道共享一个同名工具（如 ``delete_message``），
  tags=[capability 值]，handler 按 显式 channel_id 参数 > 当前会话 ContextVar >
  报错 的优先级路由到目标频道实例。
- **频道特有工具**：其余标记方法注册为 ``{channel_id}_{method}`` 命名，
  tags=[channel_id]，handler 为绑定方法（无 channel_id 参数）。

模型可通过统一引用参数选择来信。投递确认后才看到相应正文或简短的媒体类型、说明和投票问题。
Token 增量为可选引用参数、非文本消息的短标记及实际说明，位置、号码、文件路径不额外写入正文。
缓存仍随原会话追加，工具声明和稳定前缀不携带实时回执。

PFC 注入沿用现有 tag 机制：capability tag 命中通用工具，adapter_key tag
命中特有工具——QQ 会话看到 qq_* 系列，telegram 会话看到 telegram_* 系列。

敏感操作（``sensitive=True``）附加 check_fn 门控，由配置
``channel_tools_allow_sensitive``（默认 true）全局开关。

接口开关：``channel_tool_states``（app_config.json）按频道持久化接口启停，
Web 端可单独关闭某频道的专属工具或公共能力（公共能力按频道生效：
PFC schema 组装过滤 + handler 执行守卫双层拦截）；注册/重建时回读
持久化状态，避免覆盖已禁用开关。
"""

from __future__ import annotations

import inspect
import json
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from core.config import ConfigManager, get_config_bool, register_configs_safe
from core.entity import EntityRegistry
from core.log import log
from core.tool_errors import ErrorCause, error_from_exception
from core.tool_schema import extract_tool_params, get_first_line

from .channel_types import ChannelCapability
from .context import get_current_channel

EntityRegistry.register_group_order("channel_ops", 60)

# capability 值 → 实际业务方法名（处理与 BaseChannel 协议方法同名冲突）
CAPABILITY_METHOD_ALIAS: Dict[str, str] = {
    "forward_message": "forward_msg",
}

# 已由手写 output 工具覆盖的能力（send_message / send_photo / send_voice / send_file）
_MANUAL_CAPABILITIES = {"send_text", "send_photo", "send_voice", "send_file"}
# 不适合暴露为 LLM 工具的能力
_SKIP_CAPABILITIES = {"streaming", "inline_keyboard", "reply_to"}

# 会话投递类能力：经工具桥暴露时统一走 execute_send_action 管道（出站事实面 +
# 历史固化一次到位），与手写 output 工具同一纪律。_MANUAL 四项不在桥接面。
_OUTBOUND_CAPABILITIES = {
    "send_video": ("[视频]", "caption"),
    "send_audio": ("[音频]", "caption"),
    "send_animation": ("[动图]", "caption"),
    "send_location": ("[位置]", ""),
    "send_contact": ("[联系人]", ""),
    "send_poll": ("[投票]", "question"),
    "forward_message": ("[转发消息]", ""),
}

# 方法名 → capability 值（别名反查）
_CAP_BY_METHOD: Dict[str, str] = {
    CAPABILITY_METHOD_ALIAS.get(c.value, c.value): c.value for c in ChannelCapability
}

_CHANNEL_TOOL_ATTR = "_channel_tool_meta"


@dataclass
class ChannelToolMeta:
    """@channel_tool 标记的元数据。"""

    name: Optional[str] = None
    """工具名覆盖（显式提供时原样生效，不再追加 {channel_id}_ 前缀）"""
    description: Optional[str] = None
    sensitive: bool = False
    extra_tags: List[str] = field(default_factory=list)
    group: Optional[str] = None
    """工具分组覆盖（缺省 channel_ops）"""
    outbound: bool = False
    """会话投递类工具：handler 走统一发送管道（出站事实面 + 历史固化）。
    仅给向会话投递消息的工具声明（转发/合并转发/戳一戳等）；内容平台互动
    （评论/弹幕/动态）不是会话投递，不声明。"""
    catalog_brief: str = ""
    history_label: str = ""


def channel_tool(
    name: Optional[str] = None,
    description: Optional[str] = None,
    sensitive: bool = False,
    extra_tags: Optional[List[str]] = None,
    group: Optional[str] = None,
    outbound: bool = False,
    catalog_brief: str = "",
    history_label: str = "",
) -> Callable:
    """标记频道适配器方法为 AI 可见工具（仅打标记，注册在频道注册时发生）。

    Args:
        name: 工具名覆盖（显式提供时原样生效；缺省为 ``{channel_id}_{方法名}``）
        description: 工具描述（缺省取 docstring 首行）
        sensitive: 是否敏感操作（受 channel_tools_allow_sensitive 配置门控）
        extra_tags: 附加 tag（channel_id / capability tag 自动添加）
        group: 工具分组覆盖（缺省 channel_ops）
        outbound: 是否会话投递类工具（走统一发送管道，见 ChannelToolMeta.outbound）
        catalog_brief: 在分组目录展示的功能短句，留空则省略
        history_label: 频道特有非文本投递的历史展示名，不进入工具参数
    """
    def decorator(func: Callable) -> Callable:
        setattr(func, _CHANNEL_TOOL_ATTR, ChannelToolMeta(
            name=name, description=description,
            sensitive=sensitive, extra_tags=list(extra_tags or []),
            group=group, outbound=outbound, catalog_brief=catalog_brief, history_label=history_label,
        ))
        return func
    return decorator


# ------------------------------------------------------------------
# 配置
# ------------------------------------------------------------------

_CHANNEL_TOOL_CONFIGS = {
    "security/core": {
        "channel_tools_allow_sensitive": {
            "description": "是否向 AI 暴露敏感频道操作（踢人/退群/全体禁言/审批/频道启停等）",
            "default": True,
        },
    },
}

register_configs_safe(_CHANNEL_TOOL_CONFIGS)


def _sensitive_check() -> bool:
    """敏感频道操作门控。

    敏感操作注册时附加 meta={"risk": "CRITICAL"} 元数据，
    供审批规则（EntityRegistry 工具元数据结构）按 risk 级别匹配拦截。
    """
    return get_config_bool("channel_tools_allow_sensitive", True)


# ------------------------------------------------------------------
# 按频道接口开关（持久化到 app_config.json 的 channel_tool_states）
# ------------------------------------------------------------------

def get_channel_tool_states() -> Dict[str, Dict[str, bool]]:
    """读取全部频道接口开关状态：{channel_id: {tool_name: enabled}}。"""
    states = ConfigManager.get("channel_tool_states", {})
    return states if isinstance(states, dict) else {}


def is_channel_tool_enabled(channel_id: str, tool_name: str) -> bool:
    """指定频道下某接口是否启用（缺省启用）。"""
    return bool(get_channel_tool_states().get(channel_id, {}).get(tool_name, True))


def set_channel_tool_state(channel_id: str, tool_name: str, enabled: bool) -> None:
    """设置并持久化指定频道的接口开关。"""
    states = get_channel_tool_states()
    channel_states = dict(states.get(channel_id, {}))
    channel_states[tool_name] = bool(enabled)
    ConfigManager.set("channel_tool_states", {**states, channel_id: channel_states})
    ConfigManager.save()


def _entity_states() -> Dict[str, bool]:
    """全局实体开关状态（services 层 entity_states 持久化）。"""
    states = ConfigManager.get("entity_states", {})
    return states if isinstance(states, dict) else {}


def _apply_persisted_state(tool_name: str, channel_id: Optional[str] = None) -> None:
    """注册/重建后回读持久化开关，避免注册行为覆盖已禁用状态。"""
    enabled = bool(_entity_states().get(tool_name, True))
    if channel_id is not None:
        enabled = enabled and is_channel_tool_enabled(channel_id, tool_name)
    if not enabled:
        EntityRegistry.disable(tool_name)


# ------------------------------------------------------------------
# 注册状态
# ------------------------------------------------------------------

# capability 值 -> {channel_id: (绑定方法, meta)}
_common_methods: Dict[str, Dict[str, Tuple[Callable, ChannelToolMeta]]] = {}
# channel_id -> 已注册的特有工具名
_specific_tools: Dict[str, List[str]] = {}


def register_channel_tools(channel: Any) -> int:
    """扫描频道上 @channel_tool 标记的方法并注册为 LLM 工具（幂等）。"""
    cid = channel.channel_id
    unregister_channel_tools(cid)

    marked = _collect_marked_methods(channel)
    if not marked:
        return 0

    registered = 0
    for method_name, (bound, meta) in marked.items():
        cap_value = _CAP_BY_METHOD.get(method_name)
        if cap_value is not None:
            # 能力方法：仅在频道声明该能力时进入通用工具，否则不暴露
            if (
                cap_value not in _MANUAL_CAPABILITIES
                and cap_value not in _SKIP_CAPABILITIES
                and _declares_capability(channel, cap_value)
            ):
                _common_methods.setdefault(cap_value, {})[cid] = (bound, meta)
                if _rebuild_common_tool(cap_value):
                    registered += 1
        elif _register_specific_tool(cid, bound, meta):
            registered += 1

    if registered:
        log(f"频道工具已注册: [{cid}] {registered} 个", tag="通道")
    return registered


def unregister_channel_tools(channel_id: str) -> None:
    """注销频道的特有工具，并重算其参与的通用工具。"""
    for tool_name in _specific_tools.pop(channel_id, []):
        entry = EntityRegistry.get(tool_name)
        if entry is not None and entry.source == f"channel.{channel_id}":
            EntityRegistry.unregister(tool_name)

    empty_caps: List[str] = []
    for cap_value, supporters in _common_methods.items():
        if channel_id in supporters:
            del supporters[channel_id]
            if supporters:
                _rebuild_common_tool(cap_value)
            else:
                empty_caps.append(cap_value)
    for cap_value in empty_caps:
        del _common_methods[cap_value]
        entry = EntityRegistry.get(cap_value)
        if entry is not None and entry.source == "channel.auto":
            EntityRegistry.unregister(cap_value)


def get_channel_tool_info(channel_id: str) -> List[Dict[str, Any]]:
    """汇总指定频道的接口信息（专属工具 + 其参与的公共能力工具），供 Web API 使用。"""
    tools: List[Dict[str, Any]] = []

    for tool_name in _specific_tools.get(channel_id, []):
        entity = EntityRegistry.get(tool_name)
        if entity is None:
            continue
        # 全局状态取 entity_states（能力页开关），实体 enabled 是按频道开关翻转的结果
        globally_enabled = bool(_entity_states().get(tool_name, True))
        tools.append({
            "name": tool_name,
            "description": entity.description,
            "common": False,
            "sensitive": entity.check_fn is not None,
            "enabled": globally_enabled and is_channel_tool_enabled(channel_id, tool_name),
            "globally_enabled": globally_enabled,
            "params": _serialize_params(entity),
        })

    for cap_value, supporters in sorted(_common_methods.items()):
        if channel_id not in supporters:
            continue
        entity = EntityRegistry.get(cap_value)
        if entity is None:
            continue
        globally_enabled = entity.enabled
        tools.append({
            "name": cap_value,
            "description": entity.description,
            "common": True,
            "sensitive": supporters[channel_id][1].sensitive,
            "enabled": globally_enabled and is_channel_tool_enabled(channel_id, cap_value),
            "globally_enabled": globally_enabled,
            "supporting_channels": sorted(supporters),
            "params": _serialize_params(entity),
        })

    tools.sort(key=lambda t: (t["common"], t["name"]))
    return tools


# ------------------------------------------------------------------
# 内部实现
# ------------------------------------------------------------------

def _collect_marked_methods(channel: Any) -> Dict[str, Tuple[Callable, ChannelToolMeta]]:
    """遍历类 MRO 收集 @channel_tool 标记的方法（子类覆盖优先）。"""
    marked: Dict[str, Tuple[Callable, ChannelToolMeta]] = {}
    for klass in type(channel).mro():
        for name, member in vars(klass).items():
            meta = getattr(member, _CHANNEL_TOOL_ATTR, None)
            if meta is None or name in marked:
                continue
            bound = getattr(channel, name, None)
            if callable(bound):
                marked[name] = (bound, meta)
    return marked


def _declares_capability(channel: Any, cap_value: str) -> bool:
    """频道是否声明了指定能力。"""
    try:
        return ChannelCapability(cap_value) in set(getattr(channel, "capabilities", set()) or set())
    except ValueError:
        return False


def _serialize_params(entity: Any) -> List[Dict[str, Any]]:
    """将实体参数元数据序列化为 Web API 友好的字典列表。"""
    params = entity.meta.get("params") or []
    return [
        {"name": p.name, "type": p.type, "required": p.required, "description": p.description}
        for p in params
    ]


def _tool_metadata(*, sensitive: bool, outbound: bool) -> dict[str, Any]:
    metadata: dict[str, Any] = {}
    if sensitive:
        metadata["risk"] = "CRITICAL"
    if outbound:
        metadata["outbound"] = True
    return metadata


def _register_specific_tool(channel_id: str, bound: Callable, meta: ChannelToolMeta) -> bool:
    """注册频道特有工具：显式名称原样生效，缺省 ``{channel_id}_{方法名}``。"""
    if meta.name:
        tool_name = meta.name
    else:
        base_name = getattr(bound, "__name__", "tool")
        tool_name = f"{channel_id}_{base_name}"

    description = meta.description or get_first_line(getattr(bound, "__doc__", None)) or tool_name
    tags = [channel_id, *meta.extra_tags]

    ok = EntityRegistry.register_tool(
        name=tool_name,
        func=_make_specific_handler(channel_id, tool_name, bound, meta),
        description=description,
        group=meta.group or "channel_ops",
        params=_normalize_target_params(extract_tool_params(bound)),
        tags=tags,
        source=f"channel.{channel_id}",
        catalog_brief=meta.catalog_brief,
        check_fn=_sensitive_check if meta.sensitive else None,
        meta=_tool_metadata(sensitive=meta.sensitive, outbound=meta.outbound),
    )
    if ok:
        _specific_tools.setdefault(channel_id, []).append(tool_name)
        _apply_persisted_state(tool_name, channel_id)
    else:
        log(f"频道特有工具注册失败(重名): {tool_name}", "WARNING", tag="通道")
    return ok


def _disabled_payload(channel_id: str, tool_name: str) -> str:
    return json.dumps({
        "success": False,
        "error": f"接口 {tool_name} 已在频道 '{channel_id}' 上被管理员禁用",
        "cause": ErrorCause.STATE.value,
        "channel_id": channel_id,
    }, ensure_ascii=False)


async def _run_outbound(
    channel_id: str, tool_name: str, fn: Callable, kwargs: Dict[str, Any], *, history_label: str = "",
) -> str:
    """会话投递类工具的统一出口：目标解析 → execute_send_action 管道。

    与手写 output 工具同一纪律：出站事实面判定、历史固化、失败归因全部
    经管道完成，频道工具本体只负责实际投递。kwargs 为 LLM 入参（target_id
    形态，未经 _prepare_call）；内容摘要按常见文本参数提取供事实面判定。
    """
    from .output_tools import SendTarget, execute_send_action

    target_id = str(kwargs.get("target_id") or kwargs.get("chat_id") or "")
    if not target_id:
        return json.dumps({
            "success": False,
            "error": f"{tool_name} 缺少 target_id（目标会话）参数",
            "cause": ErrorCause.PARAM.value,
            "channel_id": channel_id,
        }, ensure_ascii=False)
    if tool_name in _OUTBOUND_CAPABILITIES:
        label, field_name = _OUTBOUND_CAPABILITIES[tool_name]
        description = str(kwargs.get(field_name) or "").strip() if field_name else ""
        content = f"{label} {description}".rstrip()
    else:
        content = history_label or str(kwargs.get("content") or kwargs.get("text") or "")

    async def _invoke(ch: Any, target: SendTarget) -> Any:
        parameters = dict(kwargs)
        parameters.pop("target_id", None)
        parameters["chat_id"] = target.address
        if target.session_id:
            parameters["session_id"] = target.session_id
        parameters.pop("reply_to_message_id", None)
        if _has_param(fn, "reply_to_message_id"):
            parameters["reply_to_message_id"] = target.reply_to
        elif target.reply_to:
            if not (_accepts_var_kwargs(fn) or _has_param(fn, "reply_to")):
                raise ValueError("当前频道的该操作不支持指定回复引用")
            parameters["reply_to"] = target.reply_to
        call_kwargs = _prepare_call(fn, parameters, channel_id, resolved_type=target.channel_type)
        raw = fn(**call_kwargs)
        if inspect.isawaitable(raw):
            raw = await raw
        return raw

    result = await execute_send_action(
        channel_id=channel_id,
        target_id=target_id,
        operation=tool_name,
        invoke=_invoke,
        outbound_preview=content[:80] if content else tool_name,
        record_content=content,
        reply_to_message_id=str(kwargs.get("reply_to_message_id") or ""),
        session_id=str(kwargs.get("session_id") or ""),
    )
    return result


def _make_specific_handler(channel_id: str, tool_name: str, bound: Callable, meta: ChannelToolMeta) -> Callable:
    """特有工具薄封装：目标解析（chat_id/channel_type）+ 运行时开关守卫 + 结果规范化。

    会话投递类（meta.outbound）经统一发送管道执行，其余直调绑定方法。
    """
    async def _handler(**kwargs: Any) -> str:
        if not is_channel_tool_enabled(channel_id, tool_name):
            return _disabled_payload(channel_id, tool_name)
        if meta.outbound:
            try:
                return await _run_outbound(channel_id, tool_name, bound, kwargs, history_label=meta.history_label)
            except Exception as exc:
                payload = json.loads(error_from_exception(exc, action=f"执行 {tool_name}"))
                payload["success"] = False
                payload["channel_id"] = channel_id
                return json.dumps(payload, ensure_ascii=False)
        try:
            raw = bound(**_prepare_call(bound, kwargs, channel_id))
            if inspect.isawaitable(raw):
                raw = await raw
            return _normalize_result(raw, tool_name, channel_id)
        except Exception as exc:
            payload = json.loads(error_from_exception(exc, action=f"执行 {tool_name}"))
            payload["success"] = False
            payload["channel_id"] = channel_id
            return json.dumps(payload, ensure_ascii=False)

    _handler.__name__ = tool_name
    return _handler


def _rebuild_common_tool(cap_value: str) -> bool:
    """按当前支持频道集合重建通用能力工具（合并 schema + 路由 handler）。"""
    supporters = _common_methods.get(cap_value)
    if not supporters:
        return False

    method_name = CAPABILITY_METHOD_ALIAS.get(cap_value, cap_value)
    params = _merge_params(cap_value, supporters)
    sensitive = any(meta.sensitive for _, meta in supporters.values())
    description = _common_description(cap_value, supporters)
    briefs = sorted({meta.catalog_brief for _, meta in supporters.values() if meta.catalog_brief})

    ok = EntityRegistry.register_tool(
        name=cap_value,
        func=_make_common_handler(cap_value, method_name),
        description=description,
        group="channel_ops",
        params=params,
        tags=[cap_value],
        source="channel.auto",
        catalog_brief="、".join(briefs),
        check_fn=_sensitive_check if sensitive else None,
        meta=_tool_metadata(sensitive=sensitive, outbound=cap_value in _OUTBOUND_CAPABILITIES),
    )
    if ok:
        _apply_persisted_state(cap_value)
    return ok


def _merge_params(cap_value: str, supporters: Dict[str, Tuple[Callable, ChannelToolMeta]]) -> list:
    """合并各频道实现的参数 schema：并集，required 取交集，前置 channel_id。"""
    from core.entity import ToolParam

    merged: Dict[str, ToolParam] = {}
    required_in_all: Optional[set] = None
    for cid in sorted(supporters):
        bound, _ = supporters[cid]
        params = extract_tool_params(bound)
        required_names = {p.name for p in params if p.required}
        required_in_all = required_names if required_in_all is None else (required_in_all & required_names)
        for p in params:
            if p.name not in merged:
                merged[p.name] = p

    result = [ToolParam(
        name="channel_id", type="string", required=False,
        description="目标频道标识（缺省取当前会话频道）",
    )]
    if (cap_value in {"send_video", "send_audio"} and "reply_to_message_id" not in merged
            and any(_accepts_var_kwargs(fn) or _has_param(fn, "reply_to") for fn, _ in supporters.values())):
        merged["reply_to_message_id"] = ToolParam(
            name="reply_to_message_id", type="string", required=False,
            description="要回复的来信 reply_ref 或 message_id",
        )
    for p in merged.values():
        p.required = p.name in (required_in_all or set())
        result.append(p)
    return _normalize_target_params(result)


def _normalize_target_params(params: list) -> list:
    """将 schema 中的 chat_id 参数统一命名为 target_id（对齐 send_message 等手写工具）。

    适配器方法签名保持 chat_id 不变，handler 调用前由 _prepare_call 映射回去，
    避免 LLM 面对同语义两套参数名时泛化出错。
    """
    from dataclasses import replace as _dc_replace

    normalized = []
    for p in params:
        if p.name == "chat_id":
            p = _dc_replace(
                p,
                name="target_id",
                description=p.description or "目标会话/用户 ID",
            )
        normalized.append(p)
    return normalized


def _common_description(cap_value: str, supporters: Dict[str, Tuple[Callable, ChannelToolMeta]]) -> str:
    """取首个带 docstring 的实现首行作为工具描述。"""
    for cid in sorted(supporters):
        bound, meta = supporters[cid]
        desc = meta.description or get_first_line(getattr(bound, "__doc__", None))
        if desc:
            return desc
    return cap_value.replace("_", " ")


def _make_common_handler(cap_value: str, method_name: str) -> Callable:
    """创建通用能力工具 handler：路由到目标频道实例的同名业务方法。"""
    async def _handler(**kwargs: Any) -> str:
        from .manager import get_channel_manager

        channel_id = str(kwargs.pop("channel_id", "") or get_current_channel() or "")
        cm = get_channel_manager()
        ch = cm.get(channel_id) if channel_id else None
        if ch is None:
            return json.dumps({
                "success": False,
                "error": f"未确定目标频道（channel_id='{channel_id or '空'}'）",
                "cause": ErrorCause.NOT_FOUND.value,
                "supporting_channels": sorted(_common_methods.get(cap_value, {})),
                "hint": "请显式传入 channel_id（可用 list_channels 查看）",
            }, ensure_ascii=False)

        fn = getattr(ch, method_name, None)
        supporter = _common_methods.get(cap_value, {}).get(channel_id)
        if fn is None or supporter is None:
            return json.dumps({
                "success": False,
                "error": f"频道 '{channel_id}' 不支持 {cap_value}",
                "cause": ErrorCause.NOT_FOUND.value,
                "supporting_channels": sorted(_common_methods.get(cap_value, {})),
            }, ensure_ascii=False)

        if not is_channel_tool_enabled(channel_id, cap_value):
            return _disabled_payload(channel_id, cap_value)

        fn = supporter[0]
        if cap_value in _OUTBOUND_CAPABILITIES:
            try:
                return await _run_outbound(channel_id, cap_value, fn, kwargs)
            except Exception as exc:
                payload = json.loads(error_from_exception(exc, action=f"执行 {cap_value}"))
                payload["success"] = False
                payload["channel_id"] = channel_id
                return json.dumps(payload, ensure_ascii=False)
        try:
            call_kwargs = _prepare_call(fn, kwargs, channel_id)
            raw = fn(**call_kwargs)
            if inspect.isawaitable(raw):
                raw = await raw
            return _normalize_result(raw, cap_value, channel_id)
        except Exception as exc:
            payload = json.loads(error_from_exception(exc, action=f"执行 {cap_value}"))
            payload["success"] = False
            payload["channel_id"] = channel_id
            return json.dumps(payload, ensure_ascii=False)

    _handler.__name__ = cap_value
    return _handler


def _prepare_call(fn: Callable, kwargs: Dict[str, Any], channel_id: str, *, resolved_type: str = "") -> Dict[str, Any]:
    """调用前处理：target_id→chat_id 映射 + chat_id 前缀解析 + channel_type 自动注入 + 签名过滤。"""
    from .output_tools import _resolve_send_target

    # schema 层统一暴露 target_id（对齐手写 output 工具），适配器方法仍用 chat_id
    if "target_id" in kwargs and "chat_id" not in kwargs:
        kwargs["chat_id"] = kwargs.pop("target_id")
    accepts_kwargs = _accepts_var_kwargs(fn)
    if "chat_id" in kwargs and isinstance(kwargs["chat_id"], str):
        if resolved_type:
            resolved, channel_type, session = kwargs["chat_id"], resolved_type, ""
        else:
            resolved, channel_type, session = _resolve_send_target(channel_id, kwargs["chat_id"])
        if session and (accepts_kwargs or _has_param(fn, "session_id")):
            if kwargs.get("session_id") and kwargs["session_id"] != session:
                raise ValueError("目标子会话与 session_id 不一致")
            kwargs["session_id"] = session
        kwargs["chat_id"] = resolved
        if resolved_type and kwargs.get("channel_type") and kwargs["channel_type"] != channel_type:
            raise ValueError("目标类型与 channel_type 不一致")
        if (resolved_type or "channel_type" not in kwargs) and (accepts_kwargs or _has_param(fn, "channel_type")):
            kwargs["channel_type"] = channel_type
    if accepts_kwargs:
        return kwargs
    return _filter_kwargs(fn, kwargs)


def _accepts_var_kwargs(fn: Callable) -> bool:
    try:
        return any(
            p.kind == inspect.Parameter.VAR_KEYWORD
            for p in inspect.signature(fn).parameters.values()
        )
    except (TypeError, ValueError):
        return False


def _has_param(fn: Callable, name: str) -> bool:
    try:
        return name in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def _filter_kwargs(fn: Callable, kwargs: Dict[str, Any]) -> Dict[str, Any]:
    """按目标方法签名过滤参数（方法接受 **kwargs 时全透传）。"""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return kwargs
    params = sig.parameters.values()
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params):
        return kwargs
    return {k: v for k, v in kwargs.items() if k in sig.parameters}


def _normalize_result(raw: Any, cap_value: str, channel_id: str) -> str:
    """统一返回 JSON 字符串，并附带 channel_id。"""
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return raw
    else:
        parsed = raw
    if isinstance(parsed, dict):
        parsed.setdefault("channel_id", channel_id)
        return json.dumps(parsed, ensure_ascii=False)
    if parsed is None:
        return json.dumps({"success": True, "channel_id": channel_id}, ensure_ascii=False)
    return json.dumps({"success": True, "result": parsed, "channel_id": channel_id}, ensure_ascii=False)
