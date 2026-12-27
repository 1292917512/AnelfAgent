"""对比同一执行会话连续提交给 LiteLLM 的工具与路由参数。

模型可见：原请求不变，差异只用于本地诊断。
Token 影响：零增量，不记录提示、参数值、工具正文或缓存键。
缓存影响：区分目录尾部追加与已有项变化，不推断供应商实际命中。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from pydantic import TypeAdapter

from core.tool_schema import ToolSchemaCache

_JSON: TypeAdapter[Any] = TypeAdapter(Any)
_Tools = tuple[tuple[str, int], ...]
_SIGNATURES: ToolSchemaCache[tuple[str, int]] = ToolSchemaCache()


def _signature(tool: dict[str, Any]) -> tuple[str, int]:
    """Chat 的嵌套函数、Responses 的扁平函数或内置工具。"""
    function = tool.get("function")
    name = function.get("name") if isinstance(function, dict) else tool.get("name")
    return str(name or tool.get("type") or ""), hash(_JSON.dump_json(tool))


def _tool_change(previous: _Tools, current: _Tools) -> dict[str, Any]:
    shared = 0
    for left, right in zip(previous, current, strict=False):
        if left != right:
            break
        shared += 1
    if shared == len(previous):
        change = "stable" if shared == len(current) else "append"
    elif shared == len(current):
        change = "remove"
    elif sorted(previous) == sorted(current):
        change = "reorder"
    elif all(a[0] == b[0] for a, b in zip(previous, current, strict=False)) and len(previous) == len(current):
        change = "definition"
    else:
        change = "membership"
    return {"tool_change": change, "previous_tools": len(previous), "shared_tools": shared}


@dataclass(slots=True)
class RequestPrefix:
    """同会话、同用途的成功基线。单次调用在浅副本上逐次替换签名和参数。"""

    _tools: _Tools = ()
    _params: dict[str, object] | None = None
    _at: float = 0

    def accept(self, candidate: RequestPrefix) -> None:
        """按发送时间提交，较早发出的请求晚返回时不回退基线。"""
        if candidate._at >= self._at:
            self._tools, self._params, self._at = candidate._tools, candidate._params, candidate._at

    def compare(
        self, kwargs: dict[str, Any], *, protocol: str, api_type: str, transport: str, effort: str,
    ) -> dict[str, Any]:
        body = kwargs.get("extra_body")
        overrides = body if isinstance(body, dict) else {}
        tools = overrides.get("tools", kwargs.get("tools")) or ()
        # 逐项编码只覆盖最终工具定义，保留字段次序。哈希仅用于进程内比较。
        if not isinstance(tools, (list, tuple)):
            raise TypeError("仅比较可重复读取的工具列表")
        ordered = tuple(_SIGNATURES.map(tools, _signature))
        params: dict[str, object] = {
            "model": kwargs.get("model"), "protocol": protocol, "transport": transport,
            "endpoint": (api_type, hash(kwargs.get("api_base"))),
            "reasoning_effort": effort,
        }
        for field in ("tool_choice", "prompt_cache_key"):
            params[field] = hash(_JSON.dump_json(overrides.get(field, kwargs.get(field))))
        now = time.monotonic()
        result: dict[str, Any] = {"tool_count": len(ordered), "tool_change": "initial"}
        if self._params is not None:
            result.update(_tool_change(self._tools, ordered))
            result["gap_ms"] = round((now - self._at) * 1000)
            result["changed_fields"] = [key for key, value in params.items() if self._params[key] != value]
        self._tools, self._params, self._at = ordered, params, now
        return result
