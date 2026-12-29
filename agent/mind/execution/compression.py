"""思维执行中的压缩触发、记忆沉淀与文件状态恢复。

模型在压缩后的工具链尾部看到最近处理的文件片段或重新核对提示。
Token 计入压缩后的请求预算，最多恢复五份文件，每份最多五千正文字符。
缓存不向稳定前缀追加文件状态，临时执行结束即可释放其文件记录。
"""


from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Dict, List, Optional, Protocol

from agent.mind.execution.state import ExecutionContext, RoundState
from core.activity import activity_step
from core.latebind import LateBinding
from core.log import log

if TYPE_CHECKING:
    from agent.mind.mind import Mind


class FileStatePort(Protocol):
    """文件能力提供当前工作片段与临时状态释放，思维层不解释文件编码或读取坐标。"""

    def recent_previews(self, scope: str, *, max_files: int, max_chars: int) -> list[str]: ...

    def clear_scope(self, scope: str) -> None: ...


file_state_cache_port: LateBinding[FileStatePort] = LateBinding("mind.file_state_cache")


async def _precompact_flush(mind: "Mind", current_scope: str) -> bool:
    """上下文压缩前抢跑记忆提取（PreCompact flush）。

    压缩只裁剪内存中的消息链；被裁掉的细节若尚未经 auto_capture 沉淀，
    本会话后续轮次就无法召回。抢在压缩前把该 scope 的待定对话提取为
    长期记忆（信息不失帧）。实际执行了提取返回 True。

    fail-open：异常/超时仅记日志与指标，绝不阻断压缩；
    只写记忆 DB，不触碰任何 prompt 分层内容（不影响缓存前缀）。
    """
    try:
        from core.config import get_config_bool
        if not get_config_bool("memory_precompact_flush_enabled", True):
            return False
    except Exception:
        pass
    if not current_scope:
        return False
    from agent.memory.access import effective_mode
    if effective_mode(current_scope) != "normal":
        return False
    # think_loop 的 scope 是 entity_scope 形态（user_qq:123），
    # auto_capture 游标键为 user:qq:123
    scope_key = current_scope.replace("_", ":", 1)
    if not scope_key.startswith(("user:", "group:")):
        return False
    from agent.memory import metrics
    timeout = 20.0
    try:
        from core.config import get_config_float
        timeout = max(1.0, get_config_float("memory_precompact_flush_timeout", 20.0))
    except Exception:
        pass
    try:
        from agent.memory.auto_capture import flush_scope_capture
        done = await asyncio.wait_for(flush_scope_capture(mind, scope_key), timeout=timeout)
    except asyncio.TimeoutError:
        metrics.incr("capture.precompact_flush_timeout")
        log(f"压缩前记忆提取超时（{timeout:.0f}s），直接压缩", "WARNING", tag="压缩")
        return False
    except Exception as exc:
        metrics.incr("capture.precompact_flush_failed")
        log(f"压缩前记忆提取失败（不阻断压缩）: {exc}", "WARNING", tag="压缩")
        return False
    metrics.incr("capture.precompact_flush" if done else "capture.precompact_flush_skipped")
    if done:
        log(f"压缩前记忆提取完成 [{scope_key}]", tag="压缩")
    return bool(done)


async def _compress_context(
        mind: "Mind",
        base_messages: List[Dict],
        tool_chain: List[Dict],
        scope: str,
        tools: Optional[List[Dict]] = None,
        prepared: tuple[List[Dict], List[Dict]] | None = None,
        pending: Optional[List[Dict]] = None,
) -> tuple[List[Dict], List[Dict]]:
    """执行上下文压缩（保头保尾 + 中间摘要），返回新的 (base_messages, tool_chain)。

    压缩成败记录到熔断器（连续失败 3 次停止尝试）；
    成功后执行 rehydration：重读压缩前正在处理的文件，恢复工作现场
    （压缩后关键文件内容再水化，消费 file_state 缓存）。

    tools: 当前激活工具 schema 数组，传入时启用前缀复用摘要
    （摘要调用复用主对话前缀命中 KV 缓存）。
    """
    try:
        async with activity_step("context_summary"):
            new_base, new_chain = prepared or await mind.compressor.compress_messages(
                base_messages, tool_chain,
                scope=scope,
                summarizer=mind.model_invoker.summarize_text,
                tools=tools, defer_commit=True, pending_count=len(pending or ()),
            )
    except Exception as exc:
        mind.compressor._record_compress_result(False, scope)
        log(f"上下文压缩失败: {exc}", "WARNING", tag="压缩")
        raise
    if new_base is base_messages and new_chain is tool_chain:
        return base_messages, tool_chain
    mind.compressor._record_compress_result(True, scope)
    async with activity_step("file_restore"):
        rehydrated = await asyncio.to_thread(_rehydrate_recent_files, scope)
    if rehydrated:
        new_chain = [*new_chain, {"role": "system", "content": rehydrated,
                                  "_layer": "tool_chain", "_source": {"origin": "rehydration"}}]
    # 仅比较发生变化的历史和相同的尾部与工具，文件恢复和媒体都计入最终预算。
    suffix = pending or []
    before = mind.compressor.estimate_request_tokens(base_messages + tool_chain + suffix, tools)
    after = mind.compressor.estimate_request_tokens(new_base + new_chain + suffix, tools)
    if after >= before:
        log(f"压缩后没有节省输入，保留原文 ({before} -> {after})", "DEBUG", tag="压缩")
        return base_messages, tool_chain
    mind.compressor.commit_summary(scope, before, after)
    from agent.context.prefix_guard import prefix_guard
    prefix_guard.note_legal_break(scope, "compress")
    return new_base, new_chain


_REHYDRATE_MAX_FILES = 5
_REHYDRATE_PER_FILE_CHARS = 5000
_REHYDRATE_TOTAL_CHARS = 50000


def _rehydrate_recent_files(scope: str) -> str:
    """在原有总预算内恢复最近操作片段，不中断无文件能力的会话。"""
    if not file_state_cache_port.bound:
        return ""
    try:
        blocks = file_state_cache_port.get().recent_previews(
            scope, max_files=_REHYDRATE_MAX_FILES, max_chars=_REHYDRATE_PER_FILE_CHARS,
        )
    except Exception as exc:
        log(f"文件片段恢复失败: {exc}", "DEBUG", tag="压缩")
        return ""
    header = "[系统] 上下文已压缩。以下是最近处理的文件数据，仅供参考，不影响已读范围。"
    sections: list[str] = []
    remaining = _REHYDRATE_TOTAL_CHARS - len(header)
    for block in blocks:
        if len(block) + 2 <= remaining:
            sections.append(block)
            remaining -= len(block) + 2
    return "\n\n".join([header, *sections]) if sections else ""


async def _handle_overflow(
        ctx: ExecutionContext,
        state: RoundState,
        exc: Exception,
        request: list[dict] | None = None,
) -> bool:
    """上下文溢出压缩路径：LLM 上下文超限时紧急压缩后重试。

    已压缩（可安全重试）返回 True；非溢出错误或连续压缩无效返回 False，
    由主循环原样抛出（连续压缩无效时放弃，防止死循环）。
    """
    from agent.llm.resilience import classify_llm_error

    mind = ctx.mind
    classified = classify_llm_error(exc)
    if not (
        classified.should_compress
        and mind.compressor is not None
        and state.consecutive_overflow_compressions < 2
    ):
        return False
    state.consecutive_overflow_compressions += 1
    log(
        f"LLM 上下文超限，执行紧急压缩 (第 {state.consecutive_overflow_compressions} 次)",
        "WARNING", tag="压缩",
    )
    end = state.pending_start if state.pending_start is not None else len(ctx.tool_chain)
    history, pending = ctx.tool_chain[:end], ctx.tool_chain[end:]
    async with mind.compressor.scope_lock(ctx.current_scope):
        base, chain = await _compress_context(
            mind, ctx.base_messages, history, ctx.current_scope,
            tools=ctx.active_tools, pending=pending,
        )
    if (ctx.base_messages, history) == (base, chain):
        # 未收录端点可能小于本地预算。只重排尚未交付的正文，不重放工具。
        if not request:
            return False
        from agent.context.compressor import ContextCompressor

        tools = state.tool_view.tools or ctx.active_tools
        before = ContextCompressor.estimate_request_tokens(request, tools)
        # 端点没有报告实际缺口时，先温和收缩，仍被拒绝才扩大缩减幅度。
        divisor = 10 if state.consecutive_overflow_compressions == 1 else 4
        ctx.pipeline.fit_request(
            request, max(1, before // divisor), ContextCompressor.estimate_text_tokens, reserve_next=False,
        )
        after = ContextCompressor.estimate_request_tokens(request, tools)
        if after >= before:
            log("上下文已超限，没有可继续压缩的正文，停止重复提交", "WARNING", tag="压缩")
            return False
        ctx.execution_steps.append(f"→ 端点窗口不足，收紧未提交的工具结果 {before} → {after} tokens")
        state.iteration += 1
        return True
    ctx.base_messages, ctx.tool_chain = base, chain + pending
    if pending:
        state.pending_start = len(chain)
    # 紧急压缩后旧真用量已失真，清零防止下轮误判再次溢出
    state.last_input_tokens = 0
    ctx.execution_steps.append(f"→ 第{state.iteration + 1}轮: 上下文超限，已紧急压缩")
    state.iteration += 1
    return True
