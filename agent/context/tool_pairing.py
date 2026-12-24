"""按每次模型响应配对调用与工具结果，兼容不同轮次重复出现的调用 ID。

模型看到原始配对，只有本批缺失的结果才补中断提示。
正常输入不额外消耗 token，每个缺失回执增加一条短错误。
不重写历史调用 ID 或签名字段，正常执行链的缓存前缀保持不变。
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Any


def _tool_groups(messages: list[dict[str, Any]]) -> Iterator[tuple[int, dict[str, int]]]:
    """按响应划分回执，跨过插话和系统提示，每个 ID 只认首次返回的位置。"""
    start: int | None = None
    positions: dict[str, int] = {}
    for index, message in enumerate(messages):
        role = message.get("role")
        if role == "assistant":
            if start is not None:
                yield start, positions
                positions = {}
            start = index if message.get("tool_calls") else None
        elif start is not None and role == "tool" and (identity := message.get("tool_call_id")):
            positions.setdefault(identity, index)
    if start is not None:
        yield start, positions


def latest_tool_results(messages: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """取最近一次响应之后的工具结果，不跨轮查找同名 ID，忽略尾部插话和媒体。"""
    results: dict[str, dict[str, Any]] = {}
    for message in reversed(messages):
        role = message.get("role")
        if role == "assistant":
            break
        if role == "tool" and (identity := message.get("tool_call_id")):
            results[identity] = message
    return results


def executed_function(message: Mapping[str, Any], call: dict[str, Any]) -> dict[str, Any]:
    """请求保持原始协议，执行事实优先取同一响应中本地分派的真实方法。"""
    source = message.get("_source")
    if isinstance(source, dict) and source.get("origin") == "tool_dispatch":
        resolved = source.get("resolved")
        if isinstance(resolved, dict) and isinstance(function := resolved.get(call.get("id")), dict):
            return function
    function = call.get("function")
    return function if isinstance(function, dict) else {}


def tool_result_functions(messages: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    """按结果消息下标返回实际调用的函数描述，孤立或重复回执不产生执行事实。"""
    result: dict[int, dict[str, Any]] = {}
    for start, positions in _tool_groups(messages):
        for call in messages[start]["tool_calls"]:
            if isinstance(call, dict) and (index := positions.get(call.get("id", ""))) is not None:
                result.setdefault(index, executed_function(messages[start], call))
    return result


def orphan_tool_call_ids(messages: list[dict[str, Any]]) -> list[str]:
    """按原调用顺序列出本批未返回的 ID。"""
    return [
        call["id"] for start, positions in _tool_groups(messages)
        for call in messages[start]["tool_calls"]
        if isinstance(call, dict) and call.get("id") and call["id"] not in positions
    ]


def _repair_call_ids(
        calls: list[Any], sequence: int,
) -> tuple[list[Any], dict[str, bool], int]:
    """只对缺失及批内重复的 ID 分配占位，合成 ID 不能领走孤立的真实结果。"""
    fixed = list(calls)
    reserved = {call.get("id") for call in calls if isinstance(call, dict)}
    expected: dict[str, bool] = {}
    for index, call in enumerate(calls):
        if not isinstance(call, dict):
            continue
        identity = call.get("id")
        if identity and identity not in expected:
            expected[identity] = True
            continue
        sequence += 1
        while f"tc_synth_{sequence}" in reserved:
            sequence += 1
        identity = f"tc_synth_{sequence}"
        fixed[index] = {**call, "id": identity}
        expected[identity] = False
    return fixed, expected, sequence


def _interrupted_results(ids: dict[str, bool]) -> list[dict[str, str]]:
    return [{"role": "tool", "tool_call_id": identity,
             "content": '{"error": "工具执行被中断或取消，未产生结果"}'} for identity in ids]


def ensure_tool_result_pairing(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """同一响应内按 ID 归集回执，丢弃孤儿，补齐中断的调用，不修改原始消息。"""
    repaired: list[dict[str, Any]] = []
    pending: dict[str, bool] = {}
    offset = sequence = 0
    for message in messages:
        role = message.get("role")
        if role == "tool":
            identity = message.get("tool_call_id")
            if identity and pending.get(identity):
                del pending[identity]
                repaired.insert(offset, message)
                offset += 1
            continue
        if role == "assistant":
            if pending:
                repaired[offset:offset] = _interrupted_results(pending)
                pending.clear()
            if calls := message.get("tool_calls"):
                for call in calls:
                    if not isinstance(call, dict) or not (identity := call.get("id")) or identity in pending:
                        fixed, pending, sequence = _repair_call_ids(calls, sequence)
                        message = {**message, "tool_calls": fixed}
                        break
                    pending[identity] = True
                offset = len(repaired) + 1
        repaired.append(message)
    if pending:
        repaired[offset:offset] = _interrupted_results(pending)
    return repaired
