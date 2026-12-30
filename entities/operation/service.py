"""操作服务面 — Web 路由与操作核心（framework/executor）之间的收口。"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from . import catalog, executor, framework


class OperationService:
    """操作目录、执行与 MCP 注册的 Web 服务面。"""

    async def control(self, action: str, revision: int) -> Dict[str, Any]:
        """Web 与 AI 共用独占控制器；不会提供绕过门控的坐标执行入口。"""
        from .desktop import get_controller
        return await get_controller().control(action, revision)

    async def change_policy(self, action: str, revision: int) -> Dict[str, Any]:
        """仅用户端提供的分享范围与指路开关。"""
        from .desktop import get_controller
        return await get_controller().change_policy(action, revision)

    def preview(self, operation_id: str) -> str | None:
        """只返回当前操作短期定位图的已授权路径，不接受文件名。"""
        from .desktop import get_controller
        preview = get_controller().preview
        return preview.image() if preview and preview.operation_id == operation_id else None

    def operations(self) -> List[Dict[str, Any]]:
        return [
            {
                "id": s.id, "kind": s.kind, "title": s.title,
                "description": s.description, "annotation": s.annotation,
                "enabled": s.enabled, "server": s.server, "tool": s.tool,
                "params": s.params, "removable": s.removable,
            }
            for s in framework.list_operations()
        ]

    async def status(self) -> Dict[str, Any]:
        return await executor.status()

    def mcp_tools(self, server: str = "") -> List[Dict[str, Any]]:
        """已连接 server 的工具详情（注册面板选择用；server 空则全量）。"""
        return catalog.tool_details(server)

    def register_mcp(self, server: str, tool: str, note: str = "") -> Dict[str, Any]:
        try:
            spec = catalog.link_tool(server, tool, note)
        except (OSError, ValueError, RuntimeError) as exc:
            return {"ok": False, "error": f"关联失败: {exc}"}
        return {"ok": True, "op_id": spec.id}

    def update(self, op_id: str, *, note: Optional[str], enabled: Optional[bool]) -> Dict[str, Any]:
        try:
            ok = framework.update_operation(op_id, note=note, enabled=enabled)
        except (OSError, ValueError) as exc:
            return {"ok": False, "error": f"更新失败: {exc}"}
        return {"ok": ok, "error": "" if ok else "操作不存在"}

    def remove(self, op_id: str) -> Dict[str, Any]:
        try:
            ok = framework.remove_operation(op_id)
        except (OSError, ValueError) as exc:
            return {"ok": False, "error": f"移除失败: {exc}"}
        return {"ok": ok, "error": "" if ok else "操作不存在或不可删除"}

    async def execute(self, op_id: str, args: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Web 发起的操作执行（仅 MCP 操作——桌面动作需要屏幕坐标与上下文，
        AI 的 desktop_act 才是正确入口）。"""
        spec = framework.get_operation(op_id)
        if spec is None:
            return {"ok": False, "error": f"操作不存在: {op_id}"}
        if spec.kind != framework.KIND_MCP:
            return {"ok": False, "error": "桌面动作请在对话中由 AI 执行（desktop_act）"}
        return await executor.execute(op_id, args or {})
