"""实体系统自省工具 — 查询实体目录和方法详情。

模型可见：分组列出简表，点名查询返回同组方法的完整定义，未命中项单列。
Token 影响：每次最多八项，共享一次分组提示和结果预算，重复名称只返回一份。
缓存影响：简表不扩充原生工具列表，首次点名的方法经门控后追加。
"""

from __future__ import annotations

import json
from typing import Annotated, Any, Dict

from pydantic import Field

from entities._sdk import (
    ErrorCause,
    entity,
    error_from_exception,
    tool,
    tool_error,
    tool_group_rounds_left,
)

from .network import check_network_proxy as check_network_proxy

entity("entity", "实体系统自省 - 查询实体目录、方法详情和配置管理")


@tool(name="query_entities", concurrency_safe=True, group="entity", tags=["core", "always"])
def query_entities(keyword: str = "", include_disabled: bool = False) -> str:
    """按功能关键词查找工具及所属分组，留空列出实体目录。

    Args:
        keyword: 工具或分组的名称、功能描述或标签中的关键词，如“运维”
        include_disabled: 设为 true 可同时查看已禁用的实体/分组
    """
    try:
        from core.entity import EntityRegistry, EntityType

        if keyword:
            results = EntityRegistry.search(keyword)
            if not include_disabled:
                results = [e for e in results if e.enabled]
            return json.dumps({
                "keyword": keyword,
                "count": len(results),
                "results": [
                    {
                        "name": e.name,
                        "type": e.entity_type.value,
                        "description": e.brief_description,
                        "enabled": e.enabled,
                        "group": e.group,
                    }
                    for e in results
                ],
            }, ensure_ascii=False)

        if include_disabled:
            groups: dict = {}
            for e in EntityRegistry.get_by_type(EntityType.TOOL):
                g = e.group or "default"
                if g not in groups:
                    groups[g] = {"group": g, "description": EntityRegistry.get_group_description(g),
                                 "tool_count": 0, "enabled_count": 0, "all_enabled": True}
                groups[g]["tool_count"] += 1
                if e.enabled:
                    groups[g]["enabled_count"] += 1
                else:
                    groups[g]["all_enabled"] = False
            catalog = sorted(groups.values(), key=lambda x: x["group"])
        else:
            catalog = EntityRegistry.get_entity_catalog()

        return json.dumps({
            "entity_count": len(catalog),
            "entities": catalog,
        }, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="查询实体目录")


_METHOD_LIMIT = 8
_MethodNames = Annotated[list[str], Field(min_length=1, max_length=_METHOD_LIMIT)]


def _method_details(group: str, names: list[str], *, single: bool) -> str | None:
    """只取点名的已启用方法。全部未命中时由调用方区分分组错误与方法错误。"""
    from core.entity import EntityRegistry

    schemas = EntityRegistry.get_tool_schema_by_names(names, group=group)
    if not schemas:
        return None
    response: dict[str, Any] = {"group": group, **_sleep_state(group)}
    if single:
        response["method"] = schemas[0]["function"]
    else:
        details = [schema["function"] for schema in schemas]
        response["method_details"] = details
        found = {item["name"] for item in details}
        if missing := [name for name in names if name not in found]:
            response["unavailable_methods"] = missing
    return json.dumps(response, ensure_ascii=False, separators=(",", ":"))


@tool(name="list_entity_methods", concurrency_safe=True, group="entity", tags=["always"])
def list_entity_methods(group: str, method: str = "", methods: _MethodNames | None = None) -> str:
    """浏览分组简表，或读取同组一个或多个方法的说明与参数，下一轮按实际可用列表调用。

    Args:
        group: query_entities 返回的分组名。只传此项时浏览方法简表
        method: 单个精确方法名，与 methods 二选一
        methods: 同组 1–8 个精确方法名，按顺序去重。omitted_methods 可单独再查
    """
    try:
        import difflib

        from core.entity import EntityRegistry
        from core.entity import EntityType as ET

        group = group.strip()
        method = method.strip()
        if methods is not None:
            if method:
                return tool_error("method 和 methods 只能填一项", cause=ErrorCause.PARAM, retryable=False)
            if (not isinstance(methods, list) or not 1 <= len(methods) <= _METHOD_LIMIT
                    or any(not isinstance(name, str) or not name.strip() for name in methods)):
                return tool_error(f"methods 需要 1–{_METHOD_LIMIT} 个非空方法名", cause=ErrorCause.PARAM,
                                  retryable=False)
            names = list(dict.fromkeys(name.strip() for name in methods))
        else:
            names = [method] if method else []

        if names:
            details = _method_details(group, names, single=methods is None)
            if details is not None:
                return details

        entities = EntityRegistry.get_by_group(group)
        tools = [
            e for e in entities
            if e.entity_type == ET.TOOL and e.enabled
        ]
        if not tools:
            catalog = EntityRegistry.get_entity_catalog()
            available = [c["group"] for c in catalog]
            tagged_groups = sorted({e.group or "default" for e in EntityRegistry.get_by_tag(group)
                                    if e.entity_type == ET.TOOL and e.enabled})
            suggestions = tagged_groups or difflib.get_close_matches(group, available, n=3, cutoff=0.5)
            return tool_error(f"实体分组 '{group}' 不存在或无可用方法",
                              cause=ErrorCause.NOT_FOUND, retryable=False,
                              hint=("该名称匹配工具标签而非可用分组，请从 did_you_mean 中选择实际分组查询。"
                                    if tagged_groups else "请使用 query_entities 返回目录中的分组名称。"),
                              group=group, available_groups=available,
                              did_you_mean=suggestions or None)

        if names:
            return tool_error(f"分组 '{group}' 中没有匹配的已启用方法", cause=ErrorCause.NOT_FOUND,
                              retryable=False, unavailable_methods=names,
                              hint="只传 group 浏览该组方法名，或用 query_entities 搜索所属分组。")

        index = [{"name": item.name, "description": item.brief_description} for item in tools]
        return json.dumps({
            "group": group,
            "description": EntityRegistry.get_group_description(group),
            **_sleep_state(group),
            "method_count": len(index),
            "methods": index,
        }, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="查询实体方法")


def _sleep_state(group: str) -> dict:
    """可沉睡分组的当前激活状态标注（非可沉睡分组返回空）。

    沉睡中的分组方法未注入工具列表，AI 无法直接调用——必须显式告知，
    否则 AI 会误以为方法可用而在"发现→调用失败→再发现"间死循环。
    """
    from core.entity import EntityRegistry

    if group not in EntityRegistry.get_sleepable_groups():
        return {}
    rounds_left = tool_group_rounds_left(group)
    if rounds_left > 0:
        from core.config import get_config_bool

        if get_config_bool("tool_activation_sticky", True):
            return {"sleeping": False, "sticky": True}
        return {"sleeping": False, "sticky": False, "active_rounds_left": rounds_left}
    return {
        "sleeping": True,
        "hint": f"所需方法若受沉睡限制且未出现在本轮工具列表，可用 activate_tool_group(group=\"{group}\") 唤醒。",
    }


def _serialize_config_items(group: str) -> list:
    """序列化指定配置组的配置项（PASSWORD 类型值掩码，密钥不出上下文）。"""
    from core.config import ConfigManager, ConfigRegistry, mask_secret

    items = []
    for item in ConfigRegistry.get_group_items(group):
        value = ConfigManager.get(item.key, item.default_value)
        if item.is_secret and isinstance(value, str) and value:
            value = mask_secret(value)
        items.append({
            "key": item.key,
            "description": item.description,
            "value": value,
            "default": item.default_value,
            "type": item.type_name,
            "editable": item.editable,
            "required": item.required,
            "enum_options": item.enum_options,
        })
    return items


@tool(name="list_config_groups", group="entity", tags=["core"], concurrency_safe=True)
def list_config_groups() -> str:
    """列出所有配置分组（频道 adapter/<id>、实体 entity/<name>、系统模块），供按分类浏览配置。"""
    try:
        from core.config import ConfigRegistry

        groups = [
            {"group": g, "item_count": len(ConfigRegistry.get_group_items(g))}
            for g in sorted(ConfigRegistry.get_all_groups())
        ]
        return json.dumps({
            "groups": groups,
            "hint": "用 get_entity_config 查看某频道/实体的配置详情（如 get_entity_config(\"qq\")），"
                    "用 update_entity_config 修改配置项",
        }, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="列出配置分组")


@tool(name="get_entity_config", group="entity", tags=["core"], concurrency_safe=True)
def get_entity_config(entity_name: str) -> str:
    """查看指定实体或频道的配置信息，包括当前值、默认值和配置描述。

    Args:
        entity_name: 实体/频道名称或关键词（支持模糊匹配，如 qq、telegram、ssh、web）
    """
    try:
        from core.config import ConfigRegistry
        from core.entity import EntityRegistry

        # 配置组直查（适配器可能未启用而无实体实例，组却已有 schema）
        for candidate in (entity_name, f"adapter/{entity_name}", f"entity/{entity_name}"):
            if candidate in ConfigRegistry.get_all_groups():
                return json.dumps({
                    "entity": entity_name,
                    "config_group": candidate,
                    "config_items": _serialize_config_items(candidate),
                }, ensure_ascii=False)

        metadata = EntityRegistry.get(entity_name)
        if metadata is None:
            results = EntityRegistry.search(entity_name)
            with_config = [e for e in results if e.config_group]
            if not with_config:
                return tool_error(f"未找到实体 '{entity_name}' 或该实体无配置",
                                  cause=ErrorCause.NOT_FOUND, retryable=False,
                                  hint="可用 list_config_groups 按分类浏览全部配置")
            groups = sorted({e.config_group for e in with_config})
            if len(groups) > 1:
                return tool_error(f"'{entity_name}' 匹配多个配置组", cause=ErrorCause.PARAM,
                                  retryable=False, candidates=groups,
                                  hint="用 candidates 中的完整配置组名重新查询")
            metadata = with_config[0]

        return json.dumps({
            "entity": metadata.name,
            "type": metadata.entity_type.value,
            "config_group": metadata.config_group,
            "config_items": _serialize_config_items(metadata.config_group),
        }, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="获取实体配置")


@tool(name="update_entity_config", group="entity", tags=["core"], risk="CRITICAL")
def update_entity_config(key: str, value: str) -> str:
    """修改配置项（实体/频道/系统统一入口，立即热更生效并持久化）。

    Args:
        key: 配置项键名（经 get_entity_config / list_config_groups 获取，如 qq_group_whitelist）
        value: 新的配置值（按声明类型自动转换并校验）
    """
    try:
        from core.config import ConfigRegistry
        from entities._sdk import save_config_value

        item = ConfigRegistry.get_item(key)
        if item is None:
            return tool_error(f"配置项 '{key}' 不存在", cause=ErrorCause.NOT_FOUND,
                              retryable=False,
                              hint="可用 list_config_groups / get_entity_config 查看可用配置项")
        if not item.editable:
            return tool_error(f"配置项 '{key}' 不可编辑", cause=ErrorCause.PERMISSION,
                              retryable=False)

        try:
            parsed = item.clamp(item.coerce_value(value))
        except ValueError as exc:
            return tool_error(str(exc), cause=ErrorCause.PARAM, retryable=False)
        if item.type_name == "enum" and item.enum_options and parsed not in item.enum_options:
            return tool_error(
                f"配置项 '{key}' 的值必须是 {item.enum_options} 之一",
                cause=ErrorCause.PARAM, retryable=False)

        save_config_value(key, parsed)

        return json.dumps({
            "success": True,
            "key": key,
            "new_value": parsed,
            "description": item.description,
        }, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="更新实体配置")


@tool(name="get_entity_status", concurrency_safe=True, group="entity", tags=["core"])
def get_entity_status(entity_name: str = "") -> str:
    """查看实体系统整体状态或指定实体的详细状态。

    Args:
        entity_name: 实体名称（为空返回整体统计）
    """
    try:
        from core.entity import EntityRegistry

        if not entity_name:
            stats = EntityRegistry.get_statistics()
            return json.dumps(stats, ensure_ascii=False)

        metadata = EntityRegistry.get(entity_name)
        if metadata is None:
            results = EntityRegistry.search(entity_name)
            if not results:
                return tool_error(f"未找到实体 '{entity_name}'",
                                  cause=ErrorCause.NOT_FOUND, retryable=False,
                                  hint="可用 query_entities 搜索可用实体")
            if len(results) > 1:
                return tool_error(f"'{entity_name}' 匹配多个实体", cause=ErrorCause.PARAM,
                                  retryable=False, candidates=[e.name for e in results[:20]],
                                  hint="用 candidates 中的完整实体名重新查询")
            metadata = results[0]

        info: Dict[str, Any] = {
            "name": metadata.name,
            "type": metadata.entity_type.value,
            "description": metadata.description,
            "enabled": metadata.enabled,
            "group": metadata.group,
            "source": metadata.source,
            "tags": metadata.tags,
            "config_group": metadata.config_group,
            "has_instance": metadata.instance is not None,
            "apis": metadata.get_registered_apis(),
        }
        if configs := metadata.get_all_configs():
            info["configs"] = configs

        return json.dumps(info, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="查询实体状态")


@tool(name="toggle_entity_group", group="entity", tags=["core"])
def toggle_entity_group(group: str, enabled: bool = True) -> str:
    """启用或禁用实体分组内的所有工具（与 Web 开关同路径，状态持久化，重启后保持）。

    Args:
        group: 实体分组名称（如 os、environment、web）
        enabled: true 启用，false 禁用
    """
    try:
        from core.entity import EntityRegistry

        count = EntityRegistry.set_group_enabled(group, enabled)

        return json.dumps({
            "success": True,
            "group": group,
            "enabled": enabled,
            "affected_count": count,
        }, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="切换实体分组状态")
