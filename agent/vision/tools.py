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
from core.tool_errors import ErrorCause, error_from_exception, tool_error
from core.tool_registry import deferred_tool

from .buffer import VisionFrame, get_vision_buffer
from .capture import ScreenReadback
from .control import change_source_state, source_catalog, watch_source
from .framework import all_sources, capture_source, disabled_sources, get_source, is_enabled

EntityRegistry.register_group_order("vision", 40)


def _frame_result(frame: VisionFrame, note: str, changed: bool, *, age: int | None = None) -> str:
    frame.retain()
    location: dict[str, Any] = {}
    if frame.width and frame.height:
        location["image_size"] = [frame.width, frame.height]
    if age is not None:
        location["captured_age_s"] = age
    if frame.capture and frame.capture.stream_session:
        note += frame.capture.stream_note
        location.update(stream_session=frame.capture.stream_session, captured_at=frame.captured_at)
        if frame.capture.read_started_at is not None:
            location["read_started_at"] = frame.capture.read_started_at
    screen = frame.screen_capture
    if frame.frame_ref and screen is not None:
        location.update(frame_ref=frame.frame_ref, monitor=screen.monitor,
                        monitor_count=len(screen.monitors or []) - 1, window_bound=screen.window is not None)
        if screen.isolated_window:
            location["isolated_window"] = True
            note += "，仅分享指定窗口，坐标从窗口图左上角起算"
        if screen.region is not None:
            location.update(region=screen.region, full_size=screen.full_size)
            note += "，desktop_act 按此局部图片左上角为原点定位"
    return json.dumps({
        "_multimodal": True,
        "text": note,
        "images": [frame.path],
        "path": frame.path,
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
               *, expected: ScreenReadback | None = None) -> str:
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
    if src.can_capture:
        try:
            capture = await capture_source(src, monitor=monitor, region=rect, active_window=active_window,
                                           expected=expected)
        except ValueError as exc:
            return tool_error(f"画面取景无效: {exc}", cause=ErrorCause.PARAM if view else ErrorCause.CONFIG, retryable=False)
        except RuntimeError as exc:
            return tool_error(f"画面捕获中断: {exc}", cause=ErrorCause.STATE, retryable=True)
        except Exception as exc:
            return tool_error(
                f"画面捕获失败: {exc}", cause=ErrorCause.PERMISSION,
                hint="检查系统屏幕录制/摄像头权限与该源的连接状态", retryable=False,
            )
        if capture is None:
            return tool_error(f"视觉源 {source} 当前无画面", cause=ErrorCause.STATE, retryable=True)
        frame, changed = capture
        return _frame_result(frame, f"已获取 {src.display_name} 画面（原图 {frame.width}x{frame.height}）", changed)
    # 外部推送源：取该源最新帧（附帧年龄——AI 判断画面时效的依据）
    state = get_vision_buffer().sources.get(source)
    if state is None:
        return tool_error(
            f"外部视觉源 {source} 尚无推送画面", cause=ErrorCause.STATE, retryable=True,
        )
    import time
    latest = state.latest
    if latest.capture is not None and not latest.capture.file_current():
        return tool_error("原始画面文件已失效，请等待下一帧", cause=ErrorCause.STATE, retryable=True)
    age_s = max(0, int(time.time() - latest.captured_at))
    return _frame_result(latest, f"{source} 最新推送画面（{age_s} 秒前捕获）", False, age=age_s)


@deferred_tool(group="vision")
async def vision_watch(action: str = "status", source: str = "screen", interval: float = 0) -> str:
    """视觉源监视开关：持续观察画面变化（变化时 AI 每轮上下文带上最新画面）。

    Args:
        action: start 开始监视 / stop 停止 / status 查看状态（默认）
        source: 视觉源 key（默认 screen；仅轮询型源可监视）
        interval: 此源本次监视间隔秒数 1–60（0 读取全局配置，默认 5s）
    """
    action = action.strip().lower()
    try:
        result = await watch_source(action, source, interval)
    except ValueError as exc:
        return tool_error(str(exc), cause=ErrorCause.PARAM, retryable=False, hint="可选 start/stop/status")
    if action != "status":
        result["success"] = True
    return json.dumps(result, ensure_ascii=False, default=str)


@deferred_tool(group="vision")
async def vision_source_set(source: str, enabled: bool = True) -> str:
    """激活或停用视觉源：停用后监视停止、AI 与 Web 均不可再取帧（激活状态持久化）。

    Args:
        source: 视觉源 key（经 vision_sources 查看）
        enabled: true 激活 / false 停用（默认 true）
    """
    try:
        await change_source_state(source, enabled)
    except ValueError as exc:
        if get_source(source) is None:
            known = ", ".join(s.key for s in all_sources()) or "（无）"
            return tool_error(str(exc), cause=ErrorCause.NOT_FOUND, hint=f"可用源: {known}", retryable=False)
        return tool_error(str(exc), cause=ErrorCause.CONFIG, retryable=False)
    except Exception as exc:
        return error_from_exception(exc, action="保存视觉源开关")
    return json.dumps({
        "source": source, "enabled": enabled,
        "disabled_sources": sorted(disabled_sources()),
    }, ensure_ascii=False)


@deferred_tool(group="vision", concurrency_safe=True)
def vision_sources() -> str:
    """列出全部视觉源（类型/能力/激活与监视状态/最新帧时间）。"""
    out = source_catalog()
    return json.dumps({"sources": out, "count": len(out)}, ensure_ascii=False)
