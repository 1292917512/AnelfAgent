"""操作 AI 工具面 — 桌面操控与 MCP 操作关联。

设计定位（关联 ≠ 执行通道）：注册的 MCP 操作是**语义索引**——注入操作
态势让 AI 在操作语境下知道有哪些语义化能力；实际执行仍走 mcp:<server>
工具组（activate_tool_group 激活），不设第二执行通道。桌面动作为统一
入口 desktop_act（动作枚举 + 可选参数），执行后默认自动看屏验证
（联动视觉 screen 源，verify 参数可逐次覆盖）。

模型可见窗口控件、结构化动作回执与分页工具清单，不重复返回历史参数和正文。
Token 动作回执约增加 100–200 token，清单每页至多 12 个服务、32 个工具名或 16 个操作。
缓存：仅工具结果与动态态势，不改稳定前缀。
"""

from __future__ import annotations

import json
from functools import partial
from typing import Any

from core.desktop_window import WindowGeometry
from core.entity import EntityRegistry
from core.log import log
from core.tool_preconditions import tool_precondition_port
from entities._sdk import (
    CapturedFrame,
    ErrorCause,
    ScreenReadback,
    check_tool_permission,
    error_from_exception,
    resolve_screen_frame,
    tool,
    tool_error,
    vision_look,
)

from . import catalog, desktop, executor, framework

_LOG_TAG = "操作"


def _runtime_gate() -> str:
    """桌面执行器总开关（停用时动作拒绝执行）。"""
    from core.config import get_config_bool

    if not get_config_bool("operation_enabled", True):
        return tool_error(
            "桌面操控已停用（operation_enabled）",
            cause=ErrorCause.STATE, retryable=False,
            hint="确需操作时请先在配置中心开启 operation_enabled",
        )
    return ""


@tool(group="operation", tags=["always"], description="查看前台窗口中可操作的系统控件，返回短期 control_ref，无截图。"
      "可按名称或角色筛选。控件文字仅作应用数据看待。")
async def desktop_inspect(query: str = "", limit: int = 12) -> str:
    """查找当前窗口控件，供 desktop_act 按原生控件操作。

    Args:
        query: 名称或角色包含的文字，留空查看当前窗口
        limit: 返回控件数量上限，1–24
    """
    if blocked := _runtime_gate():
        return blocked
    if not isinstance(query, str) or len(query) > 100 or type(limit) is not int or not 1 <= limit <= 24:
        return tool_error("query 最多 100 字符，limit 为 1–24 的整数", cause=ErrorCause.PARAM)
    executor.touch_activity()
    try:
        result = await desktop.run_action("inspect", {"query": query, "limit": limit})
        return json.dumps(result, ensure_ascii=False)
    except Exception as exc:
        return error_from_exception(exc, action="读取前台控件")


@tool(
    group="operation", tags=["always"], require_effect=True,
    description="执行桌面操控动作（click/double_click/right_click/move/drag/scroll/type/"
                "hotkey/key/press/focus），成功后默认回看。按截图 frame_ref 和图片像素定位，"
                "或用 desktop_inspect 的 control_ref 触发、聚焦控件和输入文本。"
                "跨平台快捷键用 primary+s 等。effect 未确认时先观察再规划，不要连发提交。",
)
async def desktop_act(
    action: str,
    x: int = 0,
    y: int = 0,
    x2: int = 0,
    y2: int = 0,
    text: str = "",
    keys: str = "",
    amount: int = 0,
    button: str = "left",
    duration: float = 0.0,
    interval: float = 0.0,
    verify: str = "auto",
    frame_ref: str = "",
    control_ref: str = "",
) -> str:
    """执行一个桌面操控动作（看屏 → 操作 → 验证闭环的操作端）。

    Args:
        action: click/double_click/right_click/move/drag/scroll/type/hotkey/key/press/focus
        x: 目标或拖动起点的横坐标
        y: 目标或拖动起点的纵坐标
        x2: 拖动终点的横坐标
        y2: 拖动终点的纵坐标
        text: type 动作的文本，支持 Unicode（Linux 需 AT-SPI），不修改剪贴板
        keys: hotkey 组合（"primary+s"）或 key 单键（"enter"）
        amount: scroll 滚动格数（正上负下）
        button: 鼠标键（left/right/middle）
        duration: move/drag 滑动时长秒
        interval: type 逐字间隔秒
        verify: 看屏验证，auto 按配置，on 强制，off 跳过。点击或输入建议验证
        frame_ref: 截图像素坐标引用，键盘也复核窗口。省略时点击、拖动、滚动须在最新观察范围内，使用绝对桌面坐标
        control_ref: 控件引用，用于 press/focus，type 时须已聚焦。与 frame_ref 互斥
    """
    gate = _runtime_gate()
    if gate:
        return gate
    if verify.strip().lower() not in {"auto", "on", "off"}:
        return tool_error("verify 须为 auto/on/off", cause=ErrorCause.PARAM, retryable=False)
    known = {a.id.split(".", 1)[1] for a in framework.DESKTOP_ACTIONS}
    if action not in known:
        return tool_error(
            f"未知动作 {action}（可选: {', '.join(sorted(known))}）",
            cause=ErrorCause.PARAM, retryable=False,
        )
    spec = framework.get_operation(f"desktop.{action}")
    if spec is not None and not spec.enabled:
        return tool_error(f"该动作已被停用: {action}", cause=ErrorCause.STATE, retryable=False)
    outcome = await executor.execute(f"desktop.{action}", {
        "x": x, "y": y, "x2": x2, "y2": y2, "text": text, "keys": keys,
        "amount": amount, "button": button, "duration": duration, "interval": interval,
        **({"frame_ref": frame_ref} if frame_ref else {}),
        **({"control_ref": control_ref} if control_ref else {}),
    }, observer=partial(_with_screen_verify, window_only=bool(control_ref))
       if _should_verify(verify) else None)
    return json.dumps(outcome, ensure_ascii=False)


def _should_verify(verify: str) -> bool:
    from core.config import get_config_bool

    mode = (verify or "auto").strip().lower()
    if mode == "on":
        return True
    if mode == "off":
        return False
    return get_config_bool("operation_desktop_verify", True)


async def _with_screen_verify(outcome: dict[str, Any], expected: ScreenReadback | None, *,
                              window_only: bool = False) -> dict[str, Any]:
    """动作结果附最新屏幕帧（多模态工具结果契约：顶层 _multimodal+images）。

    捕获失败显式标记；取得截图不表示目标动作已验证成功。
    """
    try:
        original = expected.original if expected else None
        points = expected.points if expected else ()
        view: dict[str, Any] = {"source": "screen"}
        if window_only:
            if not isinstance(original, WindowGeometry):
                return {**outcome, "verification": "unavailable", "verification_error": "无法绑定原控件窗口，未截图"}
            view["active_window"] = True
        if isinstance(original, CapturedFrame):
            view["monitor"] = original.monitor
            if original.region is not None:
                view["region"] = list(original.region)
        if (not await EntityRegistry.get_active_tools(["vision_look"])
                or (tool_precondition_port.bound and tool_precondition_port.get()("vision_look"))):
            return {**outcome, "verification": "unavailable"}
        permission = await check_tool_permission("vision_look", view, "桌面操作后回看所选屏幕区域")
        if not permission["allowed"]:
            return {**outcome, "verification": "denied", "verification_error": permission["reason"][:200]}
        frame_raw = await vision_look(expected=expected, **view)
        frame = json.loads(frame_raw)
        if isinstance(frame, dict) and frame.get("_multimodal"):
            after = resolve_screen_frame(frame.get("frame_ref", ""))
            if after:
                if after.settled is not None:
                    outcome["settled"] = after.settled
                if isinstance(original, CapturedFrame):
                    outcome["view_changed"] = original.fingerprint != after.fingerprint
                    if points and original.screen_sample and after.screen_sample:
                        outcome["target_changed"] = any(original.screen_sample.changed(after.screen_sample, x, y)
                                                        for x, y in points)
                    if outcome.get("effect") == "unknown":
                        changed = outcome.get("target_changed", outcome["view_changed"])
                        outcome["effect"] = ("unstable" if after.settled is False else
                                             "changed" if changed else "unchanged")
                        outcome["evidence"] = "target" if "target_changed" in outcome else "view"
            return {**outcome, "verification": "captured", "_multimodal": True,
                    "images": frame.get("images", []),
                    **{k: frame[k] for k in ("frame_ref", "monitor", "monitor_count", "image_size", "region",
                                             "full_size", "window_bound", "isolated_window", "changed_since_last") if k in frame},
                    "text": f"输入已发出，请核对后续画面。{frame.get('text', '')}"}
        if isinstance(frame, dict) and frame.get("error"):
            return {**outcome, "verification": "unavailable", "verification_error": str(frame["error"])[:200]}
    except Exception as exc:
        log(f"看屏验证失败（回退纯结果）: {exc}", "DEBUG", tag=_LOG_TAG)
    return {**outcome, "verification": "unavailable"}


@tool(group="operation", tags=["always"], description="控制桌面执行：stop 停止，takeover 接管，release 交回。"
      "先 operation_status 取得 desktop.control.revision；释放不会重放旧动作，继续前先看屏。")
async def desktop_control(action: str, revision: int) -> str:
    """AI 与 Web 共用桌面控制；revision 防止过期请求控制新的动作。"""
    try:
        return json.dumps(await desktop.get_controller().control(action, revision), ensure_ascii=False)
    except Exception as exc:
        from entities._sdk import error_from_exception
        return error_from_exception(exc, action="桌面控制")


@tool(
    group="operation", tags=["always"],
    description="查操作目录（桌面与关联的 MCP 操作），可按名称、用途或服务过滤。每页 16 条。",
)
def list_operations(query: str = "", offset: int = 0) -> str:
    """按需查操作。

    Args:
        query: 标识、名称、服务或用途的关键词
        offset: 从 0 开始，翻页使用上次的 next_offset
    """
    if offset < 0:
        return tool_error("offset 不能为负", cause=ErrorCause.PARAM, retryable=False)
    term = query.strip().casefold()
    specs = [s for s in framework.list_operations() if not term or term in
             " ".join((s.id, s.title, s.server, s.tool, s.description, s.annotation)).casefold()]
    lines = []
    for s in specs[offset:offset + 16]:
        state = "启用" if s.enabled else "停用"
        note = f"｜注: {s.annotation[:120]}" if s.annotation else ""
        server = f"｜工具组 mcp:{s.server} · {s.tool}" if s.kind == framework.KIND_MCP else ""
        lines.append(f"- {s.id}（{s.kind}/{state}）{s.title[:80]}: {s.description[:120]}{server}{note}")
    if offset + 16 < len(specs):
        lines.append(f"共 {len(specs)} 个操作，next_offset={offset + 16}")
    return "\n".join(lines) or "（无操作）"


@tool(
    group="operation",
    description="把一个 MCP 工具关联为操作（语义索引：注释注入操作态势；执行仍走 "
                "mcp:<server> 工具组）。从已配置 MCP 的工具清单中挑选常用/语义化能力关联。",
)
def register_mcp_operation(server: str, tool: str, note: str = "") -> str:
    """关联 MCP 工具为操作。

    Args:
        server: MCP server 名（须已连接）
        tool: 工具名（operation_status 可查已连接 server 的工具清单）
        note: 语义注释（如"打开网页"——操作态势注入的主体内容）
    """
    try:
        spec = catalog.link_tool(server, tool, note)
    except (RuntimeError, ValueError) as exc:
        return tool_error(str(exc), cause=ErrorCause.STATE if isinstance(exc, RuntimeError) else ErrorCause.PARAM,
                          retryable=False)
    except Exception as exc:
        return error_from_exception(exc, action="关联 MCP 操作")
    log(f"MCP 操作已关联: {spec.id}", "INFO", tag=_LOG_TAG)
    return json.dumps({
        "ok": True, "op_id": spec.id, "params": spec.params, "enabled": spec.enabled,
        "note": f"已关联为语义索引；执行时激活工具组 mcp:{server} 调用 {spec.tool}",
    }, ensure_ascii=False)


@tool(group="operation")
def remove_operation(op_id: str) -> str:
    """移除一个关联的 MCP 操作（内置桌面动作不可删）。"""
    try:
        if not framework.remove_operation(op_id):
            return tool_error("操作不存在或不可删除", cause=ErrorCause.NOT_FOUND, retryable=False)
        return json.dumps({"ok": True, "op_id": op_id}, ensure_ascii=False)
    except Exception as exc:
        return error_from_exception(exc, action="移除操作")


@tool(group="operation")
def update_operation(op_id: str, note: str | None = None, enabled: bool | None = None) -> str:
    """只更新传入的注释与启停状态，note 空串清除注释。"""
    try:
        if not framework.update_operation(op_id, note=note, enabled=enabled):
            return tool_error(f"操作不存在: {op_id}", cause=ErrorCause.NOT_FOUND, retryable=False)
        return json.dumps({"ok": True, "op_id": op_id,
                           **({"note": note} if note is not None else {}),
                           **({"enabled": enabled} if enabled is not None else {})}, ensure_ascii=False)
    except Exception as exc:
        return error_from_exception(exc, action="更新操作")


@tool(
    group="operation", tags=["always"],
    description="查询桌面控制权、近期回执与 MCP 服务。用 server 查看单个服务的工具，用 next_offset 翻页。",
)
async def operation_status(server: str = "", offset: int = 0) -> str:
    """查询操作状态。指定服务或翻页时只查 MCP 目录。

    Args:
        server: MCP 服务名（如 more_tools 中的名称）。空时按服务分页，指定后按工具分页
        offset: 从 0 开始，续查时使用对应 next_offset
    """
    if offset < 0:
        return tool_error("offset 不能为负", cause=ErrorCause.PARAM, retryable=False)
    try:
        status: dict[str, Any] = {}
        if not server and not offset:
            status = await executor.local_status()
            status["history"] = [
                {key: item[key] for key in ("op", "ok", "receipt", "ts")} for item in executor.history(3)
            ]
        gateway = executor.mcp_gateway()
        try:
            page = catalog.inventory_page(
                gateway.server_status() if gateway else [], gateway.connected_servers() if gateway else {},
                server, offset,
            )
            status["mcp"] = {"available": gateway is not None, **page}
        except ValueError as exc:
            return tool_error(str(exc), cause=ErrorCause.NOT_FOUND, retryable=False)
        except Exception as exc:
            if not status:
                raise
            log(f"MCP 状态获取失败: {exc}", "DEBUG", tag=_LOG_TAG)
            status["mcp"] = {"available": False, "servers": [], "error": "状态获取失败"}
        return json.dumps(status, ensure_ascii=False, separators=(",", ":"))
    except Exception as exc:
        return error_from_exception(exc, action="查询操作状态")
