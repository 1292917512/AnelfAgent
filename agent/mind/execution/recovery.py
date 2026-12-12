"""在接收新消息前恢复未结算来信、检查点和操作回执。

模型看到中断说明与操作结果，恢复来信沿用原始历史。
Token 影响：中断时增加一条有界说明，不为待回复消息复制正文。
缓存影响：历史只追加，稳定前缀不变。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from core.log import log

if TYPE_CHECKING:
    from agent.mind.mind import Mind
    from agent.storage.storage_router import StorageRouter

# 注入的中断元消息（文案对齐 think_loop._handle_interrupt 的协作中断提示）
INTERRUPTED_NOTICE = (
    "[系统] 上一次回复在执行中被意外中断（进程重启），"
    "已有操作可能生效，请先核对执行记录和实际结果，再决定如何继续，避免重复操作。"
)


async def restore_inbox(mind: Mind) -> tuple[str, int]:
    """先补回中断事实，再按未确认的原始消息恢复队列，不向历史重复写入唤醒消息。"""
    import time

    from core.config import get_config_bool, get_config_float

    router = mind.conversation_data.router
    crash, interrupted = "", 0
    if get_config_bool("recovery_interrupted_enabled", True):
        crash = collect_crash_context()
        interrupted = await recover_interrupted_replies(router, crash)
    if get_config_bool("pfc_persist_enabled", True):
        mind.pfc.restore_persisted_tasks(await router.sqlite.load_pending_tasks())
    if get_config_bool("recovery_unanswered_enabled", True):
        hours = get_config_float("recovery_max_age_hours", 24.0)
        rows = await router.sqlite.pending_replies(time.time_ns() - int(hours * 3600 * 1e9))
        restored = sum(mind.pfc.restore_input(row) for row in rows)
        if restored:
            log(f"已恢复 {restored} 条未结算来信", tag="启动")
    return crash, interrupted


def collect_crash_context() -> str:
    """消费上一次进程的崩溃状态，生成可注入的崩溃上下文（无崩溃返回空串）。

    读取启动脚本守护循环写入的崩溃状态（logs/crash_state.json），macOS 上
    自动关联系统崩溃报告（DiagnosticReports .ips）补充故障模块与栈摘要；
    读取后标记 reported，保证只注入一次。任何异常 fail-open 返回空串。
    """
    try:
        from core import crash_report

        crash = crash_report.collect_previous_crash()
        if not crash:
            return ""
        summary = crash_report.format_crash_summary(crash)
        log(f"检测到上次进程崩溃，将注入崩溃上下文: {summary.splitlines()[0]}", tag="启动")
        return summary
    except Exception as exc:
        log(f"崩溃上下文收集失败（已忽略）: {exc}", "DEBUG", tag="启动")
        return ""


def build_interrupted_notice(crash_context: str = "") -> str:
    """组装中断元消息；有崩溃上下文时附带崩溃信息。"""
    if not crash_context:
        return INTERRUPTED_NOTICE
    return f"{INTERRUPTED_NOTICE}\n崩溃信息：\n{crash_context}"


async def recover_interrupted_replies(router: StorageRouter, crash_context: str = "") -> int:
    """扫描崩溃残留的回复检查点，注入中断元消息并清除。返回处理的 scope 数。

    crash_context 非空时（上一次是崩溃而非正常重启），随元消息附带崩溃信息，
    让模型知道上次为何中断。在 bootstrap 的 recover_unanswered 节点调用；任何异常吞掉并记日志，绝不影响启动流程（fail-open）。
    """
    try:
        return await _do_recover(router, crash_context)
    except Exception as exc:
        log(f"崩溃尾部恢复失败（已忽略）: {exc}", "WARNING", tag="启动")
        return 0


async def _do_recover(router: StorageRouter, crash_context: str = "") -> int:
    from agent.mind.execution.reply_journal import ReplyToolJournal
    from agent.storage.work_history import WorkReceipt

    sqlite = router.sqlite
    rows = await sqlite.load_reply_checkpoints()
    if not rows:
        return 0

    from agent.messages.everything import parse_entity_scope
    from agent.storage.storage_router import StorageDomain

    notice = build_interrupted_notice(crash_context)
    recovered = 0
    for row in rows:
        scope_key = row.get("scope_key") or ""
        if not scope_key:
            continue
        # parse_entity_scope 对非法格式返回空 scope_type（不抛异常）
        scope_type, _adapter, _base_id, _session_id = parse_entity_scope(scope_key)
        if not scope_type:
            log(f"残留检查点 scope 非法，直接清除: {scope_key}", "DEBUG", tag="启动")
            await sqlite.clear_reply_checkpoint(scope_key)
            await sqlite.clear_reply_tool_journal(scope_key)
            continue
        # entity_scope = "{scope_type}_{scope_id}" → scope_id 为首个下划线后的剩余部分
        scope_id = scope_key[len(scope_type) + 1:]
        # 工具日志：崩溃残留的执行账本，把"上次执行到哪"并入元消息
        journal = ReplyToolJournal(sqlite, scope_key)
        ops = await journal.render()
        full_notice = f"{notice}\n{ops}" if ops else notice
        try:
            inserted = await router.append(
                StorageDomain.CONVERSATION,
                scope_type=scope_type, scope_id=scope_id,
                role="system", content=full_notice,
                adapter_key=row.get("adapter_key", "") or "",
                trigger_mind=False,
                work=WorkReceipt(scope_key, ops, interrupted=True, checkpoint_ns=row["started_ns"]),
            )
        except Exception as exc:
            # 注入失败不删行，下次重启重试（at-least-once）
            log(f"中断元消息注入失败（保留检查点待重试）: {scope_key} ({exc})",
                "WARNING", tag="启动")
            continue
        recovered += int(bool(inserted))
    if recovered:
        log(f"崩溃尾部恢复: {recovered} 个 scope 注入中断元消息", tag="启动")
    return recovered
