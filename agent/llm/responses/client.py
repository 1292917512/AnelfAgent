"""Responses API 客户端封装（基于 litellm.aresponses）。

Model Experience:
- 模型看到什么：原生推理和调用按原顺序回放，每个调用 ID 对应一份同类型的工具结果。
- token 影响：保留不透明推理状态；同一正文和工具调用不重复发送。
- 缓存影响：只追加当前执行链，不修改稳定前缀。
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterable
from enum import Enum
from typing import Any, AsyncGenerator, Dict, Optional, Union

import litellm

from agent.llm.network import ModelHTTPClient, model_network, model_request, network_stream
from agent.llm.protocol import BUILTIN_ITEMS, ChatProtocol, TransportMode
from agent.llm.providers.catalog import CATALOG
from agent.llm.request_observation import RequestObservation
from agent.llm.responses.router import (
    ResponsesCapabilityError,
    ResponsesRoute,
    require_operation,
    resolve_responses_route,
    validate_tools_for_route,
)
from agent.llm.responses.types import (
    TOOL_ITEM_TYPES,
    ResponseResult,
    ResponseStreamEvent,
    ResponseUsage,
    event_is_terminal,
    tool_item_complete,
)
from agent.llm.types import ToolCall, usage_count
from core.log import debug, log


def _as_dict(obj: Any) -> dict[str, Any]:
    if obj is None:
        return {}
    if isinstance(obj, dict):
        return obj
    if hasattr(obj, "model_dump"):
        dumped = obj.model_dump()
        return dumped if isinstance(dumped, dict) else {}
    if hasattr(obj, "dict"):
        dumped = obj.dict()
        return dumped if isinstance(dumped, dict) else {}
    data: dict[str, Any] = {}
    for key in (
        "id", "status", "model", "output", "usage", "error",
        "previous_response_id", "type", "content", "arguments", "input", "namespace",
        "call_id", "name", "text", "summary", "incomplete_details", "output_text",
    ):
        if hasattr(obj, key):
            data[key] = getattr(obj, key)
    return data


def _extract_usage(raw: dict[str, Any]) -> Optional[ResponseUsage]:
    usage = raw.get("usage")
    if not usage:
        return None
    if not isinstance(usage, dict):
        usage = _as_dict(usage) or getattr(usage, "__dict__", {})
    input_tokens = usage_count(usage, "input_tokens", "prompt_tokens")
    output_tokens = usage_count(usage, "output_tokens", "completion_tokens")
    total_tokens = usage_count(usage, "total_tokens")
    if input_tokens is None and output_tokens is None and total_tokens is None:
        return None
    return ResponseUsage(
        input_tokens=input_tokens or 0,
        output_tokens=output_tokens or 0,
        total_tokens=total_tokens or (input_tokens or 0) + (output_tokens or 0),
        raw=usage,
    )


def _tool_call_from_item(item: dict[str, Any]) -> Optional[ToolCall]:
    item_type = str(item.get("type", ""))
    if item_type not in TOOL_ITEM_TYPES or not tool_item_complete(item):
        return None
    name = str(item["name"]).strip()
    # 自由文本始终是单个 input 参数，保留空白和看起来像 JSON 的原文。
    arguments = {"input": item["input"]} if item_type == "custom_tool_call" else item.get("arguments", "")
    if not isinstance(arguments, str):
        arguments = json.dumps(arguments, ensure_ascii=False)
    call_id = str(item.get("call_id") or item.get("id") or "") \
        or f"fc_{name}_{uuid.uuid4().hex[:8]}"
    return ToolCall.from_function(call_id, name, arguments)


def _extract_text_and_tools(output: list[Any]) -> tuple[str, str, list[ToolCall]]:
    texts: list[str] = []
    reasoning_parts: list[str] = []
    tool_calls: list[ToolCall] = []
    for raw_item in output:
        item = raw_item if isinstance(raw_item, dict) else _as_dict(raw_item)
        item_type = str(item.get("type", ""))
        if item_type == "message":
            for part in item.get("content") or []:
                part_dict = part if isinstance(part, dict) else _as_dict(part)
                if part_dict.get("type") in {"output_text", "text"}:
                    text = part_dict.get("text") or part_dict.get("output_text") or ""
                    if text:
                        texts.append(str(text))
        elif item_type == "reasoning":
            summary = item.get("summary")
            if isinstance(summary, list):
                for part in summary:
                    part_dict = part if isinstance(part, dict) else _as_dict(part)
                    text = part_dict.get("text") or ""
                    if text:
                        reasoning_parts.append(str(text))
            content = item.get("content")
            if isinstance(content, str) and content:
                reasoning_parts.append(content)
        else:
            tool = _tool_call_from_item(item)
            if tool is not None:
                tool_calls.append(tool)
    return "\n".join(texts), "\n".join(reasoning_parts), tool_calls


def parse_responses_payload(
    payload: Any,
    *,
    transport: str = "",
    event_type: str = "",
) -> ResponseResult:
    """将 litellm Responses 响应解析为 ResponseResult。"""
    raw = _as_dict(payload)
    output_items = raw.get("output") or []
    if not isinstance(output_items, list):
        output_items = []
    normalized_output = [
        item if isinstance(item, dict) else _as_dict(item)
        for item in output_items
    ]
    text, reasoning, tool_calls = _extract_text_and_tools(normalized_output)
    if not text and isinstance(raw.get("output_text"), str):
        text = raw["output_text"]
    status = str(raw.get("status") or "completed")
    if raw.get("error") or event_type in {"response.failed", "response.error", "error"}:
        status = "failed"
    elif event_type == "response.cancelled":
        status = "cancelled"
    elif event_type == "response.incomplete" and status == "completed":
        status = "incomplete"
    return ResponseResult(
        id=str(raw.get("id") or ""),
        status=status,
        model=str(raw.get("model") or ""),
        output_text=text,
        reasoning_content=reasoning,
        tool_calls=tool_calls,
        output=normalized_output,
        usage=_extract_usage(raw),
        error=raw.get("error") if isinstance(raw.get("error"), dict) else None,
        previous_response_id=str(raw.get("previous_response_id") or ""),
        transport=transport,
        raw=raw,
    )


class _ReportedUsage:
    """在原生 Responses 的解析入口观察终帧，区分供应商用量与 SDK 补算。"""

    def __init__(self, provider: Any) -> None:
        self._provider = provider
        self.missing = False

    @classmethod
    def attach(cls, stream: Any) -> _ReportedUsage | None:
        """只替换原生流自己持有的引用，不修改共享配置，未暴露转换器时走 SDK 原结果。"""
        provider = getattr(stream, "__dict__", {}).get("responses_api_provider_config")
        if not callable(getattr(provider, "transform_streaming_response", None)):
            return None
        report = cls(provider)
        stream.responses_api_provider_config = report
        return report

    def __getattr__(self, key: str) -> Any:
        return getattr(self._provider, key)

    def transform_streaming_response(self, *args: Any, **kwargs: Any) -> Any:
        frame = kwargs.get("parsed_chunk")
        if isinstance(frame, dict) and frame.get("type") in ("response.completed", "response.incomplete"):
            response = frame.get("response")
            self.missing = isinstance(response, dict) and response.get("usage") is None
        return self._provider.transform_streaming_response(*args, **kwargs)


def normalize_stream_event(event: Any) -> ResponseStreamEvent:
    data = _as_dict(event)
    raw_type = data.get("type") or getattr(event, "type", "")
    if isinstance(raw_type, Enum):
        # OpenAI SDK 流事件的 type 是 str-enum 成员，py<3.12 下 str() 得到
        # "ResponsesAPIStreamEvents.RESPONSE_COMPLETED"，必须取 value
        raw_type = raw_type.value
    event_type = str(raw_type or "generic")
    return ResponseStreamEvent(
        type=event_type,
        data=data,
        is_terminal=event_is_terminal(event_type),
    )


def _convert_content_parts(content: list[Any], role: str) -> list[dict[str, Any]]:
    """将 Chat Completions 格式 content block 转为 Responses 格式部件。

    text → input_text（user）/ output_text（assistant）；
    image_url → input_image（字符串形式的 url 直取，兼容扁平字符串）。
    未识别的部件原样透传。
    """
    text_type = "output_text" if role == "assistant" else "input_text"
    parts: list[dict[str, Any]] = []
    for part in content:
        if not isinstance(part, dict):
            continue
        part_type = part.get("type")
        if part_type in ("text", "input_text", "output_text"):
            text = part.get("text") or ""
            if text:
                parts.append({"type": text_type, "text": str(text)})
        elif part_type == "image_url":
            image = part.get("image_url")
            url = image.get("url") if isinstance(image, dict) else image
            if isinstance(url, str) and url:
                parts.append({"type": "input_image", "image_url": url})
        else:
            parts.append(part)
    return parts


def messages_to_responses_input(
    messages: list[dict[str, Any]],
) -> tuple[str, Union[str, list[dict[str, Any]]]]:
    """将聊天消息转为 Responses 输入；原生输出项按原顺序回放。

    """
    instructions_parts: list[str] = []
    input_items: list[dict[str, Any]] = []
    custom_ids: set[str] = set()

    for message in messages:
        role = str(message.get("role") or "")
        content = message.get("content", "")
        if role == "system":
            if isinstance(content, str) and content:
                instructions_parts.append(content)
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get("type") == "text":
                        text = part.get("text")
                        if text:
                            instructions_parts.append(str(text))
            continue

        if role == "tool":
            if isinstance(content, str):
                output: Any = content
            elif isinstance(content, list):
                # 多模态工具结果（含图片块）转为结构化 parts，不做 JSON 退化
                parts: list[dict[str, Any]] = []
                for part in content:
                    if not isinstance(part, dict):
                        continue
                    ptype = part.get("type")
                    if ptype == "text":
                        parts.append({"type": "input_text", "text": str(part.get("text", ""))})
                    elif ptype == "image_url":
                        url = part.get("image_url")
                        url = url.get("url") if isinstance(url, dict) else url
                        if isinstance(url, str) and url:
                            parts.append({"type": "input_image", "image_url": url})
                    else:
                        parts.append({"type": "input_text", "text": json.dumps(
                            part, ensure_ascii=False)})
                output = parts
            else:
                output = json.dumps(content, ensure_ascii=False)
            call_id = message.get("tool_call_id") or ""
            input_items.append({
                "type": "custom_tool_call_output" if call_id in custom_ids else "function_call_output",
                "call_id": call_id,
                "output": output,
            })
            continue

        if role == "assistant":
            custom_ids.clear()
        if role == "assistant" and isinstance(message.get("responses_output"), list):
            custom_ids.update(
                item["call_id"] for item in message["responses_output"]
                if isinstance(item, dict) and item.get("type") == "custom_tool_call" and item.get("call_id")
            )
            output = message["responses_output"]
            input_items.extend(output)
            # 兼容只在增量中发送正文、终稿只含检索回执的端点。保留函数与结果的紧邻关系。
            if (content and isinstance(content, str) and any(item.get("type") in BUILTIN_ITEMS for item in output)
                    and not any(item.get("type") == "message" or item.get("type") in TOOL_ITEM_TYPES for item in output)):
                input_items.append({"role": "assistant", "content": content})
            continue

        if role == "assistant" and message.get("tool_calls"):
            # 文本块先于 function_call 回放（端点原生输出序）：function_call_output
            # 必须紧邻其 function_call 之后，中间夹文本块会被端点判为缺失响应
            if content:
                input_items.append({
                    "type": "message",
                    "role": "assistant",
                    "content": (
                        [{"type": "output_text", "text": content}]
                        if isinstance(content, str)
                        else _convert_content_parts(content, role)
                    ),
                })
            for tool_call in message.get("tool_calls") or []:
                if not isinstance(tool_call, dict):
                    continue
                function = tool_call.get("function") or {}
                input_items.append({
                    "type": "function_call",
                    "id": tool_call.get("id") or "",
                    "call_id": tool_call.get("id") or "",
                    "name": function.get("name") or "",
                    "arguments": function.get("arguments") or "",
                })
            continue

        if role not in {"user", "assistant"}:
            # 未知 role（developer/空值等脏数据）降级为 user 保留内容，
            # 静默丢弃会让模型丢失上下文且无任何痕迹
            log(f"responses 转换: 未知 role {role!r} 降级为 user", "WARNING", tag="模型")
            role = "user"
        if isinstance(content, str):
            input_items.append({
                "role": role,
                "content": content,
            })
        else:
            input_items.append({
                "type": "message",
                "role": role,
                "content": _convert_content_parts(content, role),
            })

    instructions = "\n\n".join(part for part in instructions_parts if part)
    # 单条 user 文本可折叠为裸 string；assistant 折叠会被按 user 处理，role 语义改变
    if (
        len(input_items) == 1
        and input_items[0].get("role") == "user"
        and isinstance(input_items[0].get("content"), str)
    ):
        return instructions, str(input_items[0]["content"])
    return instructions, input_items


def convert_chat_tools(tools: Optional[list[Any]]) -> Optional[list[dict[str, Any]]]:
    """将 Chat Completions tools 转为 Responses function tools。"""
    if not tools:
        return None
    converted: list[dict[str, Any]] = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        if tool.get("type") == "function" and isinstance(tool.get("function"), dict):
            function = tool["function"]
            # 保留 strict 等扩展字段， Responses 端点原样透传
            converted.append({
                **function,
                "type": "function",
                "name": function.get("name") or "",
                "description": function.get("description") or "",
                "parameters": function.get("parameters") or {"type": "object", "properties": {}},
            })
        else:
            converted.append(tool)
    return converted


class ResponsesClient:
    """面向单个 LLMClientConfig 的 Responses 调用封装。"""

    def __init__(
        self,
        *,
        model: str,
        api_type: str,
        api_base: str = "",
        api_key: str = "",
        timeout: float = 120.0,
        request_params: Optional[dict[str, Any]] = None,
        extra_body: Optional[dict[str, Any]] = None,
        extra_headers: Optional[dict[str, str]] = None,
        http_client: ModelHTTPClient | None = None,
        http_handler: Any = None,
    ) -> None:
        self.model = model
        self.api_type = api_type
        self.api_base = api_base
        self.api_key = api_key
        self.timeout = timeout
        self.request_params = dict(request_params or {})
        self.extra_body = dict(extra_body or {})
        self.extra_headers = dict(extra_headers or {})
        self.http_client = http_client
        self.http_handler = http_handler
        self.route = resolve_responses_route(api_type=api_type)

    def ensure_create_supported(self, tools: Optional[list[Any]] = None) -> ResponsesRoute:
        if self.route.transport == TransportMode.UNSUPPORTED:
            raise ResponsesCapabilityError(
                f"当前 provider ({self.api_type}) 不支持 Responses API"
            )
        require_operation(self.route, "create")
        validate_tools_for_route(self.route, tools)
        return self.route

    def _base_kwargs(self) -> Dict[str, Any]:
        kwargs: Dict[str, Any] = {
            "model": self.model,
            "timeout": self.timeout,
        }
        if self.api_type != "openai":
            kwargs["custom_llm_provider"] = CATALOG[self.api_type].chat_prefix
        if self.api_base:
            kwargs["api_base"] = self.api_base
        if self.api_key:
            kwargs["api_key"] = self.api_key
        if self.http_handler is not None:
            kwargs["client"] = self.http_handler
        if self.route.force_chat_completions_api:
            kwargs["use_chat_completions_api"] = True
        kwargs.update(self.request_params)
        if self.extra_body:
            kwargs["extra_body"] = dict(self.extra_body)
        if self.extra_headers:
            kwargs["extra_headers"] = dict(self.extra_headers)
        # custom_llm_provider=None 时删掉，避免 litellm 误判
        if kwargs.get("custom_llm_provider") is None:
            kwargs.pop("custom_llm_provider", None)
        return kwargs

    async def create(
        self,
        *,
        input: Union[str, list[dict[str, Any]]],
        instructions: str = "",
        tools: Optional[list[dict[str, Any]]] = None,
        tool_choice: Optional[Any] = None,
        previous_response_id: str = "",
        temperature: Optional[float] = None,
        top_p: Optional[float] = None,
        max_output_tokens: Optional[int] = None,
        metadata: Optional[dict[str, Any]] = None,
        store: Optional[bool] = None,
        extra: Optional[dict[str, Any]] = None,
        request_observer: RequestObservation | None = None,
    ) -> ResponseResult:
        self.ensure_create_supported(tools)
        if previous_response_id:
            require_operation(self.route, "previous_response_id")
        kwargs = self._base_kwargs()
        kwargs["input"] = input
        if instructions:
            kwargs["instructions"] = instructions
        if tools is not None:
            kwargs["tools"] = tools
        if tool_choice is not None:
            kwargs["tool_choice"] = tool_choice
        if previous_response_id:
            kwargs["previous_response_id"] = previous_response_id
        if temperature is not None:
            kwargs["temperature"] = temperature
        if top_p is not None:
            kwargs["top_p"] = top_p
        if max_output_tokens is not None:
            kwargs["max_output_tokens"] = max_output_tokens
        if metadata is not None:
            kwargs["metadata"] = metadata
        if store is not None:
            kwargs["store"] = store
        if extra:
            kwargs.update(extra)
        debug(
            f"Responses create: model={self.model}, transport={self.route.transport.value}",
            tag="模型",
        )
        if request_observer is not None:
            if request_observer.speed:
                request_observer.speed.apply(kwargs)
            await request_observer.record(kwargs, ChatProtocol.RESPONSES, self.api_type, transport=self.route.transport)
        async with model_request(self.http_client, CATALOG[self.api_type].responses, kwargs):
            resp = await litellm.aresponses(**kwargs)
        if request_observer and request_observer.speed:
            request_observer.speed.observe(resp)
        return parse_responses_payload(resp, transport=self.route.transport.value)

    async def stream(
        self,
        *,
        input: Union[str, list[dict[str, Any]]],
        instructions: str = "",
        tools: Optional[list[dict[str, Any]]] = None,
        tool_choice: Optional[Any] = None,
        previous_response_id: str = "",
        temperature: Optional[float] = None,
        top_p: Optional[float] = None,
        max_output_tokens: Optional[int] = None,
        metadata: Optional[dict[str, Any]] = None,
        store: Optional[bool] = None,
        extra: Optional[dict[str, Any]] = None,
        request_observer: RequestObservation | None = None,
    ) -> AsyncGenerator[ResponseStreamEvent, None]:
        self.ensure_create_supported(tools)
        require_operation(self.route, "stream")
        if previous_response_id:
            require_operation(self.route, "previous_response_id")
        kwargs = self._base_kwargs()
        kwargs.update({
            "input": input,
            "stream": True,
        })
        if instructions:
            kwargs["instructions"] = instructions
        if tools is not None:
            kwargs["tools"] = tools
        if tool_choice is not None:
            kwargs["tool_choice"] = tool_choice
        if previous_response_id:
            kwargs["previous_response_id"] = previous_response_id
        if temperature is not None:
            kwargs["temperature"] = temperature
        if top_p is not None:
            kwargs["top_p"] = top_p
        if max_output_tokens is not None:
            kwargs["max_output_tokens"] = max_output_tokens
        if metadata is not None:
            kwargs["metadata"] = metadata
        if store is not None:
            kwargs["store"] = store
        if extra:
            kwargs.update(extra)

        if request_observer is not None:
            if request_observer.speed:
                request_observer.speed.apply(kwargs)
            await request_observer.record(kwargs, ChatProtocol.RESPONSES, self.api_type, transport=self.route.transport)
        async with model_request(self.http_client, CATALOG[self.api_type].responses, kwargs):
            stream = await litellm.aresponses(**kwargs)
        if not isinstance(stream, AsyncIterable):
            raise TypeError("Responses 流式调用未返回异步流")
        saw_terminal = False
        try:
            report = _ReportedUsage.attach(stream) if self.route.transport == TransportMode.NATIVE else None
            async for event in network_stream(self.http_client, aiter(stream)):
                normalized = normalize_stream_event(event)
                if report and report.missing and normalized.is_terminal:
                    body = normalized.data.get("response")
                    if isinstance(body, dict) and body.get("usage") is not None:
                        normalized.data = {**normalized.data, "response": {**body, "usage": None}}
                if request_observer and request_observer.speed and normalized.type == "response.completed":
                    request_observer.speed.observe(normalized.data.get("response") or normalized.data)
                if normalized.is_terminal:
                    saw_terminal = True
                yield normalized
        finally:
            close_fn = getattr(stream, "aclose", None)
            if close_fn:
                await close_fn()
        if not saw_terminal:
            raise RuntimeError("Responses 流在缺少终态事件时结束")

    async def get(self, response_id: str) -> ResponseResult:
        require_operation(self.route, "retrieve")
        kwargs = self._base_kwargs()
        kwargs.pop("model", None)
        with model_network(self.http_client):
            resp = await litellm.aget_responses(response_id=response_id, **kwargs)
        return parse_responses_payload(resp, transport=self.route.transport.value)

    async def delete(self, response_id: str) -> dict[str, Any]:
        require_operation(self.route, "delete")
        kwargs = self._base_kwargs()
        kwargs.pop("model", None)
        with model_network(self.http_client):
            resp = await litellm.adelete_responses(response_id=response_id, **kwargs)
        return _as_dict(resp)

    async def cancel(self, response_id: str) -> ResponseResult:
        require_operation(self.route, "cancel")
        kwargs = self._base_kwargs()
        kwargs.pop("model", None)
        with model_network(self.http_client):
            resp = await litellm.acancel_responses(response_id=response_id, **kwargs)
        return parse_responses_payload(resp, transport=self.route.transport.value)

    async def compact(
        self,
        *,
        input: Union[str, list[dict[str, Any]]],
        instructions: str = "",
        previous_response_id: str = "",
        extra: Optional[dict[str, Any]] = None,
    ) -> ResponseResult:
        require_operation(self.route, "compact")
        kwargs = self._base_kwargs()
        kwargs["input"] = input
        if instructions:
            kwargs["instructions"] = instructions
        if previous_response_id:
            kwargs["previous_response_id"] = previous_response_id
        if extra:
            kwargs.update(extra)
        with model_network(self.http_client):
            resp = await litellm.acompact_responses(**kwargs)
        return parse_responses_payload(resp, transport=self.route.transport.value)
