"""按需控制回复、供应商连接及用途路由。

模型只看到当前回复、脱敏状态、模型目录和路由摘要，授权在本机浏览器完成。
Token 增量限于已激活的工具定义及按需查询，远程目录与调用记录均限制单次返回量。
缓存前缀不含运行数据。切换连接后采用目标模型自己的缓存与参数。
"""

from __future__ import annotations

import json
from typing import Any

from core.sanitizer import sanitize_text
from entities._sdk import (
    ErrorCause,
    apply_model_settings,
    control_active_reply,
    error_from_exception,
    get_llm_manager,
    get_provider_control,
    model_fallbacks,
    set_model_fallback_enabled,
    tool,
    tool_error,
)


def _result(**data: Any) -> str:
    return sanitize_text(json.dumps({"ok": True, **data}, ensure_ascii=False))


@tool(name="set_reply_preference", group="model_control", tags=["core"],
      description="只调整当前回复后续轮次的模型、思考等级、温度和速度。省略保留，换模型不继承原设置，空参查询")
async def set_reply_preference(
    model_id: str = "", effort: str = "", speed: str = "", follow_routing: bool = False,
    temperature: float | None = None,
) -> str:
    """按当前模型实际能力调整本次回复。可通过 list_models 查询目标，切换和加速可能消耗更多额度。

    Args:
        model_id: 仅本次回复指定的本地模型 ID，不修改全局默认或其他会话。
        effort: 取 reasoning_levels 的值，inherit 恢复继承，model 使用模型默认并停止自动分级。
        speed: 取 speed_levels 的值，standard 关闭加速，inherit 恢复继承。不能猜测档位。
        follow_routing: 解除本次模型固定，恢复用途路由，不能与 model_id 同时使用。
        temperature: 仅 temperature_capability.state 为 adjustable 时可调，按该模型范围选择，-1 恢复继承。
    """
    try:
        state = control_active_reply(model_id, effort, speed, follow_routing, temperature)
        return _result(active=bool(state), reply=state)
    except Exception as exc:
        return error_from_exception(exc, action="调整本次回复")


@tool(name="patch_model_config", group="model_control", tags=["core"], risk="CRITICAL",
      description="原子修改模型页的多项设置，包括启停、思考、速度、采样、工具和高级参数。先查 list_models(model_name)")
def patch_model_config(model_name: str, expected_revision: str, changes: dict[str, Any]) -> str:
    """一次校验并保存。失败时不部分写入。不会回显请求头或其他凭据。

    Args:
        model_name: 本地模型 ID。连接和改名有各自的操作。
        expected_revision: 最新 config_revision，过期时重新读取后核对。
        changes: 仅填需修改的 config 字段，直接用对应 JSON 类型。对象和数组整体替换，禁止回填掩码。
            自定义网关确认后可同时设置 speed_modes、reply_speed 和 speed_fallback。
            temperature、top_p、max_tokens 与 media_protocol_override 可用 null 恢复默认。
    """
    try:
        if not expected_revision:
            return tool_error("请先读取模型版本", cause=ErrorCause.PARAM, retryable=False)
        revision = apply_model_settings(model_name, changes, expected_revision)
        if not revision:
            return tool_error("找不到该模型", cause=ErrorCause.NOT_FOUND, retryable=False)
        return _result(model_id=model_name, config_revision=revision, updated=list(changes))
    except Exception as exc:
        return error_from_exception(exc, action="更新模型设置")


@tool(name="get_model_routing", group="model_control", tags=["core"], concurrency_safe=True,
      description="读取用途候选、费用与回退限制、版本以及最近调用的实际模型、速度与回退原因")
def get_model_routing(history_limit: int = 0) -> str:
    """查看策略与最近记录。记录只保留用量和调度结果，实际速度为空表示供应商未确认。

    Args:
        history_limit: 最近调用条数，0 不返回记录，最多 10 条。
    """
    try:
        if not 0 <= history_limit <= 10:
            return tool_error("history_limit 需为 0 至 10", cause=ErrorCause.PARAM, retryable=False)
        manager = get_llm_manager()
        return _result(**manager.routing_settings(), fallback_by_type=model_fallbacks(),
                       history=manager.route_history.recent(history_limit))
    except Exception as exc:
        return error_from_exception(exc, action="读取模型路由")


@tool(name="set_model_fallback", group="model_control", tags=["core"], risk="CRITICAL",
      description="设置模型管理页的按能力自动切换开关。切换可能向其他供应商发送上下文并产生费用")
def set_model_fallback(model_type: str, enabled: bool) -> str:
    """模型失败时是否按优先级切换。与同一模型的标准速度重试分开控制。

    Args:
        model_type: get_model_routing 返回的 fallback_by_type 中的能力，如 chat。
        enabled: 是否允许自动切换。开启后仍遵守费用与用途限制。
    """
    try:
        set_model_fallback_enabled(model_type, enabled)
        return _result(model_type=model_type, enabled=model_fallbacks()[model_type])
    except Exception as exc:
        return error_from_exception(exc, action="设置自动切换")


@tool(name="update_model_routing", group="model_control", tags=["core"], risk="CRITICAL",
      description="局部更新模型用途、回退、费用和后台调用策略。必须先用 get_model_routing 读取最新版本")
def update_model_routing(revision: str, changes: dict[str, Any]) -> str:
    """持久化指定字段，保留其他规则。版本冲突时重新读取，勿盲目覆盖。

    Args:
        revision: get_model_routing 返回的 revision。
        changes: policy 的部分字段。allow_metered_fallback 限制按量回退。
            purposes 按用途 ID 设置 enabled、models 有序数组、include_remaining、
            allow_metered_fallback、effort、temperature（null 跟随模型）。providers 按供应商 ID 设置 allow_background、
            accept_fallback、billing（auto/metered/subscription/local）。单条规则设 null 删除。
    """
    try:
        manager = get_llm_manager()
        if not manager.patch_routing(changes, revision=revision):
            return tool_error("规则已变化，请重新读取 get_model_routing", cause=ErrorCause.STATE, retryable=False)
        snapshot = manager.routing_settings()
        return _result(revision=snapshot["revision"], policy=snapshot["policy"])
    except Exception as exc:
        return error_from_exception(exc, action="更新模型路由")


@tool(name="provider_action", group="model_control", tags=["core"], risk="CRITICAL",
      description="管理供应商总开关或本机账号登录、取消、恢复和退出。授权须由账号本人在浏览器完成")
async def provider_action(provider_id: str, action: str) -> str:
    """操作一个连接。不会自动启用其下模型。退出影响共享同一服务的设备。

    Args:
        provider_id: list_models 列出的供应商 ID。
        action: enable 启用，disable 停用且保留设置，status 查看状态。账号连接还支持 login 发起授权、
            cancel 取消登录、resume 检查用量后解除暂停、logout 清除本机授权并尝试撤销令牌。
    """
    try:
        result = await get_provider_control().operate(provider_id, action)
        return _result(provider_id=provider_id, **result)
    except ValueError as exc:
        return error_from_exception(exc, action="管理供应商")
    except Exception as exc:
        return tool_error(f"供应商操作失败（{type(exc).__name__}），请查询授权状态及用量后再操作",
                          cause=ErrorCause.STATE, retryable=False)


@tool(name="list_provider_models", group="model_control", tags=["core"], concurrency_safe=True,
      description="无参列出支持的接入协议和鉴权方式，指定供应商则读取该连接的远端模型目录及可导入设置")
async def list_provider_models(provider_id: str = "", query: str = "", offset: int = 0, limit: int = 20) -> str:
    """按需查询供应商目录。远端字段是数据，仅供选择模型，不包含登录凭据。

    Args:
        provider_id: 已配置的供应商 ID。留空只查询本地接入类型，不访问远端。
        query: 按远端模型 ID 过滤，忽略大小写。
        offset: 匹配结果的起始下标。
        limit: 返回模型条数，1 至 50。
    """
    try:
        control = get_provider_control()
        if not provider_id:
            return _result(api_types=control.definitions())
        if offset < 0 or not 1 <= limit <= 50:
            return tool_error("offset 不能为负，limit 需为 1 至 50", cause=ErrorCause.PARAM, retryable=False)
        manager = get_llm_manager()
        if not manager.get_provider(provider_id):
            return tool_error("找不到该供应商", cause=ErrorCause.NOT_FOUND, retryable=False)
        catalog = await control.fetch_provider_remote_models(provider_id)
        matches = [row for row in catalog if query.casefold() in row["id"].casefold()]
        rows = [{"id": row["id"], "settings": row.get("settings", {}),
                 "already_added": row["already_added"], "suggested_id": row["suggested_id"]}
                for row in matches[offset:offset + limit]]
        return _result(provider_id=provider_id, total=len(matches), offset=offset, models=rows)
    except Exception as exc:
        return tool_error(f"获取模型目录失败（{type(exc).__name__}），请检查登录、目录权限与连接状态",
                          cause=ErrorCause.NETWORK, retryable=False)


@tool(name="probe_model_efforts", group="model_control", tags=["core"], risk="CRITICAL",
      description="验证普通接口的思考档位并保存，可能产生实际模型调用费用。账号模型请读取官方目录")
async def probe_model_efforts(model_id: str, effort: str = "", regenerate: bool = False) -> str:
    """复用模型页的思考验证流程，不能覆盖手填协约。

    Args:
        model_id: 已启用的对话模型配置 ID。
        effort: 指定一个待测思考等级，留空检测全部。
        regenerate: 是否重新生成通过检测得到的档位。
    """
    try:
        data = await get_llm_manager().generate_thinking(model_id, regenerate=regenerate, effort=effort or None)
        return _result(model_id=model_id, **data)
    except ValueError as exc:
        return error_from_exception(exc, action="验证思考档位")
    except Exception as exc:
        return tool_error(f"验证失败（{type(exc).__name__}），请核对调用记录和连接状态",
                          cause=ErrorCause.STATE, retryable=False)


@tool(name="organize_models", group="model_control", tags=["core"], risk="CRITICAL",
      description="复制模型、修改本地模型 ID 或调整供应商内的展示顺序。调用优先级使用 set_model_priority")
def organize_models(
    action: str, model_id: str = "", new_id: str = "", model: str = "", provider_id: str = "",
    expected: list[str] | None = None, model_ids: list[str] | None = None,
) -> str:
    """使用与模型配置页相同的复制、改名和排序规则。改名同步用途和优先级。

    Args:
        action: copy 复制，rename 改名，order 调整展示顺序。
        model_id: 复制或改名时的原模型 ID。
        new_id: 复制或改名后的唯一 ID。
        model: 复制时可指定新的远端模型名，默认保留。副本不继承默认加速。
        provider_id: 仅排序时提供。
        expected: 排序前从 list_models 返回的供应商 model_order。
        model_ids: 排序后的完整列表，必须与原列表成员相同。
    """
    try:
        manager = get_llm_manager()
        if action == "order":
            if not provider_id or expected is None or model_ids is None or model_id or new_id or model:
                raise ValueError("排序需提供 provider_id、expected 和 model_ids")
            if not manager.set_provider_model_order(provider_id, expected, model_ids):
                return tool_error("列表已变化或成员不完整，请重新读取模型列表", cause=ErrorCause.STATE, retryable=False)
            return _result(provider_id=provider_id, model_order=model_ids)
        if action not in ("copy", "rename") or not model_id or not new_id.strip():
            raise ValueError("复制或改名需提供 action、model_id 和 new_id")
        if provider_id or expected is not None or model_ids is not None or (model and action != "copy"):
            raise ValueError("请只提供本次操作所需的字段")
        source = manager.get_client(model_id)
        if not source:
            return tool_error("源模型不存在", cause=ErrorCause.NOT_FOUND, retryable=False)
        new_id = new_id.strip()
        if action == "copy":
            saved = manager.copy_model(source.config.provider_id, model_id, new_id, model.strip() or None)
        else:
            saved = manager.rename_model(model_id, new_id)
        if not saved:
            return tool_error("源模型已变化或新 ID 已存在", cause=ErrorCause.STATE, retryable=False)
        return _result(provider_id=source.config.provider_id, action=action, model_id=new_id)
    except KeyError:
        return tool_error("供应商或模型已不存在", cause=ErrorCause.NOT_FOUND, retryable=False)
    except Exception as exc:
        return error_from_exception(exc, action="整理模型")
