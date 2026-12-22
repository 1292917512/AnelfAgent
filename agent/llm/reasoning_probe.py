"""按模型的实际出站协议验证思考协约，不参与正常对话。

模型看到：每档仅发送固定的短样例，不携带历史和工具。
Token 影响：仅主动生成时最多验证七档，每档限制 512 个输出 token。
缓存影响：使用独立客户端，不改变主模型的请求前缀、协议学习和参数降级状态。
"""

from __future__ import annotations

import asyncio
import json
from contextlib import aclosing
from dataclasses import replace

import httpx

from core.entity import EntityRegistry

from .config import LLMClientConfig
from .llm_client import LLMClient
from .protocol import ChatProtocol, TransportMode
from .reasoning import CANONICAL_EFFORTS, standard_thinking, to_litellm_effort
from .request_observation import RequestObservation
from .resilience import ErrorCategory, classify_llm_error


class UnverifiedEffort(ValueError):
    """端点没有证明该档位可用，允许继续验证其他档位。"""


async def verify_effort(cfg: LLMClientConfig, protocol: ChatProtocol, effort: str) -> None:
    """使用待验证的标准协约走正式请求路径，逐档隔离客户端的自适应学习。"""
    probe = LLMClient(config=replace(
        cfg, chat_protocol=protocol.value, builtin_tools=[], supports_reasoning=True,
        thinking=standard_thinking((effort,)), thinking_endpoint="", reasoning_effort="", reply_reasoning_auto=False,
    ))
    observation = RequestObservation(capture_fields=False)
    text = False
    native_responses = False
    wire_effort: str | None = None

    async def check_request(request: httpx.Request) -> None:
        """只核对独立探测客户端最后一次请求的档位，不保存请求内容。"""
        nonlocal wire_effort
        wire_effort = None
        try:
            body = json.loads(await request.aread())
        except ValueError:
            return
        reasoning = body.get("reasoning") if isinstance(body, dict) else None
        if isinstance(reasoning, dict):
            wire_effort = reasoning.get("effort")

    try:
        if protocol == ChatProtocol.RESPONSES:
            responses = probe.responses_client()
            if responses.route.transport == TransportMode.NATIVE:
                responses.http_handler.client.event_hooks["request"].append(check_request)
                native_responses = True
        async with asyncio.timeout(30), aclosing(probe.chat_stream(
            [{"role": "user", "content": "Reply with only OK."}],
            options={"reasoning_effort": effort, "max_tokens": 512}, request_observer=observation,
        )) as chunks:
            async for chunk in chunks:
                if effort == "off" and (chunk.reasoning_content or chunk.thinking_blocks or chunk.reasoning_details):
                    raise UnverifiedEffort("请求关闭思考后仍返回了推理内容")
                if chunk.finish_reason in {"length", "content_filter", "error"}:
                    raise UnverifiedEffort("验证回复不完整，无法确认该档位")
                text |= bool(chunk.content.strip())
        if native_responses and wire_effort != to_litellm_effort(effort):
            raise UnverifiedEffort("Responses 最终请求未携带指定思考档位")
        if observation.protocol != protocol or observation.reasoning_effort != effort or not text:
            raise UnverifiedEffort("未确认思考参数已发送并返回有效正文")
    finally:
        EntityRegistry.unregister(probe.get_entity_name())
        await probe.close()


async def detect_efforts(
    cfg: LLMClientConfig, protocol: ChatProtocol, effort: str | None = None,
) -> tuple[str, ...]:
    """限制同一模型的并发。只排除明确未通过的档位，连接或额度异常时取消整批。"""
    if effort is not None and effort not in CANONICAL_EFFORTS:
        raise ValueError("未知的思考档位")
    levels = (effort,) if effort is not None else CANONICAL_EFFORTS
    slots = asyncio.Semaphore(2)

    async def check(level: str) -> bool:
        async with slots:
            try:
                await verify_effort(cfg, protocol, level)
            except Exception as exc:
                if effort is not None:
                    raise
                error = classify_llm_error(exc)
                if (isinstance(exc, UnverifiedEffort) or error.category == ErrorCategory.PARAM_ERROR
                        or error.status_code == 422):
                    return False
                if error.category == ErrorCategory.TIMEOUT:
                    raise ValueError("验证思考档位超时，原协约未修改") from exc
                raise
            return True

    tasks = [asyncio.create_task(check(level)) for level in levels]
    try:
        passed = await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    accepted = tuple(level for level, ok in zip(levels, passed, strict=True) if ok)
    if not accepted:
        raise ValueError("未验证到可用的标准思考档位，原协约未修改")
    return accepted
