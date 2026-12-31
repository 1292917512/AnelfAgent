"""原生及显式 JSON 模式的格式协商，仅在索引工作进程内使用。

模型看到什么：由当前图谱类型生成的严格 JSON Schema，拒绝 strict 时保留普通 Schema。
token 影响：只反馈缺陷字段，避免重复发送无效回答和整个校验堆栈，复用 SDK 原有纠错次数。
缓存影响：按模型、端点和 API 版本隔离，不接触主思维前缀。
"""

from __future__ import annotations

import re
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass
from functools import cache, lru_cache, wraps
from typing import Any

from pydantic import ValidationError
from tenacity import AsyncRetrying, retry_if_exception, stop_after_attempt, stop_after_delay

from .errors import FilteredOutputError, OutputLimitError, StructuredOutputError, validation_summary
from .graph_validation import extraction_graph_model


@cache
def _schema(strict: bool) -> dict[str, Any]:
    """由 LiteLLM 展开必填字段、可空值和嵌套对象约束，不维护另一套图谱定义。"""
    from litellm.llms.base_llm.base_utils import type_to_response_format_param

    if not strict:
        graph = extraction_graph_model()
        return {"name": graph.__name__, "schema": graph.model_json_schema()}
    output = type_to_response_format_param(extraction_graph_model())
    if not output:
        raise RuntimeError("无法生成图谱 JSON Schema")
    definition: dict[str, Any] = output["json_schema"]
    # SDK 节点名有本地默认值，严格模式只接受显式字段。
    for model in definition["schema"].get("$defs", {}).values():
        for field in model.get("properties", {}).values():
            field.pop("default", None)
    return definition


_FORMAT_FIELDS = frozenset({"text.format", "text.format.type", "response_format", "response_format.type"})
_FORMAT = r"\b(?:(?:text\.format|response_format)(?:\.type)?|json_object)\b"
_UNSUPPORTED = r"\b(?:unsupported|not supported|does not support|isn't supported|not permitted)\b"
_SEPARATOR = r"""[\s:='"`]*"""
_FORMAT_REJECTION = re.compile(
    rf"{_FORMAT}{_SEPARATOR}(?:is )?{_UNSUPPORTED}"
    rf"|{_UNSUPPORTED}(?: (?:parameter|type|value|format))?{_SEPARATOR}{_FORMAT}"
)


_STRICT_FIELDS = frozenset({"strict", "text.format.strict", "response_format.json_schema.strict", "json_schema.strict"})
_STRICT = r"\b(?:(?:text\.format|(?:response_format\.)?json_schema)\.)?strict\b"
_STRICT_REJECTION = re.compile(
    rf"{_STRICT}{_SEPARATOR}(?:mode )?(?:is )?{_UNSUPPORTED}"
    rf"|{_UNSUPPORTED}(?: (?:parameter|field|value))?{_SEPARATOR}{_STRICT}"
)


def rejects_format(error: Exception, *, strict: bool = False) -> bool:
    """只识别明确拒绝的格式参数，鉴权、思考档位或 Schema 定义错误不得触发协议变化。"""
    if getattr(error, "status_code", None) not in (400, 422):
        return False
    body, response = getattr(error, "body", None), getattr(error, "response", None)
    if not isinstance(body, dict) and response is not None and getattr(response, "is_stream_consumed", False):
        with suppress(ValueError):
            body = response.json()
    if isinstance(body, dict):
        body = body.get("error", body)
    details = body if isinstance(body, dict) else {}
    param = details.get("param") or getattr(error, "param", None)
    message = str(details.get("message") or getattr(error, "message", "")).lower()
    if param:
        if not isinstance(param, str) or param not in (_STRICT_FIELDS if strict else _FORMAT_FIELDS):
            return False
        return (details.get("code") in ("unsupported_parameter", "unsupported_value")
                or bool(re.search(_UNSUPPORTED, message)))
    return bool((_STRICT_REJECTION if strict else _FORMAT_REJECTION).search(message))


@dataclass(slots=True)
class GraphFormat:
    """仅记住同一路由明确拒绝的能力。消息、校验错误和模型回答不跨请求共享。"""

    strict: bool = True

    def schema(self) -> dict[str, Any]:
        return deepcopy(_schema(self.strict))


@lru_cache(maxsize=32)
def graph_format(model: str, endpoint: str | None, api_version: str | None) -> GraphFormat:
    return GraphFormat()


def stopped_output(response: Any) -> OutputLimitError | FilteredOutputError | None:
    """结束原因优先于 JSON 解析，部分内容也不能当作完整图。"""
    choices = getattr(response, "choices", None)
    reason = getattr(choices[0], "finish_reason", None) if choices else getattr(response, "stop_reason", None)
    if reason in ("length", "max_tokens"):
        return OutputLimitError()
    message = getattr(choices[0], "message", None) if choices else None
    if reason in ("content_filter", "refusal") or getattr(message, "refusal", None):
        return FilteredOutputError()
    return None


def bind_instructor(adapter: Any) -> None:
    """只约束当前工作进程中图谱请求的 Instructor 重试，不改变 SDK 共享实例的其他任务。"""
    from instructor.core.client import AsyncInstructor

    client: Any = getattr(adapter, "aclient", None)
    if not isinstance(client, AsyncInstructor) or getattr(adapter, "_anelf_graph", False):
        return
    create = client.create_fn
    policy = None
    if getattr(adapter, "instructor_mode", "") == "json_schema_mode":
        policy = graph_format(adapter.model, getattr(adapter, "endpoint", None), getattr(adapter, "api_version", None))

    @wraps(create)
    async def request(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("response_model") is not extraction_graph_model():
            return await create(*args, **kwargs)
        return await _GraphRequest(policy).run(create, args, kwargs)

    client.create_fn = request
    adapter._anelf_graph = True


@dataclass(slots=True)
class _GraphRequest:
    """同一请求内处理格式协商和纠错，只有已确认的路由能力可跨请求复用。"""

    policy: GraphFormat | None
    original_length: int | None = None
    sent_strict: bool = False
    tool_name: str = ""
    invalid_tool: bool = False
    feedback: str = ""
    stopped: OutputLimitError | FilteredOutputError | None = None

    def prepare(self, *args: Any, **kwargs: Any) -> None:
        fmt = kwargs.get("response_format")
        if self.policy and isinstance(fmt, dict) and fmt.get("type") == "json_schema":
            self.sent_strict = self.policy.strict
            fmt["json_schema"] = self.policy.schema()
        tools = kwargs.get("tools")
        if tools and len(tools) == 1 and isinstance(tools[0], dict):
            self.tool_name = tools[0].get("function", {}).get("name", "")
        messages = kwargs.get("messages")
        if isinstance(messages, list):
            if self.original_length is None:
                self.original_length = len(messages)
            elif self.feedback:
                # 只重发原请求和字段提示。SDK 追加的失败回答及堆栈不进入下一次请求。
                messages[self.original_length:] = [{"role": "user", "content": self.feedback}]
        self.feedback = ""
        self.invalid_tool = False

    def observe(self, response: Any) -> None:
        self.stopped = stopped_output(response)
        choices = getattr(response, "choices", None)
        if self.tool_name and choices and not self.stopped:
            calls = getattr(choices[0].message, "tool_calls", None) or []
            if len(calls) != 1 or getattr(calls[0].function, "name", None) != self.tool_name:
                self.invalid_tool = True
                self.feedback = f"Return exactly one {self.tool_name} tool call."

    def invalid(self, error: Exception) -> None:
        if not self.invalid_tool:
            issues = validation_summary(error) if isinstance(error, ValidationError) else "json_invalid"
            self.feedback = f"Regenerate the graph. Correct these JSON validation errors: {issues}."

    def correct(self, error: BaseException) -> bool:
        if self.stopped or not isinstance(error, Exception):
            return False
        if self.policy and self.sent_strict and rejects_format(error, strict=True):
            self.policy.strict = False
            return True
        return bool(self.feedback)

    async def run(self, create: Any, args: tuple[Any, ...], options: dict[str, Any]) -> Any:
        from instructor.core.hooks import Hooks

        hooks = Hooks()
        hooks.on("completion:response", self.observe)
        hooks.on("parse:error", self.invalid)
        hooks.on("completion:kwargs", self.prepare)
        options["hooks"] = options["hooks"] + hooks if options.get("hooks") else hooks
        stop = stop_after_attempt(2)
        timeout = options.get("timeout")
        options["max_retries"] = AsyncRetrying(stop=stop | stop_after_delay(timeout) if timeout else stop,
                                              retry=retry_if_exception(self.correct))
        try:
            result = await create(*args, **options)
        except Exception:
            if self.stopped:
                raise self.stopped from None
            if self.invalid_tool:
                raise StructuredOutputError("未按要求返回唯一的图谱工具调用，请检查输出模式") from None
            raise
        if self.stopped:
            raise self.stopped
        return result
