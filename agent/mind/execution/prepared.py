"""在同一回复等待工具时预备一次历史摘要。

模型只接收现有压缩器的历史摘要请求，无工具派发或旁支会话。
Token 额外开销至多一次预备流程，失配或结束时取消。
缓存只在实际采用摘要时按现有压缩规则失效。
"""

from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from agent.context.compressor import CompressionConfig, ContextCompressor
from agent.mind.execution.state import ExecutionContext, RoundState, ThinkMode
from core.log import log

Messages = list[dict[str, Any]]


@dataclass
class PreparedSummary:
    scope: str
    base: Messages
    chain: Messages
    tools: Messages
    config: CompressionConfig
    job: asyncio.Task[tuple[Messages, Messages]]
    used: bool = False

    @classmethod
    def start(cls, ctx: ExecutionContext, state: RoundState) -> None:
        compressor = ctx.mind.compressor
        if (state.prepared or ctx.mode != ThinkMode.REPLY or not isinstance(compressor, ContextCompressor)
                or not compressor.can_prepare(ctx.current_scope)):
            return
        threshold = compressor.threshold_tokens()
        config = compressor.config
        if not (0 < threshold * 0.9 <= state.last_input_tokens < threshold):
            return
        history_size = len(ctx.tool_chain) + sum(m.get("role") != "system" for m in ctx.base_messages)
        if history_size < config.protect_last_n + config.min_compressible:
            return
        base, chain, tools = deepcopy((ctx.base_messages, ctx.tool_chain, ctx.active_tools))
        job = asyncio.create_task(compressor.compress_messages(
            base, chain, scope=ctx.current_scope, tools=tools, preview=True,
            summarizer=ctx.mind.model_invoker.summarize_text,
        ), name="prepare-summary")
        state.prepared = cls(ctx.current_scope, base, chain, tools, config, job)

    async def take(self, ctx: ExecutionContext, chain: Messages) -> tuple[Messages, Messages] | None:
        if self.used:
            return None
        self.used = True
        compressor = ctx.mind.compressor
        if (not compressor or ctx.current_scope != self.scope or not compressor.can_prepare(self.scope)
                or self.base != ctx.base_messages or self.chain != chain[:len(self.chain)]
                or self.tools != ctx.active_tools or self.config != compressor.config):
            await self.close()
            return None
        try:
            async with asyncio.timeout(15):
                base, tail = await self.job
        except Exception as exc:
            log(f"预备摘要不可用，按当前上下文压缩: {exc}", "DEBUG", tag="压缩")
            return None
        if not compressor.can_prepare(self.scope) or self.config != compressor.config:
            return None
        before = compressor.estimate_tokens(self.base + self.chain)
        after = compressor.estimate_tokens(base + tail)
        if after >= before:
            return None
        compressor.commit_summary(self.scope, before, after)
        return base, tail + chain[len(self.chain):]

    async def close(self) -> None:
        if not self.job.done():
            self.job.cancel()
        await asyncio.gather(self.job, return_exceptions=True)
