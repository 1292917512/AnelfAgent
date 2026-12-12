"""心跳工作日志工具。

模型按需追加或读取最近的工作记录。
Token 影响：只在调用时返回有界日志。
缓存影响：沿用既有工具声明与工具消息，不写稳定前缀。
"""

from __future__ import annotations

import json

from core.tool_errors import error_from_exception
from core.tool_registry import deferred_tool


@deferred_tool(
    group="memory",
    tags=["heartbeat"],
    source="mind.heartbeat",
    description="将已执行的任务、维护处置或明确要求留档的结果简记入心跳日志。只读回顾直接答复。",
)
async def log_to_heartbeat(content: str) -> str:
    """将一条记录写入心跳工作日志。

    Args:
        content: 日志内容（简要总结，一两句话）
    """
    try:
        from agent.heartbeat.log import append_entry

        append_entry(content)
        return json.dumps({"ok": True, "message": "已写入心跳日志"}, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="写入心跳日志")


@deferred_tool(
    group="memory",
    tags=["heartbeat"],
    source="mind.heartbeat",
    description=(
        "读取最近的心跳工作日志（自己在心跳/任务中经 log_to_heartbeat 记录的操作总结，"
        "以及系统维护摘要）。回顾近期自主工作、核实某任务是否真的做过时使用。"
    ),
)
async def get_heartbeat_log(count: int = 3) -> str:
    """读取最近 N 条心跳日志块（新→旧原文）。

    Args:
        count: 读取的日志块数（1-20，默认 3；每块对应一次心跳周期）
    """
    try:
        from agent.heartbeat.log import load_recent

        entries = max(1, min(20, int(count)))
        text = load_recent(entries)
        if not text.strip():
            return json.dumps(
                {
                    "ok": True,
                    "count": 0,
                    "log": "",
                    "message": "暂无心跳日志（尚无心跳周期或日志已被裁剪）",
                },
                ensure_ascii=False,
            )
        return json.dumps(
            {
                "ok": True,
                "count": entries,
                "log": text[-8000:],  # 超长截尾保最近条目
            },
            ensure_ascii=False,
        )
    except Exception as e:
        return error_from_exception(e, action="读取心跳日志")
