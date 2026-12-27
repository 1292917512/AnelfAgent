"""聊天工具调用的身份、分片组装与批内配对。

Model Experience:
- 模型看到什么：按原顺序回传可确定归属的工具调用和对应回执，无法归属的流交给既有恢复路径。
- token 影响：正常调用不附加提示，仅缺失 ID 时补齐标识。异常流恢复可能重试请求。
- 缓存影响：仅更新当前执行链，稳定前缀不变。
"""

from __future__ import annotations

import json
from typing import Any, TypedDict

from agent.llm.types import ToolCall
from core.log import log


class _Pending(TypedDict):
    id: str
    name: str
    arguments: list[str]


ToolBuffers = dict[int, _Pending]
TOOL_FINISH_REASONS = frozenset({"tool_calls", "function_call", "tool_use", "end_turn", "stop"})


def _materialize(parts: list[tuple[str, str, str]]) -> list[ToolCall]:
    """只补缺失的 ID，显式重复仍由执行批次判定是否冲突。"""
    reserved = {ident for ident, _, _ in parts if ident}
    calls: list[ToolCall] = []
    next_id = 0
    for position, (ident, name, arguments) in enumerate(parts):
        if not ident:
            next_id = max(position, next_id)
            while f"tc_{next_id}" in reserved:
                next_id += 1
            ident = f"tc_{next_id}"
            next_id += 1
        calls.append(ToolCall.from_function(ident, name, arguments))
    return calls


def parse_tool_calls(raw_tool_calls: Any) -> list[ToolCall]:
    """归一化 Chat Completions 对象、字典和原生 tool_use。"""
    parts: list[tuple[str, str, str]] = []
    for tc in raw_tool_calls or ():
        func = _field(tc, "function")
        if func is not None:
            name = _field(func, "name")
            arguments = _field(func, "arguments")
        else:
            if not isinstance(tc, dict) and hasattr(tc, "model_dump"):
                try:
                    tc = tc.model_dump()
                except Exception:
                    log("工具调用转为字典失败，按对象字段解析", "DEBUG", tag="模型")
            name = _field(tc, "name")
            arguments = _field(tc, "input")
            if arguments is None:
                arguments = _field(tc, "arguments")
        if not isinstance(name, str) or not name.strip():
            log("tool_call 缺少名称，丢弃整批调用", "WARNING", tag="模型")
            return []
        if not isinstance(arguments, str):
            arguments = json.dumps(arguments if arguments is not None else {}, ensure_ascii=False)
        parts.append((str(_field(tc, "id") or ""), name.strip(), arguments))
    return _materialize(parts)


def _field(obj: Any, name: str) -> Any:
    return obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)


def normalize_tc_index(raw: Any, fallback: int) -> int:
    """只接受可无损转换的非负工具序号。"""
    if type(raw) is int:
        return raw if raw >= 0 else fallback
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        return fallback
    if isinstance(raw, float) and not raw.is_integer():
        return fallback
    try:
        index = int(raw)
    except ValueError:
        return fallback
    return index if index >= 0 else fallback


def _closed_call(buf: _Pending) -> ToolCall | None:
    """只有身份完整且参数为闭合 JSON 对象时，才允许提前读取或封存序号。"""
    parts = buf["arguments"]
    if not buf["id"] or not buf["name"] or not parts:
        return None
    tail = parts[-1].rstrip()
    if tail and not tail.endswith("}"):
        return None
    arguments = "".join(parts)
    try:
        if not isinstance(json.loads(arguments), dict):
            return None
    except (ValueError, RecursionError):
        return None
    return ToolCall.from_function(buf["id"], buf["name"], arguments)


def complete_tool_buffers(buffers: ToolBuffers) -> list[ToolCall]:
    """保留具名调用原始参数，由执行层统一校验并向模型反馈格式错误。"""
    parts: list[tuple[str, str, str]] = []
    for _, buf in sorted(buffers.items()):
        if not buf["name"]:
            raise ValueError("tool_call 缺少名称，无法确认整批调用")
        parts.append((buf["id"], buf["name"], "".join(buf["arguments"])))
    return _materialize(parts)


class ToolCallStream:
    """一个响应中的工具分片。只有真实的连续序号才允许提前分发。"""

    def __init__(self, buffers: ToolBuffers) -> None:
        self._buffers = buffers
        self._sealed: list[ToolCall] = []
        self._next = 0

    def feed(self, fragments: list[Any], *, final: bool) -> list[ToolCall]:
        for fragment in fragments:
            self._merge(fragment)
        if final or len(self._buffers) < 2:
            return []
        ready: list[ToolCall] = []
        highest = max(self._buffers)
        while self._next < highest:
            pending = self._buffers.get(self._next)
            call = _closed_call(pending) if pending is not None else None
            if call is None:
                break
            ready.append(call)
            self._next += 1
        return ready

    def _merge(self, fragment: Any) -> None:
        raw_index = _field(fragment, "index")
        ident = str(_field(fragment, "id") or "")
        index = normalize_tc_index(raw_index, 0 if raw_index is None else -1)
        if raw_index is None and self._buffers:
            if len(self._buffers) == 1:
                index = next(iter(self._buffers))
            else:
                matches = [i for i, buf in self._buffers.items() if ident and ident == buf["id"]]
                if len(matches) != 1:
                    raise ValueError("tool_call 分片缺少序号，无法确定参数归属")
                index = matches[0]
        if index < 0 or (index and self._sealed):
            raise ValueError("tool_call 分片序号无效或混用了两种顺序")
        func = _field(fragment, "function")
        raw_name = _field(func, "name")
        if raw_name is not None and not isinstance(raw_name, str):
            raise ValueError("tool_call 分片名称格式无效")
        name = (raw_name or "").strip()
        arguments = _field(func, "arguments")
        buf = self._buffers.get(index)
        if buf and ident and buf["id"] and ident != buf["id"]:
            # LiteLLM 会在每个 chunk 内从零补索引。只有单槽、前一调用已闭合且
            # 新调用自带身份和名称时，才能确定这里是边界，不会拼出另一条指令。
            closed = _closed_call(buf) if index == 0 and len(self._buffers) == 1 and name else None
            if closed is None:
                raise ValueError("tool_call 分片 ID 冲突，无法确定参数归属")
            self._sealed.append(closed)
            buf = None
        if buf is None:
            buf = self._buffers[index] = {"id": "", "name": "", "arguments": []}
        if name and buf["name"] and name != buf["name"]:
            raise ValueError("tool_call 分片名称冲突，无法确定参数归属")
        if ident:
            buf["id"] = ident
        if name:
            buf["name"] = name
        if isinstance(arguments, dict):
            buf["arguments"].append(json.dumps(arguments, ensure_ascii=False))
        elif arguments:
            buf["arguments"].append(str(arguments))

    def finish(self, reason: str) -> list[ToolCall]:
        """完整结束才交付整批，长度耗尽或异常结束时连同已封存的前缀一起丢弃。"""
        try:
            if reason in TOOL_FINISH_REASONS:
                return self._sealed + complete_tool_buffers(self._buffers)
            count = len(self._sealed) + len(self._buffers)
            log(f"流式响应异常结束（{reason}），丢弃 {count} 个 tool_call 缓冲", "WARNING", tag="模型")
            return []
        finally:
            self._sealed.clear()
            self._buffers.clear()
