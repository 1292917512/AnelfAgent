"""Cognee 原生 JSON 请求的格式协商，仅在 SDK 工作进程内使用。

模型看到什么：端点明确拒绝输出格式时由 Cognee 在提示词中提供完整 JSON Schema。
token 影响：首次拒绝会多一次请求，同一工作进程内复用已确认的限制，不重复添加提示词。
缓存影响：按端点、模型和 API 版本隔离，不修改主对话前缀或已保存的模型配置。
"""

from __future__ import annotations

import re
from contextlib import suppress
from typing import Any, ClassVar

from cognee.infrastructure.llm.structured_output_framework.litellm_native.native_adapter import NativeLiteLLMAdapter
from litellm.exceptions import BadRequestError, UnprocessableEntityError
from pydantic import BaseModel

_FORMAT_FIELDS = frozenset({"text.format", "text.format.type", "response_format", "response_format.type"})
_FORMAT = r"\b(?:(?:text\.format|response_format)(?:\.type)?|json_object)\b"
_UNSUPPORTED = r"\b(?:unsupported|not supported|does not support|isn't supported|not permitted)\b"
_SEPARATOR = r"""[\s:='"`]*"""
_FORMAT_REJECTION = re.compile(
    rf"{_FORMAT}{_SEPARATOR}(?:is )?{_UNSUPPORTED}"
    rf"|{_UNSUPPORTED}(?: (?:parameter|type|value|format))?{_SEPARATOR}{_FORMAT}"
)


def _rejects_format(error: BadRequestError | UnprocessableEntityError) -> bool:
    """仅识别格式能力错误，避免对鉴权、思考参数、内容或 Schema 错误重发请求。"""
    if error.status_code not in (400, 422):
        return False
    body = error.body
    # LiteLLM 的 422 异常可能只在 HTTP 响应中保留结构化错误。
    if not isinstance(body, dict) and error.response.is_stream_consumed:
        with suppress(ValueError):
            body = error.response.json()
    if isinstance(body, dict):
        body = body.get("error", body)
    details = body if isinstance(body, dict) else {}
    param = details.get("param") or error.param
    message = str(details.get("message") or error.message).lower()
    if param:
        if not isinstance(param, str) or param not in _FORMAT_FIELDS:
            return False
        return (details.get("code") in ("unsupported_parameter", "unsupported_value")
                or bool(re.search(_UNSUPPORTED, message)))
    return bool(_FORMAT_REJECTION.search(message))


class NativeOutputAdapter(NativeLiteLLMAdapter):
    """扩展原生适配器的格式协商。纯文本、显式 Instructor 模式及主对话不经过此路径。"""

    # SDK 每次调用都新建实例，能力只在当前独立工作进程内共享。
    _prompt_only: ClassVar[set[tuple[str, str, str]]] = set()

    async def _acreate_structured(
        self, text_input: str, system_prompt: str, response_model: type[BaseModel], **options: Any,
    ) -> BaseModel:
        route = (options["endpoint"] or "", options["model"], options["api_version"] or "")
        if route not in self._prompt_only:
            try:
                return await super()._acreate_structured(text_input, system_prompt, response_model, **options)
            except (BadRequestError, UnprocessableEntityError) as error:
                if not _rejects_format(error):
                    raise
                self._prompt_only.add(route)
        # 从 SDK 的提示词路径重新进入，确保即使首个请求使用原生 Schema 也不会丢失字段约束。
        options["additional_drop_params"] = [*options.get("additional_drop_params", ()), "response_format"]
        return await self._acreate_json_fallback(text_input, system_prompt, response_model, **options)
