"""操作目录中的 MCP 关联与按页查询，Web 与模型共享注册时的参数快照。

模型看到与具体服务绑定的注册名、工具数量和分页位置。
Token 随当前页增长，默认至多 12 个服务与 32 个工具名。
缓存仅受当前工具结果影响，服务状态不进稳定前缀。
"""

from __future__ import annotations

from typing import Any

from core.entity import EntityMetadata, EntityRegistry, EntityType

from . import executor, framework

_SERVER_LIMIT = 12
_TOOL_LIMIT = 32


def _entry(server: str, name: str) -> EntityMetadata | None:
    meta = EntityRegistry.get(name)
    if (meta is not None and meta.entity_type == EntityType.TOOL
            and meta.source == "mcp" and meta.group == f"mcp:{server}"):
        return meta
    return None


def _params(meta: EntityMetadata) -> list[dict[str, Any]]:
    return [
        {"name": p.name, "description": p.description, "type": p.type, "required": p.required, "enum": p.enum}
        for p in meta.meta.get("params", [])
    ]


def tool_details(server: str = "") -> list[dict[str, Any]]:
    """Web 选择面板只列当前服务仍持有的注册名。"""
    gateway = executor.mcp_gateway()
    connected = gateway.connected_servers() if gateway else {}
    return [
        {"server": owner, "name": meta.name, "description": meta.description, "params": _params(meta)}
        for owner in ([server] if server else sorted(connected))
        for name in sorted(connected.get(owner, []))
        if (meta := _entry(owner, name)) is not None
    ]


def link_tool(server: str, tool: str, note: str) -> framework.OperationSpec:
    """优先精确注册名，服务端原名只能在指定服务内唯一匹配。"""
    gateway = executor.mcp_gateway()
    if gateway is None:
        raise RuntimeError("MCP 网关未就绪")
    registered = gateway.connected_servers().get(server)
    if registered is None:
        raise RuntimeError(f"服务未连接: {server}")
    if tool in registered:
        meta = _entry(server, tool)
    else:
        matches = [entry for name in registered if (entry := _entry(server, name)) is not None
                   and entry.meta.get("mcp_original_name") == tool]
        meta = matches[0] if len(matches) == 1 else None
    if meta is None:
        raise ValueError(f"无法确定 {server} 的工具 {tool}，用 operation_status(server=...) 查询注册名")
    return framework.register_mcp_operation(
        server=server, tool=meta.name, original_tool=meta.meta.get("mcp_original_name") or meta.name,
        annotation=note, description=meta.description, params=_params(meta),
    )


def inventory_page(
    servers: list[dict[str, Any]], connected: dict[str, list[str]], server: str, offset: int,
) -> dict[str, Any]:
    """首层按服务翻页，指定服务后按工具翻页。工具名总数限制适用于整页。"""
    by_name = {s["name"]: s for s in servers}
    for name in connected:
        by_name.setdefault(name, {"name": name})
    if server and server not in by_name:
        raise ValueError(f"未找到 MCP 服务: {server}")
    names = [server] if server else list(by_name)[offset:offset + _SERVER_LIMIT]
    rows: list[dict[str, Any]] = []
    tools: dict[str, list[str]] = {}
    more: list[str] = []
    budget = _TOOL_LIMIT
    for name in names:
        entry = by_name[name]
        registered = connected.get(name, [])
        row: dict[str, Any] = {k: entry[k] for k in ("name", "enabled", "channel_only") if k in entry}
        row.update(connected=name in connected, tool_count=len(registered))
        rows.append(row)
        if name in connected:
            start = offset if server else 0
            tools[name] = registered[start:start + budget]
            budget -= len(tools[name])
            if not server and len(registered) > len(tools[name]):
                more.append(name)
    result: dict[str, Any] = {
        "servers": rows, "tools": tools, "total_servers": len(by_name), "connected_servers": len(connected),
    }
    if more:
        result["more_tools"] = more
    total = len(connected.get(server, [])) if server else len(by_name)
    end = offset + (_TOOL_LIMIT if server else _SERVER_LIMIT)
    if end < total:
        result["next_offset"] = end
    return result
