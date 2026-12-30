"""通话中明确启用的短指令。只对整句定稿生成有限的候选，执行归属仍在 Mind。

模型可见：已通过正常工具目录和审批的调用、回执及必要的回看图。部分转写只预取窗口几何信息。
Token：省去生成首批调用的推理往返，增加一至三条标准工具回执，滚动沿用视觉工具预算。
缓存：候选、时限、窗口身份和重复依据全部留在会话内存中，稳定前缀不变。
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Literal
from uuid import uuid4

from agent.llm.types import ToolCall
from core.desktop_window import WindowGeometry, active_window
from core.tool_results import parse_tool_result_json

_SCROLL = re.compile(r"(?:再)?(?:向|往)?([上下])滚(?:动)?(?:一点点|一点|一些|些|一下)?|再往([上下])(?:一点|些)")
_FIELD = re.compile(r"(找|查找|定位|聚焦)(搜索|查找|地址|筛选|过滤|用户名|邮箱)(框|栏|输入框)")
_EN_FIELD = re.compile(r"(find|focus) (search|address|filter|username|email)(?: (?:bar|box|field))?")


@dataclass(frozen=True, slots=True)
class Command:
    kind: Literal["scroll", "find", "focus", "repeat"]
    query: str = ""
    amount: int = 0


def parse_shortcut(text: str, previous: LastScroll | None = None) -> Command | None:
    """白名单仅包含可逆滚动、查找和聚焦。问句、否定、复合句和带引号的词不会命中。"""
    if not text or len(text) > 64:
        return None
    phrase = unicodedata.normalize("NFKC", text).strip().casefold().rstrip("。.!！").strip()
    if phrase in {"再来一次", "再滚一次", "scroll again"}:
        return Command("repeat") if previous and time.monotonic() < previous.expires else None
    if phrase in {"scroll up", "scroll down"}:
        return Command("scroll", amount=3 if phrase.endswith("up") else -3)
    if match := _EN_FIELD.fullmatch(phrase):
        return Command("focus" if match[1] == "focus" else "find", match[2])
    phrase = "".join(phrase.split()).removeprefix("请")
    if match := _SCROLL.fullmatch(phrase):
        return Command("scroll", amount=3 if (match[1] or match[2]) == "上" else -3)
    if match := _FIELD.fullmatch(phrase):
        return Command("focus" if match[1] == "聚焦" else "find", match[2])
    return None


async def foreground() -> WindowGeometry | None:
    """只读窗口元数据。窗口服务繁忙时放弃快捷处理，不拖延普通语音。"""
    try:
        async with asyncio.timeout(0.3):
            return await asyncio.to_thread(active_window)
    except TimeoutError:
        return None


def unique_field(receipt: dict[str, Any], query: str) -> str:
    """不选第一个相似名称，必须是唯一的、完整列举的、可聚焦的输入控件。"""
    rows = receipt.get("controls")
    if receipt.get("ok") is not True or receipt.get("truncated") is not False or not isinstance(rows, list):
        return ""
    names = {query + suffix for suffix in ("", "框", "栏", "输入框", " bar", " box", " field")}
    candidates = []
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("name"), str):
            return ""
        name = unicodedata.normalize("NFKC", row["name"]).casefold().strip()
        if name in names and isinstance(row.get("actions"), list) and "type" in row["actions"]:
            candidates.append(row)
    if len(candidates) != 1 or "focus" not in candidates[0]["actions"] or candidates[0].get("focused"):
        return ""
    ref = candidates[0].get("control_ref")
    return ref if isinstance(ref, str) and 0 < len(ref) <= 64 else ""


@dataclass(frozen=True, slots=True)
class LastScroll:
    window: WindowGeometry
    amount: int
    expires: float = field(default_factory=lambda: time.monotonic() + 12)


@dataclass(slots=True)
class DesktopShortcut:
    """一条输入最多发现一次方法、观察一次、执行一次。仅信任本条指令按调用编号找到的回执。"""

    command: Command
    window: WindowGeometry
    preview: str = field(repr=False)
    expires: float = field(default_factory=lambda: time.monotonic() + 20)
    last_call: ToolCall | None = None
    closed: bool = False
    dispatching: bool = False

    @property
    def active(self) -> bool:
        return not self.closed and time.monotonic() < self.expires

    @property
    def dispatching_action(self) -> bool:
        return bool(self.active and self.dispatching and self.last_call and self.last_call.name == "desktop_act")

    def _receipt(self, chain: list[dict[str, Any]]) -> dict[str, Any]:
        if not self.last_call:
            return {}
        for message in reversed(chain):
            if message.get("role") == "tool" and message.get("tool_call_id") == self.last_call.id:
                content = message.get("content")
                value = parse_tool_result_json(content) if isinstance(content, str) else None
                if isinstance(value, dict) and not value.get("error"):
                    return value
                break
        return {}

    def _call(self, name: str, **kwargs: Any) -> ToolCall:
        call_id = "rtcmd_" + uuid4().hex[:20]
        self.last_call = ToolCall.from_function(call_id, name, json.dumps(kwargs, ensure_ascii=False))
        return self.last_call

    def next_call(self, available: frozenset[str], chain: list[dict[str, Any]]) -> ToolCall | None:
        if not self.active or self.dispatching:
            return None
        command = self.command
        prior = self.last_call.name if self.last_call else ""
        if not prior:
            if command.kind in {"find", "focus"} and "desktop_inspect" in available:
                return self._call("desktop_inspect", query=command.query, limit=12)
            if command.kind != "scroll" or "desktop_act" not in available:
                return None
            if "vision_look" not in available and "list_entity_methods" in available:
                return self._call("list_entity_methods", group="vision", method="vision_look")
        if command.kind == "scroll" and prior in {"", "list_entity_methods"} and "vision_look" in available:
            if prior and not self._receipt(chain):
                return None
            return self._call("vision_look", source="screen", monitor=0, active_window=True)
        if "desktop_act" not in available:
            return None
        receipt = self._receipt(chain)
        if prior == "desktop_inspect" and command.kind == "focus":
            if ref := unique_field(receipt, command.query):
                return self._call("desktop_act", action="focus", control_ref=ref)
        if prior == "vision_look" and command.kind == "scroll":
            from agent.vision.buffer import get_vision_buffer
            ref = receipt.get("frame_ref", "")
            if not isinstance(ref, str) or not ref or not receipt.get("window_bound"):
                return None
            frame = get_vision_buffer().screen_capture_for(ref)
            if frame and frame.window == self.window and (frame.region or frame.isolated_window):
                return self._call("desktop_act", action="scroll", amount=command.amount,
                                  frame_ref=ref, x=frame.width // 2, y=frame.height // 2)
        return None
