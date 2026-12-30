"""操作态势注入 — 按需触发的操作上下文（纪律 + 关联操作 + 近期执行）。

按需纪律：注入不是常态——仅当操作活跃窗口内有执行（desktop_act 或
Web 端操作执行）才注入，窗口随每次执行滑动续期，静默期零注入。层级
排在视觉（32）之后（36）：操作态势比视觉状态更动态，靠后漂移面更小。

内容三段（静态在前动态在后）：
- 桌面纪律：看屏或读控件、执行与验证、输入限制和接管；
- 关联操作：已注册的 MCP 操作（注释 + 参数 + 所属工具组）——关联的
  意义是语义索引：执行仍走 mcp:<server> 工具组，注入让 AI 在操作
  语境下直接知道"有哪些语义化能力、怎么激活"，不必翻工具目录；
- 近期执行：最近结果 ✓/✗（行动连续性）。

段内逐条渲染、超预算跳过该条继续（skip-not-stop），绝不半截截断。

模型可见：平台、主修饰键、控制权、关联工具的可用性和结构化进度，不注入执行正文。
Token：仍受 800 token 总预算限制，近期历史不扩容。
缓存：只在动态上下文追加，不改变稳定前缀。
"""

from __future__ import annotations

import time
from typing import List, Optional

from core.config import get_config_int
from core.context_provider import ProviderSnapshot
from core.log import log
from entities._sdk import context_provider

from . import executor, framework

# 分段字符预算（合计与 provider max_tokens=800 对齐，中文按 3 字符/token 估）
_BUDGET_GUIDE = 420
_BUDGET_OPERATIONS = 1400
_BUDGET_RECENT = 420

_DESKTOP_GUIDE = (
    "桌面操控：按已见本机截图的原图像素和 frame_ref 调用 desktop_act，过期或不确定时用 vision_look。"
    "独立查询可同轮调用；依赖画面、声音或命令结果的下一步，等回执后再决定。"
    "优先 desktop_inspect 定位当前窗口控件，control_ref 可用于 press/focus，已聚焦的文本控件可 type。"
    "同名或结果截断须再核对。effect=changed 只说明像素变化，提交前须核实输入已生效。"
    "停止/接管后先看屏核实，输入进度不代表目标应用完成，不重放已发出的输入。"
)


def _render_guide(desktop_ready: bool) -> str:
    return _DESKTOP_GUIDE[:_BUDGET_GUIDE] if desktop_ready else ""


def _render_operations(specs: List[framework.OperationSpec]) -> str:
    """关联操作目录：有注释在前、最近执行在前；预算内逐条、超预算跳过。"""
    ops = [s for s in specs if s.kind == framework.KIND_MCP and s.enabled]
    if not ops:
        return ""
    recent_order: dict[str, int] = {}
    for index, item in enumerate(executor.history(50)):
        recent_order.setdefault(item["op"], index)
    gateway = executor.mcp_gateway()
    try:
        connected = gateway.connected_servers() if gateway else {}
    except Exception as exc:
        log(f"关联工具状态获取失败: {exc}", "DEBUG", tag="操作")
        connected = {}
    available = {name: set(connected.get(name, [])) for name in {s.server for s in ops}}
    ops.sort(key=lambda s: (s.tool not in available[s.server], not s.annotation, recent_order.get(s.id, 999)))

    lines: List[str] = [
        "关联操作（按需用 activate_tool_group 激活对应组）：",
    ]
    used = len(lines[0])
    omitted = 0
    for spec in ops:
        params = ",".join(str(p.get("name", ""))[:48] for p in spec.params[:5] if isinstance(p, dict))
        note = " ".join(spec.annotation.split())[:120]
        line = f"- {spec.id} {note}（mcp:{spec.server}"
        if spec.tool in available[spec.server]:
            line += f" · {spec.tool}({params})）"
        else:
            line += " · 当前未确认可用）"
        if used + len(line) > _BUDGET_OPERATIONS:
            omitted += 1
            continue
        lines.append(line)
        used += len(line)
    if omitted:
        lines.append(f"（另有 {omitted} 个关联操作省略，list_operations 可按需查找）")
    return "\n".join(lines)


def _render_recent() -> str:
    """近期执行态势（动态尾段）：最近 3 条结果，给 AI 行动连续性。"""
    entries = executor.history(3)
    if not entries:
        return ""
    lines = ["近期操作执行："]
    used = len(lines[0])
    for entry in entries:
        mark = "✓" if entry.get("ok") else "✗"
        line = f"- {mark} {entry['op']}"
        receipt = entry.get("receipt", {})
        if "status" in receipt:
            line += f" {receipt['status']}"
        if "completed" in receipt and "total" in receipt:
            line += f" {receipt['completed']}/{receipt['total']}"
        if receipt.get("input_outcome") and receipt["input_outcome"] != receipt.get("status"):
            line += f" 输入={receipt['input_outcome']}"
        if receipt.get("input_released") is False:
            line += " 输入释放未确认"
        if receipt.get("verification") not in (None, "skipped"):
            line += f" 回看={receipt['verification']}"
        if receipt.get("effect"):
            line += f" 效果={receipt['effect']}"
        if receipt.get("outcome") == "unknown":
            line += " 结果未知"
        if receipt.get("retryable") is False:
            line += " 不可自动重试"
        if used + len(line) > _BUDGET_RECENT:
            continue
        lines.append(line)
        used += len(line)
    return "\n".join(lines) if len(lines) > 1 else ""


@context_provider(
    name="operation", priority=36, max_tokens=800, retention_priority=20,
    group="operation", inject_key="operation_context_inject",
)
class OperationProvider:
    """操作活跃窗口内注入操作态势；静默期返回 None（零注入）。"""

    def __init__(self) -> None:
        self.last_inject_at: float = 0.0

    async def provide(self, scope: str) -> Optional[ProviderSnapshot]:
        window = max(0, get_config_int("operation_context_window_seconds", 600))
        if executor.seconds_since_activity() > window:
            return None  # 非操作语境：零注入

        from . import desktop as desktop_exec

        desktop_ready = desktop_exec.runtime_ready()
        specs = framework.list_operations()
        has_desktop = any(
            s.kind == framework.KIND_DESKTOP and s.enabled for s in specs
        )
        state = desktop_exec.get_controller().state()
        sections = [
            "只指路模式已开启。只展示目标并说明步骤，禁止使用其他途径代替用户操作。" if state["guide_only"] else "",
            "仅分享选定窗口。先观察窗口，所有动作须使用匹配引用。" if state["window_only"] else "",
            _render_guide(desktop_ready and has_desktop),
            f"桌面控制: {state['state']}（{state['platform']}，primary={state['primary_modifier']}，"
            f"自动接管={'开' if state['automatic_takeover'] else '关'}），详情与版本用 operation_status 查询。",
            _render_operations(specs),
            _render_recent(),
        ]
        if has_desktop and not desktop_ready:
            sections.insert(
                0, "桌面操控暂不可用（pyautogui 环境未同步或无显示环境）。",
            )
        body = "\n".join(s for s in sections if s)
        if not body:
            return None
        self.last_inject_at = time.time()
        return ProviderSnapshot(
            content="[系统注入·操作态势]\n" + body, ready=True,
        )
