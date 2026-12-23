"""视觉工具 — AI 侧的看画面、盯屏开关与视觉源管理。

vision_look 走多模态工具结果约定（_multimodal: true）：视觉模型
立即"亲眼看到"画面，非视觉模型拿到路径标签经媒体工具链识别。

隐私纪律：截屏/盯屏是隐私敏感操作，工具默认可被审批规则引擎拦截
（用户可在权限规则中为 vision 组配置 ask）；监视默认关闭，注入开关
vision_context_inject 单独可关。

模型可见本机截屏的显示器、取景范围、帧引用和原图尺寸。
Token：局部截图只传所选像素，定位信息约 50 token。
缓存：仅更新工具回执和动态视觉状态，稳定前缀不变。
"""

from __future__ import annotations

import json
from typing import Any

from core.entity import EntityRegistry
from core.tool_errors import ErrorCause, tool_error
from core.tool_registry import deferred_tool

from .buffer import get_vision_buffer
from .capture import CapturedFrame
from .framework import all_sources, get_source, is_enabled, set_enabled
from .watcher import get_vision_watcher

EntityRegistry.register_group_order("vision", 40)


def _frame_result(path: str, note: str, changed: bool, frame_ref: str = "", frame: CapturedFrame | None = None) -> str:
    location: dict[str, Any] = {}
    if frame_ref and frame is not None:
        location = {
            "frame_ref": frame_ref, "monitor": frame.monitor, "monitor_count": len(frame.monitors or []) - 1,
            "image_size": (frame.width, frame.height), "window_bound": frame.window is not None,
        }
        if frame.region is not None:
            location.update(region=frame.region, full_size=frame.full_size)
            note += "，desktop_act 按此局部图片左上角为原点定位"
    return json.dumps({
        "_multimodal": True,
        "text": note,
        "images": [path],
        "path": path,
        "changed_since_last": changed,
        **location,
    }, ensure_ascii=False)


@deferred_tool(group="vision")
async def vision_look(source: str = "screen", monitor: int | None = None,
                      region: list[int] | None = None, active_window: bool = False) -> str:
    """立即查看指定视觉源的画面（视觉模型将直接看到）。

    Args:
        source: 视觉源 key（默认 screen 本机屏幕；外部源取该源最新推送帧）
        monitor: 仅本机，0 为虚拟全桌面，1 起为单屏。只改变本次取景
        region: 仅本机，按该显示器完整截图原图像素传 [左, 上, 宽, 高]，用于局部观察
        active_window: 只截取前台窗口在桌面上的可见范围，与 region 互斥
    """
    return await look(source, monitor, region, active_window)


async def look(source: str, monitor: int | None, region: list[int] | None, active_window: bool,
               *, expected: CapturedFrame | None = None) -> str:
    """主动查看与动作后回看共用捕获和判变，原始定位信息仅由执行器提供。"""
    src = get_source(source)
    if src is None:
        known = ", ".join(s.key for s in all_sources()) or "（无）"
        return tool_error(
            f"视觉源不存在: {source}", cause=ErrorCause.NOT_FOUND,
            hint=f"可用源: {known}", retryable=False,
        )
    if not is_enabled(source):
        return tool_error(
            f"视觉源已停用: {source}", cause=ErrorCause.STATE,
            hint="用 vision_source_set 激活后再看", retryable=False,
        )
    view = monitor is not None or region is not None or active_window
    if view and (source != "screen" or not src.can_capture):
        return tool_error("只有本机屏幕可指定显示器或局部取景", cause=ErrorCause.PARAM)
    if monitor is not None and (type(monitor) is not int or monitor < 0):
        return tool_error("monitor 须为非负整数", cause=ErrorCause.PARAM)
    rect = None
    if region is not None:
        if (active_window or not isinstance(region, list) or len(region) != 4
                or any(type(n) is not int for n in region)):
            return tool_error("region 需要四个整数 [左, 上, 宽, 高]，不能与 active_window 同用", cause=ErrorCause.PARAM)
        rect = region[0], region[1], region[2], region[3]
    buffer = get_vision_buffer()
    if src.can_capture:
        try:
            frame = await src.capture_view(monitor, rect, active_window, expected=expected) if view else await src.capture()
        except ValueError as exc:
            return tool_error(f"画面取景无效: {exc}", cause=ErrorCause.PARAM if view else ErrorCause.CONFIG, retryable=False)
        except RuntimeError as exc:
            return tool_error(f"画面捕获中断: {exc}", cause=ErrorCause.STATE, retryable=True)
        except Exception as exc:
            return tool_error(
                f"画面捕获失败: {exc}", cause=ErrorCause.PERMISSION,
                hint="检查系统屏幕录制/摄像头权限与该源的连接状态", retryable=False,
            )
        if frame is None:
            return tool_error(f"视觉源 {source} 当前无画面", cause=ErrorCause.STATE, retryable=True)
        if not is_enabled(source) or get_source(source) is not src:
            return tool_error("捕获期间视觉源已停止或更换", cause=ErrorCause.STATE, retryable=False)
        buffered, changed = await buffer.ingest_capture(source, frame)
        return _frame_result(
            frame.path,
            f"已获取 {src.display_name} 画面（原图 {frame.width}x{frame.height}）",
            changed, buffered.frame_ref, frame,
        )
    # 外部推送源：取该源最新帧（附帧年龄——AI 判断画面时效的依据）
    state = buffer.sources.get(source)
    if state is None:
        return tool_error(
            f"外部视觉源 {source} 尚无推送画面", cause=ErrorCause.STATE, retryable=True,
        )
    import time
    latest = state.latest
    if latest.capture is not None and not latest.capture.file_current():
        return tool_error("原始画面文件已失效，请等待下一帧", cause=ErrorCause.STATE, retryable=True)
    age_s = max(0, int(time.time() - latest.captured_at))
    result = json.loads(_frame_result(
        latest.path, f"{source} 最新推送画面（{age_s} 秒前捕获）", False))
    result["captured_age_s"] = age_s
    if latest.width and latest.height:
        result["image_size"] = [latest.width, latest.height]
    return json.dumps(result, ensure_ascii=False)


@deferred_tool(group="vision")
async def vision_watch(action: str = "status", source: str = "screen", interval: float = 0) -> str:
    """视觉源监视开关：持续观察画面变化（变化时 AI 每轮上下文带上最新画面）。

    Args:
        action: start 开始监视 / stop 停止 / status 查看状态（默认）
        source: 视觉源 key（默认 screen；仅轮询型源可监视）
        interval: 此源本次监视间隔秒数 1–60（0 读取全局配置，默认 5s）
    """
    watcher = get_vision_watcher()
    action = action.strip().lower()

    if action == "start":
        error = await watcher.start(source, interval)
        if error:
            return tool_error(error, cause=ErrorCause.PARAM, retryable=False)
        return json.dumps({"success": True, "watching": watcher.watching_sources()}, ensure_ascii=False)
    if action == "stop":
        await watcher.stop(source)
        return json.dumps({"success": True, "watching": watcher.watching_sources()}, ensure_ascii=False)
    if action == "status":
        return json.dumps(watcher.status(), ensure_ascii=False, default=str)
    return tool_error(
        f"未知 action: {action}", cause=ErrorCause.PARAM,
        hint="可选 start/stop/status", retryable=False,
    )


@deferred_tool(group="vision")
async def vision_source_set(source: str, enabled: bool = True) -> str:
    """激活或停用视觉源：停用后监视停止、AI 与 Web 均不可再取帧（激活状态持久化）。

    Args:
        source: 视觉源 key（经 vision_sources 查看）
        enabled: true 激活 / false 停用（默认 true）
    """
    src = get_source(source)
    if src is None:
        known = ", ".join(s.key for s in all_sources()) or "（无）"
        return tool_error(
            f"视觉源不存在: {source}", cause=ErrorCause.NOT_FOUND,
            hint=f"可用源: {known}", retryable=False,
        )
    set_enabled(source, enabled)
    if not enabled:
        await get_vision_watcher().stop(source)
    from .framework import disabled_sources
    return json.dumps({
        "source": source, "enabled": enabled,
        "disabled_sources": sorted(disabled_sources()),
    }, ensure_ascii=False)


@deferred_tool(group="vision", concurrency_safe=True)
def vision_sources() -> str:
    """列出全部视觉源（类型/能力/激活与监视状态/最新帧时间）。"""
    watcher = get_vision_watcher()
    buffer = get_vision_buffer()
    out = []
    for src in all_sources():
        state = buffer.sources.get(src.key)
        latest = state.latest if state else None
        out.append({
            "key": src.key,
            "display_name": src.display_name,
            "description": src.description,
            "pollable": src.poll_interval > 0 and src.can_capture,
            "can_capture": src.can_capture,
            "enabled": is_enabled(src.key),
            "watching": watcher.watching(src.key),
            "latest_at": latest.captured_at if latest else None,
        })
    return json.dumps({"sources": out, "count": len(out)}, ensure_ascii=False)
