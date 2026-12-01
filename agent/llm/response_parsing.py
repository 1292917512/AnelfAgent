"""聊天响应解析：litellm 流式增量聚合、tool_calls 缓冲合并与 ChatResult 构建。

Model Experience:
- 模型看到什么：完整签名思考块在后续执行轮次原样回传。
- token 影响：签名本身不提供文本，额外输入由实际载体决定。
- 缓存影响：仅附加执行链消息，不修改稳定前缀。
"""

from __future__ import annotations

import json
import re
from typing import Any, AsyncGenerator, Dict, List, Optional

from agent.llm.types import (
    ChatResult,
    ChatStreamDelta,
    ToolCall,
    UsageInfo,
    _usage_int,
    cache_tokens_from_usage,
    usage_has_cache_fields,
    usage_prompt_includes_cache,
)
from core.log import log

_THINK_TAG_RE = re.compile(r"<think>(.*?)</think>", re.DOTALL)


def clean_internal_output(text: str) -> str:
    """取得内部模型任务的正文，移除思考块与模型包装标签，保留正文换行。"""
    text = _THINK_TAG_RE.sub("", text)
    return re.sub(r"</?(?:minimax|invoke|parameter)[^>]*>", "", text).strip()


def install_usage_tap(stream: Any) -> Optional[Dict[str, Any]]:
    """给 litellm 流式包装器装原始 usage 旁路，返回汇合槽（无旁路时 None）。

    litellm 的流式 chunk 转换对供应商 usage 有两层失真：丢弃供应商扩展
    字段（DeepSeek prompt_cache_hit_tokens 等——openai SDK 层字段完好，
    litellm 均丢）；对未收录模型（openai/glm-5.3 等）更会用本地 tiktoken
    估算整体伪造 usage（prompt 偏离端点真实值、completion 清零、缓存
    details 丢失，2026-09 glm-5.3 实测 prompt 虚高 1.8 倍）。本函数以透明
    转发生成器替换包装器的 completion_stream：转发每个原始 chunk 前把其
    usage 的真实数值全量挖进汇合槽；下游构造 UsageInfo 时以槽内值为准。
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

    async def _tapped() -> AsyncGenerator[Any, None]:
        async for raw_chunk in raw:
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
            yield raw_chunk

    stream.completion_stream = _tapped()
    return sink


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


async def _iter_stream(
    stream: Any,
    tc_bufs: Dict[int, Dict[str, str]],
    usage_sink: Optional[Dict[str, int]] = None,
) -> AsyncGenerator[ChatStreamDelta, None]:
    """解析 LiteLLM 流，并保留跨 chunk 的工具与推理缓冲。"""
    # reasoning_details 逐块累积缓冲（块间独立：第二个 detail 块的文本
    # 长度与第一块无关，共享单一缓冲会把短块整块跳过、推理静默丢失）
    rd_bufs: Dict[int, str] = {}
    thinking_acc = _ThinkingAccumulator()
    # 已作为 early_tool_calls 发射过的缓冲 index：提前发射不消费缓冲
    # （最终批次仍含全量供对账），去重靠该集合
    emitted_early: set[int] = set()
    async for chunk in stream:
        choices = getattr(chunk, "choices", None) or []
        if not choices:
            stream_usage = _merge_sink(
                _usage_from_object(getattr(chunk, "usage", None)), usage_sink,
            )
            if stream_usage:
                yield ChatStreamDelta(usage=stream_usage)
            continue
        choice = choices[0]
        delta = getattr(choice, "delta", None)
        finish = getattr(choice, "finish_reason", None) or ""
        if delta is None:
            # finish 落在无 delta 的 chunk 上：仍要完成工具缓冲收尾，
            # 否则这批 tool_calls 会滞留到流尾被误判为残缺丢弃
            if finish in ("tool_calls", "stop") and tc_bufs:
                completed = _complete_tool_buffers(tc_bufs)
                tc_bufs.clear()
                yield ChatStreamDelta(
                    tool_calls=completed, finish_reason="tool_calls",
                    thinking_blocks=thinking_acc.thinking_blocks(),
                    reasoning_details=thinking_acc.reasoning_details(),
                )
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

        early_ready: list[ToolCall] = []
        for tc_chunk in getattr(delta, "tool_calls", None) or []:
            # 部分 provider 会把 index 返回为字符串，统一强转 int，
            # 避免混合类型 key 在 sorted() 时炸 TypeError
            idx = _normalize_tc_index(
                getattr(tc_chunk, "index", None), len(tc_bufs)
            )
            is_new_index = idx not in tc_bufs
            buf = tc_bufs.setdefault(idx, {"id": "", "name": "", "arguments": ""})
            tc_id = getattr(tc_chunk, "id", None)
            if tc_id:
                buf["id"] = tc_id
            func = getattr(tc_chunk, "function", None)
            if func:
                if getattr(func, "name", None):
                    buf["name"] = func.name
                arguments = getattr(func, "arguments", None)
                if arguments:
                    buf["arguments"] += str(arguments)
            # 新更高 index 出现 = 模型已推进到下一个调用，低位缓冲可证明
            # 完整（参数通过 JSON 校验者）→ 随本 chunk 提前发射，供执行层
            # 在流继续生成时就分发。协议不保证片段永不回补低位 index，
            # 故只发射校验通过者；最终批次仍含全量，执行层按 id 对账兜底
            if is_new_index:
                for lower_idx in sorted(i for i in tc_bufs if i < idx):
                    if lower_idx in emitted_early:
                        continue
                    call = _early_complete_call(tc_bufs[lower_idx])
                    if call is not None:
                        emitted_early.add(lower_idx)
                        early_ready.append(call)

        completed_tools = (
            _complete_tool_buffers(tc_bufs)
            if finish in ("tool_calls", "stop") and tc_bufs
            else []
        )
        if completed_tools:
            tc_bufs.clear()
        elif finish == "length" and tc_bufs:
            log(
                f"流式输出达到长度上限，丢弃 {len(tc_bufs)} 个不完整的 tool_call 缓冲",
                "WARNING", tag="模型",
            )
            tc_bufs.clear()
        # usage 通常在最终 chunk：带 finish 的 chunk 或无 choices 的 usage-only
        # chunk（上方分支）；但部分端点（阿里 anthropic 网关）会在 finish chunk
        # 之后再发一个带空 choice、finish=None 的 usage chunk——
        # 只要 chunk 携带 usage 就一律透传，避免静默丢弃
        chunk_usage = _merge_sink(
            _usage_from_object(getattr(chunk, "usage", None)), usage_sink,
        )
        yield ChatStreamDelta(
            content=content,
            tool_calls=completed_tools,
            early_tool_calls=early_ready,
            finish_reason=finish,
            reasoning_content=reasoning,
            usage=chunk_usage,
            thinking_blocks=thinking_acc.thinking_blocks() if finish else None,
            reasoning_details=thinking_acc.reasoning_details() if finish else None,
        )

def _normalize_tc_index(raw: Any, fallback: int) -> int:
    """将流式 tool_call 的 index 归一化为 int，非法值回退为 fallback。"""
    if raw is None:
        return 0
    try:
        return int(raw)
    except (TypeError, ValueError):
        return fallback

def _early_complete_call(buf: Dict[str, str]) -> Optional[ToolCall]:
    """缓冲是否可提前发射：id/name 齐备且 arguments 是完整 JSON。

    "更高 index 已出现"只证明模型推进到了下一个调用，参数本身必须
    自证完整（能解析即闭合）——协议不保证低位片段永不回补，无法解析
    的缓冲留给最终批次。空参数（""）与"参数未到"不可区分，保守不发射。
    """
    if not buf["id"] or not buf["name"] or not buf["arguments"]:
        return None
    try:
        json.loads(buf["arguments"])
    except (json.JSONDecodeError, ValueError):
        return None
    return ToolCall(
        id=buf["id"],
        name=buf["name"],
        arguments=buf["arguments"],
        raw=ToolCall.wire_raw(buf["id"], buf["name"], buf["arguments"]),
    )


def _complete_tool_buffers(
    tc_bufs: Dict[int, Dict[str, str]],
) -> list[ToolCall]:
    result: list[ToolCall] = []
    for _, buf in sorted(tc_bufs.items()):
        if not buf["name"]:
            log(
                f"丢弃无名流式 tool_call 片段: id={buf['id']} args={buf['arguments'][:120]}",
                "WARNING", tag="模型",
            )
            continue
        call_id = buf["id"] or f"tc_{len(result)}"
        result.append(ToolCall(
            id=call_id,
            name=buf["name"],
            arguments=buf["arguments"],
            raw=ToolCall.wire_raw(call_id, buf["name"], buf["arguments"]),
        ))
    return result

# ------------------------------------------------------------------
# 响应解析
# ------------------------------------------------------------------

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

    return ChatResult(
        content=msg.content or "",
        tool_calls=_parse_tool_calls(getattr(msg, "tool_calls", None)),
        finish_reason=getattr(choice, "finish_reason", None) or "",
        reasoning_content=_extract_reasoning(msg, raw_dict),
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

def _parse_tool_calls(raw_tool_calls: Any) -> list[ToolCall]:
    """解析 tool_calls，兼容 OpenAI 对象 / dict / anthropic tool_use 原始形态。

    部分 anthropic 桥接端点返回的 tool_call 结构不标准（function 为 dict、
    或 name 位于顶层），此处做多形态兜底；名字缺失的调用丢弃并输出原始
    结构日志，避免空调用在思维循环中反复失败。
    """
    if not raw_tool_calls:
        return []
    result: list[ToolCall] = []
    for i, tc in enumerate(raw_tool_calls):
        raw_dict: dict = {}
        if hasattr(tc, "model_dump"):
            try:
                raw_dict = tc.model_dump()
            except Exception:
                raw_dict = {}
        elif isinstance(tc, dict):
            raw_dict = tc

        func = getattr(tc, "function", None)
        if func is None and isinstance(tc, dict):
            func = tc.get("function")

        func_name: Any = None
        func_args: Any = None
        if isinstance(func, dict):
            func_name = func.get("name")
            func_args = func.get("arguments")
        elif func is not None:
            func_name = getattr(func, "name", None)
            func_args = getattr(func, "arguments", None)
        else:
            # anthropic tool_use 原始形态：{type: "tool_use", name, input}
            func_name = raw_dict.get("name")
            func_args = raw_dict.get("input") if "input" in raw_dict else raw_dict.get("arguments")

        name = func_name.strip() if isinstance(func_name, str) else ""
        if not name:
            log(
                f"丢弃无名 tool_call（端点返回结构异常）: {json.dumps(raw_dict, ensure_ascii=False)[:300]}",
                "WARNING", tag="模型",
            )
            continue

        args_str = func_args if isinstance(func_args, str) else json.dumps(
            func_args if func_args is not None else {}, ensure_ascii=False,
        )
        tc_id = getattr(tc, "id", None) or raw_dict.get("id") or f"tc_{i}"
        result.append(ToolCall(
            id=str(tc_id),
            name=name,
            arguments=args_str,
            # raw 必须是规范形态（含 id）：think_loop 用 raw 拼装 assistant 历史
            # 消息的 tool_calls 字段，缺 id 会破坏与 tool 响应的配对（端点用
            # <name>:<index> 重建内部 ID 后报错）
            raw=ToolCall.wire_raw(str(tc_id), name, args_str),
        ))
    return result
