"""聊天响应解析：litellm 流式增量聚合、tool_calls 缓冲合并与 ChatResult 构建。

Model Experience:
- 模型看到什么：原生推理文本、密文或签名思考块在后续工具轮原样回传。
- token 影响：签名本身不提供文本，额外输入由实际载体决定。
- 缓存影响：仅附加执行链消息，不修改稳定前缀。
"""

from __future__ import annotations

import inspect
import json
import re
from collections.abc import AsyncIterator
from typing import Any, AsyncGenerator, Dict, List, Optional

from agent.llm.chat_tool_calls import TOOL_FINISH_REASONS, ToolBuffers, ToolCallStream
from agent.llm.chat_tool_calls import parse_tool_calls as _parse_tool_calls
from agent.llm.request_observation import RequestObservation
from agent.llm.types import (
    ChatResult,
    ChatStreamDelta,
    UsageInfo,
    _usage_int,
    cache_tokens_from_usage,
    usage_has_cache_fields,
    usage_prompt_includes_cache,
)

_THINK_TAG_RE = re.compile(r"<think>(.*?)</think>", re.DOTALL)


def clean_internal_output(text: str) -> str:
    """取得内部模型任务的正文，移除思考块与模型包装标签，保留正文换行。"""
    text = _THINK_TAG_RE.sub("", text)
    return re.sub(r"</?(?:minimax|invoke|parameter)[^>]*>", "", text).strip()


def unwrap_internal_json(raw: str) -> str:
    """只移除结构化输出外部的思考块和代码围栏，不修改 JSON 字符串中的原文。"""
    text = raw.strip().removeprefix("\ufeff").lstrip()
    if not text:
        raise ValueError("模型未返回正文")
    thinking = re.match(r"<(think|thinking)>", text, re.IGNORECASE)
    if thinking:
        end = re.search(rf"</{thinking[1]}>", text, re.IGNORECASE)
        if end is None:
            raise ValueError("模型思考块未闭合")
        text = text[end.end():].lstrip()
        if not text:
            raise ValueError("模型只返回了思考块")
    if text.startswith("```"):
        if not text.endswith("```") or len(text) < 6:
            raise ValueError("模型代码块不完整或含额外正文")
        text = text[3:-3].strip()
        if text[:4].lower() == "json":
            text = text[4:].lstrip()
    return text


def parse_internal_array(raw: str) -> list[Any]:
    """解包完整的内部模型数组，不从说明、思考或截断的输出里猜测结果。"""
    text = unwrap_internal_json(raw)
    try:
        items = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"无效 JSON 数组（{len(text)} 字符，第 {exc.lineno} 行第 {exc.colno} 列）") from None
    if not isinstance(items, list):
        raise ValueError("模型输出须为 JSON 数组")
    return items


def install_usage_tap(stream: Any) -> Optional[Dict[str, Any]]:
    """给 litellm 流式包装器装原始 usage 旁路，返回汇合槽（无旁路时 None）。

    litellm 的流式 chunk 转换对供应商 usage 有两层失真：丢弃供应商扩展
    字段（DeepSeek prompt_cache_hit_tokens 等——openai SDK 层字段完好，
    litellm 均丢）；对未收录模型（openai/glm-5.3 等）更会用本地 tiktoken
    估算整体伪造 usage（prompt 偏离端点真实值、completion 清零、缓存
    details 丢失，2026-09 glm-5.3 实测 prompt 虚高 1.8 倍）。本函数以透明
    转发迭代器保留原始流的关闭方法，每个原始 chunk 的用量在转发前记录，
    下游构造 UsageInfo 时以槽内值为准。
    litellm 内部结构变化（属性缺失）时不装旁路，优雅降级为现状
    （字段缺失 = 不可观测），零侵入风险。

    汇合槽键：seen=原始流出现过 usage；fields=usage 携带缓存字段（存在性，
    与值无关）；includes=原始 usage 的记账口径（prompt 是否含缓存）；
    prompt/completion/total=原始真实 token 数；read/creation=非零缓存值。
    """
    raw = getattr(stream, "completion_stream", None)
    if raw is None or not hasattr(raw, "__aiter__"):
        return None
    sink: Dict[str, Any] = {}

    stream.completion_stream = _UsageTap(raw, sink)
    return sink


class _UsageTap(AsyncIterator[Any]):
    """观察原始增量，同时让 LiteLLM 的关闭请求能到达上游连接。"""

    def __init__(self, raw: Any, sink: dict[str, Any]) -> None:
        self._raw = raw
        self._iterator = aiter(raw)
        self._sink = sink

    async def aclose(self) -> None:
        """兼容提供 aclose、异步 close 或同步 close 的流，包括尚未读取第一帧的流。"""
        if self._raw is None:
            return
        raw, self._raw = self._raw, None
        close = getattr(raw, "aclose", None) or getattr(raw, "close", None) or getattr(self._iterator, "aclose", None)
        if close is not None:
            result = close()
            if inspect.isawaitable(result):
                await result

    async def __anext__(self) -> Any:
        if self._raw is None:
            raise StopAsyncIteration
        raw_chunk = await anext(self._iterator)
        sink = self._sink
        # 仅含密文的扩展帧可能被 LiteLLM 当作空增量过滤，暂存至下一有效帧。
        choices = getattr(raw_chunk, "choices", None)
        if choices and (encrypted := _encrypted_content(getattr(choices[0], "delta", None))):
            sink["encrypted_content"] = encrypted
        usage = getattr(raw_chunk, "usage", None)
        if usage is not None:
            sink["seen"] = True
            prompt = _usage_int(usage, "prompt_tokens")
            completion = _usage_int(usage, "completion_tokens")
            total = _usage_int(usage, "total_tokens")
            if prompt:
                sink["prompt"] = prompt
            if completion:
                sink["completion"] = completion
            if total:
                sink["total"] = total
            # 记账口径（prompt 是否含缓存）随原始 usage 的字段形态判定
            sink["includes"] = usage_prompt_includes_cache(usage)
            if usage_has_cache_fields(usage):
                sink["fields"] = True
            read, creation = cache_tokens_from_usage(usage)
            if read:
                sink["read"] = read
            if creation:
                sink["creation"] = creation
        return raw_chunk


def _merge_sink(usage: Optional[UsageInfo], sink: Optional[Dict[str, Any]]) -> Optional[UsageInfo]:
    """用旁路汇合槽补全 UsageInfo：真实 token 数值 + 可观测性动态判定。

    旁路见过原始 usage（sink 有 prompt）时全字段以原始值为准——主路
    litellm 数值可能是对未收录模型的 tiktoken 估算（尺度与端点真实
    token 不一致，混入会把缓存命中率拉向 ~50% 的数学假象），口径也随
    原始 usage 的字段形态判定。旁路未见原始 usage 时保持主路数值，
    仅在缓存值来自旁路时按其口径修正（Anthropic 网关上 litellm 主路
    未补回缓存量的形态）。

    可观测性：旁路见过原始 usage 但其上无缓存字段 ⇒ 端点流式不回报
    （不可观测，而非真实 0%）；主路有值时一律不动。
    """
    if usage is None:
        if not sink or not sink.get("prompt"):
            return usage
        # 主路 usage 缺失但旁路见过原始 usage：以旁路真实值构造，
        # 避免端点已回报的用量被静默丢弃
        prompt = sink["prompt"]
        completion = sink.get("completion", 0)
        return UsageInfo(
            prompt_tokens=prompt,
            completion_tokens=completion,
            total_tokens=sink.get("total") or prompt + completion,
            cache_read_input_tokens=sink.get("read", 0),
            cache_creation_input_tokens=sink.get("creation", 0),
            cache_observable=bool(sink.get("fields")),
            prompt_includes_cache=bool(sink.get("includes", True)),
        )
    if not sink:
        return usage
    prompt = usage.prompt_tokens
    completion = usage.completion_tokens
    total = usage.total_tokens
    read = usage.cache_read_input_tokens
    creation = usage.cache_creation_input_tokens
    includes = usage.prompt_includes_cache
    if sink.get("prompt"):
        prompt = sink["prompt"]
        completion = sink.get("completion", 0)
        total = sink.get("total") or prompt + completion
        read = sink.get("read", 0)
        creation = sink.get("creation", 0)
        includes = bool(sink.get("includes", True))
    else:
        read = read or sink.get("read", 0)
        creation = creation or sink.get("creation", 0)
        if sink.get("includes") is False and (
            read != usage.cache_read_input_tokens
            or creation != usage.cache_creation_input_tokens
        ):
            includes = False
    observable = usage.cache_observable or bool(sink.get("fields"))
    if (
        prompt == usage.prompt_tokens
        and completion == usage.completion_tokens
        and total == usage.total_tokens
        and read == usage.cache_read_input_tokens
        and creation == usage.cache_creation_input_tokens
        and observable == usage.cache_observable
        and includes == usage.prompt_includes_cache
    ):
        return usage
    return UsageInfo(
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=total,
        cache_read_input_tokens=read,
        cache_creation_input_tokens=creation,
        cache_observable=observable,
        prompt_includes_cache=includes,
    )


class _ThinkingAccumulator:
    """流式 thinking_blocks / reasoning_details 装配器。

    合并语义对齐 litellm stream_chunk_builder：thinking 文本片段累积、
    signature 到达即闭合一个块；redacted_thinking 整块附加。流式路径没有
    raw 响应体，聚合结果随 finish 片段带出，供历史消息回传（Anthropic
    交错思考 + tool_use 缺签名块会被端点 400 拒绝）。
    """

    def __init__(self) -> None:
        self._blocks: List[Dict[str, Any]] = []
        self._text_parts: List[str] = []
        self._signature: Optional[str] = None
        self._rd_latest: Dict[int, Dict[str, Any]] = {}

    def feed(self, delta: Any) -> None:
        for block in getattr(delta, "thinking_blocks", None) or []:
            btype = block.get("type") if isinstance(block, dict) else getattr(block, "type", None)
            if btype == "redacted_thinking":
                self._flush_block()
                data = block.get("data") if isinstance(block, dict) else getattr(block, "data", None)
                if data:
                    self._blocks.append({"type": "redacted_thinking", "data": data})
                continue
            text = block.get("thinking") if isinstance(block, dict) else getattr(block, "thinking", None)
            if text:
                self._text_parts.append(str(text))
            signature = block.get("signature") if isinstance(block, dict) else getattr(block, "signature", None)
            if signature:
                self._signature = str(signature)
                self._flush_block()
        # reasoning_details 每块的 text 是累积形态，同位置后者覆盖前者即终态
        for pos, detail in enumerate(getattr(delta, "reasoning_details", None) or []):
            item = self._detail_to_dict(detail)
            if item is not None:
                self._rd_latest[pos] = item

    @staticmethod
    def _detail_to_dict(detail: Any) -> Optional[Dict[str, Any]]:
        if isinstance(detail, dict):
            return dict(detail)
        text = getattr(detail, "text", None)
        if text is None:
            return None
        item: Dict[str, Any] = {"text": text}
        for key in ("type", "signature", "format", "index", "id"):
            val = getattr(detail, key, None)
            if val is not None:
                item[key] = val
        return item

    def _flush_block(self) -> None:
        if self._signature:
            self._blocks.append({
                "type": "thinking",
                "thinking": "".join(self._text_parts),
                "signature": self._signature,
            })
        self._text_parts = []
        self._signature = None

    def thinking_blocks(self) -> Optional[List[Dict[str, Any]]]:
        self._flush_block()
        return list(self._blocks) or None

    def reasoning_details(self) -> Optional[List[Dict[str, Any]]]:
        if not self._rd_latest:
            return None
        return [self._rd_latest[pos] for pos in sorted(self._rd_latest)]


def _encrypted_content(message: Any) -> str:
    """取完整的 Chat 推理密文，非流式扩展字段可能被 SDK 收入 provider_specific_fields。"""
    encrypted = getattr(message, "encrypted_content", None)
    extensions = getattr(message, "provider_specific_fields", None)
    if not encrypted and isinstance(extensions, dict):
        encrypted = extensions.get("encrypted_content")
    return encrypted if isinstance(encrypted, str) else ""


async def _iter_stream(
    stream: Any,
    tc_bufs: ToolBuffers,
    usage_sink: Optional[Dict[str, Any]] = None,
    observer: RequestObservation | None = None,
) -> AsyncGenerator[ChatStreamDelta, None]:
    """解析 LiteLLM 流，并保留跨 chunk 的工具与推理缓冲。"""
    # reasoning_details 逐块累积缓冲（块间独立：第二个 detail 块的文本
    # 长度与第一块无关，共享单一缓冲会把短块整块跳过、推理静默丢失）
    rd_bufs: Dict[int, str] = {}
    thinking_acc = _ThinkingAccumulator()
    tool_stream = ToolCallStream(tc_bufs)
    finished = False
    async for chunk in stream:
        if observer and observer.speed:
            observer.speed.observe(chunk)
        choices = getattr(chunk, "choices", None) or []
        chunk_usage = _merge_sink(
            _usage_from_object(getattr(chunk, "usage", None)), usage_sink,
        )
        # 末帧之后仍可能收到单独的用量，不能重新开启工具批次。
        if finished or not choices:
            if chunk_usage:
                yield ChatStreamDelta(usage=chunk_usage)
            continue
        choice = choices[0]
        delta = getattr(choice, "delta", None)
        if observer:
            observer.observe_chat_message(delta)
        finish = getattr(choice, "finish_reason", None) or ""
        finished = bool(finish)
        if delta is None and not finish and not chunk_usage:
            continue
        content = getattr(delta, "content", None) or ""
        thinking_acc.feed(delta)
        reasoning = ""
        rc = getattr(delta, "reasoning_content", None)
        if isinstance(rc, str) and rc:
            reasoning = rc
        else:
            for pos, detail in enumerate(getattr(delta, "reasoning_details", None) or []):
                text = detail.get("text", "") if isinstance(detail, dict) else getattr(detail, "text", "")
                if not text:
                    continue
                prev = rd_bufs.get(pos, "")
                if len(text) > len(prev):
                    reasoning += text[len(prev):]
                    rd_bufs[pos] = text

        fragments = getattr(delta, "tool_calls", None)
        early_ready = tool_stream.feed(fragments, final=finished) if fragments else []
        completed_tools = tool_stream.finish(finish) if finished and tc_bufs else []
        encrypted = usage_sink.pop("encrypted_content", "") if usage_sink else ""
        yield ChatStreamDelta(
            content=content,
            tool_calls=completed_tools,
            early_tool_calls=early_ready,
            finish_reason=finish,
            reasoning_content=reasoning,
            encrypted_content=encrypted or _encrypted_content(delta),
            usage=chunk_usage,
            thinking_blocks=thinking_acc.thinking_blocks() if finish else None,
            reasoning_details=thinking_acc.reasoning_details() if finish else None,
        )
    if tc_bufs:
        tc_bufs.clear()
        raise ValueError("tool_call 流缺少终态，无法确认整批调用")


def _parse_response(resp: Any) -> ChatResult:
    """将 litellm 统一响应解析为 ChatResult（含 usage）。"""
    choices = getattr(resp, "choices", None) or []
    raw_dict: Optional[dict] = resp.model_dump() if hasattr(resp, "model_dump") else None
    choice = choices[0] if choices else None
    msg = getattr(choice, "message", None) if choice is not None else None
    if msg is None:
        finish = (getattr(choice, "finish_reason", None) if choice else None) or "error"
        return ChatResult(
            content="",
            finish_reason=finish,
            raw=raw_dict,
            usage=_extract_usage(resp),
            model=getattr(resp, "model", "") or "",
        )

    usage = _extract_usage(resp)
    finish = getattr(choice, "finish_reason", None) or ""
    # 兼容省略结束原因的非流式端点和不同协议的正常工具终态。
    raw_calls = getattr(msg, "tool_calls", None) if not finish or finish in TOOL_FINISH_REASONS else None
    calls = _parse_tool_calls(raw_calls)
    if raw_calls and not calls:
        raise ValueError("tool_call 缺少名称，无法确认整批调用")

    return ChatResult(
        content=msg.content or "",
        tool_calls=calls,
        finish_reason=finish,
        reasoning_content=_extract_reasoning(msg, raw_dict),
        encrypted_content=_encrypted_content(msg),
        raw=raw_dict,
        usage=usage,
        model=getattr(resp, "model", "") or "",
    )

def _extract_usage(resp: Any) -> Optional[UsageInfo]:
    """从 litellm 响应中提取 token 用量。"""
    return _usage_from_object(getattr(resp, "usage", None))

def _usage_from_object(usage: Any) -> Optional[UsageInfo]:
    if not usage:
        return None
    cache_read, cache_creation = cache_tokens_from_usage(usage)
    result = UsageInfo(
        prompt_tokens=_int_attr(usage, "prompt_tokens"),
        completion_tokens=_int_attr(usage, "completion_tokens"),
        total_tokens=_int_attr(usage, "total_tokens"),
        cache_read_input_tokens=cache_read,
        cache_creation_input_tokens=cache_creation,
        # 字段存在性即观测性：字段在值为 0 = 真实未命中；字段缺失 = 端点不回报
        cache_observable=usage_has_cache_fields(usage),
        # 记账口径归一（Anthropic 原生口径 prompt 不含缓存）
        prompt_includes_cache=usage_prompt_includes_cache(usage),
    )
    return result if result.total_tokens or result.prompt_tokens or result.completion_tokens else None


def _int_attr(obj: Any, name: str) -> int:
    """从对象或 dict 上安全提取 int 字段。"""
    if isinstance(obj, dict):
        value = obj.get(name, 0)
    else:
        value = getattr(obj, name, 0)
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0

def _extract_reasoning(msg: Any, raw_response: Optional[dict] = None) -> str:
    """从响应中提取推理内容。

    支持三种来源（按优先级）：
    1. reasoning_content 字段（litellm 标准，Anthropic thinking blocks）
    2. reasoning_details 字段（自定义累积格式）
    3. <think> 标签（DeepSeek 等模型）
    """
    rc = getattr(msg, "reasoning_content", None)
    if rc and isinstance(rc, str):
        return rc

    details = getattr(msg, "reasoning_details", None)
    if not details and raw_response:
        choices = raw_response.get("choices", [])
        if choices:
            msg_dict = choices[0].get("message", {})
            if msg_dict.get("reasoning_content"):
                return str(msg_dict["reasoning_content"])
            details = msg_dict.get("reasoning_details")

    if details:
        parts: list[str] = []
        for d in details:
            text = d.get("text", "") if isinstance(d, dict) else getattr(d, "text", "")
            if text:
                parts.append(text)
        if parts:
            return "\n".join(parts)

    content = getattr(msg, "content", "") or ""
    m = _THINK_TAG_RE.search(content)
    return m.group(1).strip() if m else ""
