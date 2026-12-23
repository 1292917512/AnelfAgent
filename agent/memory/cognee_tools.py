"""Cognee 的状态、单条同步处置和索引维护工具。

模型可见：状态按需返回来源编号、只读引用、原因类别和可用操作，不含原文或供应商回显。
Token 影响：每页最多 10 条异常，典型单条约 80 token，实体引用另受导航长度限制，无新增模型调用。
缓存影响：仅工具定义固定，异常与处置回执随当次工具结果返回，不写入已缓存的对话前缀。
"""

from __future__ import annotations

import json
from typing import Literal

from core.tool_errors import ErrorCause, error_from_exception, tool_error
from core.tool_registry import deferred_tool

from .cognee import runtime


def _cognee_not_ready() -> str:
    """Cognee 后端未就绪的统一错误。"""
    return tool_error(
        "Cognee 运行时未初始化",
        cause=ErrorCause.STATE,
        retryable=False,
        hint="Cognee 为可选记忆后端，请确认其已启用并完成初始化",
    )


@deferred_tool(
    group="memory",
    tags=["core", "heartbeat"],
    source="mind.memory",
    description="查询 Cognee 状态与同步异常。issues 含来源、版本和可用操作，按 next_after 翻页。"
    "可用 navigate_memory(reference) 核对来源，查看不会触发重试。",
)
async def cognee_status(after: int = 0) -> str:
    """查看 Cognee 可选后端状态。

    Args:
        after: 首次为 0，后续传 issues.next_after。
    """
    try:
        from .cognee.config import load_cognee_config
        config = load_cognee_config()
        client = runtime.get_cognee_client()
        coordinator = runtime.get_cognee_coordinator()
        availability = (
            client.availability().model_dump()
            if client
            else {
                "installed": False,
                "enabled": config.enabled,
                "ready": False,
                "version": "",
                "reason": "运行时未初始化",
            }
        )
        sync = (
            (await coordinator.status()).model_dump()
            if coordinator
            else {"enabled": False, "running": False, "pending": 0, "failed": 0, "synced": 0}
        )
        return json.dumps(
            {
                "availability": availability,
                "sync": sync,
                "issues": await coordinator.sync_issues(after)
                if coordinator and (sync["failed"] or sync.get("retrying") or after)
                else {"items": [], "next_after": None},
                "projection": coordinator.rebuild.state.model_dump(include={"phase", "namespace", "verified", "error"})
                if coordinator and coordinator.rebuild.state
                else None,
            },
            ensure_ascii=False,
        )
    except Exception as e:
        return error_from_exception(e, action="查询 Cognee 状态")


@deferred_tool(
    group="memory",
    tags=["core", "heartbeat"],
    source="mind.memory",
    description="仅处理 cognee_status.issues 中的单条同步异常。retry 重新排队，skip 放弃本次写入，"
    "保留原文和已有映射。全量重建仍会校验覆盖。内容被拒绝时不要盲目重试。",
)
async def resolve_cognee_sync(queue_id: int, revision: str, action: Literal["retry", "skip"]) -> str:
    """处理一条已查阅的同步异常。

    Args:
        queue_id: 异常项的队列编号，非记忆编号。
        revision: 该项返回的原样字符串版本。
        action: 从该项 actions 中选择。排队不代表同步成功，跳过不影响将来更新。
    """
    coordinator = runtime.get_cognee_coordinator()
    if not coordinator:
        return _cognee_not_ready()
    try:
        return json.dumps(await coordinator.resolve_issue(queue_id, revision, action), ensure_ascii=False)
    except ValueError as exc:
        return tool_error(str(exc), cause=ErrorCause.STATE, retryable=False, hint="重新查看 cognee_status")
    except Exception as exc:
        return error_from_exception(exc, action="处理 Cognee 同步项")


@deferred_tool(
    group="memory",
    tags=["core", "heartbeat"],
    source="mind.memory",
    description="批量重试所有已失败的 Cognee 同步项。处理单条请用 resolve_cognee_sync。",
)
async def retry_cognee_sync() -> str:
    """重试 Cognee 失败同步项。"""
    try:
        coordinator = runtime.get_cognee_coordinator()
        if not coordinator:
            return _cognee_not_ready()
        count = await coordinator.retry_failed()
        return json.dumps({"ok": True, "retried": count}, ensure_ascii=False)
    except Exception as e:
        return error_from_exception(e, action="重试 Cognee 同步")


@deferred_tool(
    group="memory",
    tags=["core"],
    source="mind.memory",
    description="查维护用的当前 Cognee 数据集名称和 summary_ready。catalog_ready=false 表示目录尚未初始化。查事实、关系或使用现有摘要直接调用 recall。",
)
async def list_cognee_datasets() -> str:
    """列出 Cognee datasets。"""
    try:
        client = runtime.get_cognee_client()
        if not client:
            return _cognee_not_ready()
        from .cognee.fusion import datasets_for_projection

        active = set(datasets_for_projection(client.config, client.projection_namespace))
        catalog = client.dataset_catalog()
        values = catalog["items"]
        items = []
        for value in values:
            name = str(value.get("name", "") if isinstance(value, dict) else getattr(value, "name", ""))
            if name in active:
                dataset_id = str(value.get("id", "") if isinstance(value, dict) else getattr(value, "id", ""))
                items.append(
                    {
                        "id": dataset_id,
                        "name": name,
                        "ready": client.projection_ready,
                        "summary_ready": client.global_context_ready(name),
                    }
                )
        return json.dumps(
            {
                "datasets": items,
                "count": len(items),
                "catalog_ready": catalog["ready"],
                "updating": catalog["busy"],
                "observed_at": catalog["updated_at"],
                "warning": catalog["error"],
            },
            ensure_ascii=False,
        )
    except Exception as e:
        return error_from_exception(e, action="列出 Cognee 数据集")


@deferred_tool(
    group="memory",
    tags=["core", "heartbeat"],
    source="mind.memory",
    description="对 list_cognee_datasets 返回的当前数据集进行显式增强：summary 刷新主题摘要以供 recall(depth='overview')；"
    "conflicts 审查相互冲突的事实并保留证据，不自动修改原始记忆。调用模型且可能较慢，普通事实查询无需先运行。",
    timeout=1800.0,
    schema_extra={"action": {"enum": ["summary", "conflicts"]}},
)
async def improve_cognee_dataset(dataset_name: str, action: str = "summary") -> str:
    """增强当前数据集，结果中的阶段状态表示实际完成情况。

    Args:
        dataset_name: list_cognee_datasets 返回的当前代际名称，不传旧代际或猜测名称。
        action: summary 构建摘要；conflicts 审查矛盾，之后结合 recall 与 get_memory 核验来源。
    """
    try:
        coordinator = runtime.get_cognee_coordinator()
        if not coordinator:
            return _cognee_not_ready()
        if action not in {"summary", "conflicts"}:
            return tool_error(
                "无效增强动作", cause=ErrorCause.PARAM, retryable=False, hint="action 使用 summary 或 conflicts"
            )
        from .cognee.fusion import datasets_for_projection

        if not coordinator.client.projection_ready or dataset_name not in datasets_for_projection(
            coordinator.config, coordinator.client.projection_namespace
        ):
            return tool_error(
                "数据集不是就绪的当前代际",
                cause=ErrorCause.STATE,
                retryable=False,
                hint="先查看 cognee_status 和 list_cognee_datasets",
            )
        result = await coordinator.improve(
            dataset_name, review_conflicts=action == "conflicts", build_global_context_index=action == "summary"
        )
        value = result.model_dump(mode="json") if hasattr(result, "model_dump") else result
        return json.dumps({"ok": True, "result": value}, ensure_ascii=False, default=str)
    except Exception as e:
        return error_from_exception(e, action="增强 Cognee 数据集")


@deferred_tool(
    group="memory",
    tags=["core", "heartbeat"],
    source="mind.memory",
    description="压缩 Cognee 向量库存储，回收删除/更新遗留的历史版本占用的磁盘空间。"
    "不影响任何记忆数据（最新版本永远保留）。同步进行中时会排队到空闲窗口执行。",
)
async def compact_cognee_storage() -> str:
    """压缩 Cognee LanceDB 存储，回收磁盘空间。"""
    try:
        coordinator = runtime.get_cognee_coordinator()
        if not coordinator:
            return _cognee_not_ready()
        result = await coordinator.request_compact()
        return json.dumps(result, ensure_ascii=False, default=str)
    except Exception as e:
        return error_from_exception(e, action="压缩 Cognee 存储")
