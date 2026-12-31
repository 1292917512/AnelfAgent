"""Cognee 原生 JSON 请求的格式协商，仅在 SDK 工作进程内使用。

模型看到什么：图谱使用统一字段契约，纠错只反馈错误路径与类型。其他结构保留 SDK 提示词。
token 影响：每个图块最多两次生成，省去重复的完整 Schema、失败原文和无效重试。
缓存影响：按端点、模型和 API 版本隔离，不修改主对话前缀或已保存的模型配置。
"""

from __future__ import annotations

from typing import Any, ClassVar

import litellm
from cognee.infrastructure.llm.structured_output_framework.litellm_native.native_adapter import (
    NativeLiteLLMAdapter,
    _attach_raw_response,
    _strip_json_fence,
    _supports_native_schema,
)
from cognee.shared.rate_limiting import llm_rate_limiter_context_manager
from litellm.exceptions import BadRequestError, UnprocessableEntityError
from pydantic import BaseModel, ValidationError

from .errors import StructuredOutputError, validation_summary
from .graph_validation import extraction_graph_model
from .output_format import graph_format, rejects_format, stopped_output


class NativeOutputAdapter(NativeLiteLLMAdapter):
    """扩展原生适配器的格式协商。纯文本、显式 Instructor 模式及主对话不经过此路径。"""

    _prompt_only: ClassVar[set[tuple[str, str, str]]] = set()

    async def _graph_output(
        self, text_input: str, system_prompt: str, *, model: str, endpoint: str | None,
        api_version: str | None, **options: Any,
    ) -> BaseModel:
        """保留 SDK 的能力表、限流和用量回执。正常输出一次，校验失败只纠正一次。"""
        route = (endpoint or "", model, api_version or "")
        schema = graph_format(model, endpoint, api_version) if _supports_native_schema(model) else None
        messages = [{"role": "system", "content": system_prompt}, {"role": "user", "content": text_input}]

        async def generate() -> Any:
            fmt = None
            if route not in self._prompt_only:
                fmt = {"type": "json_schema", "json_schema": schema.schema()} if schema else {"type": "json_object"}
            async with llm_rate_limiter_context_manager():
                return await litellm.acompletion(
                    model=model, api_base=endpoint, api_version=api_version, response_format=fmt,
                    messages=messages, num_retries=0, **options,
                )

        for attempt in (1, 2):
            try:
                response = await generate()
            except (BadRequestError, UnprocessableEntityError) as error:
                if route in self._prompt_only:
                    raise
                if schema and schema.strict and rejects_format(error, strict=True):
                    schema.strict = False
                elif rejects_format(error):
                    self._prompt_only.add(route)
                else:
                    raise
                response = await generate()
            if stopped := stopped_output(response):
                raise stopped
            choice = response.choices[0] if response.choices else None
            content = choice.message.content if choice and choice.message else None
            try:
                result = extraction_graph_model().model_validate_json(_strip_json_fence(content or "{}"))
                return _attach_raw_response(result, response)
            except ValidationError as error:
                if attempt == 2:
                    raise StructuredOutputError.from_validation(error, attempt) from None
                feedback = validation_summary(error)
                messages.append({"role": "user", "content": f"Correct these JSON validation errors: {feedback}."})
        raise StructuredOutputError("模型未返回符合要求的结构化结果")

    async def _acreate_structured(
        self, text_input: str, system_prompt: str, response_model: type[BaseModel], **options: Any,
    ) -> BaseModel:
        if response_model is extraction_graph_model():
            return await self._graph_output(text_input, system_prompt, **options)
        route = (options["endpoint"] or "", options["model"], options["api_version"] or "")
        if route not in self._prompt_only:
            try:
                return await super()._acreate_structured(text_input, system_prompt, response_model, **options)
            except (BadRequestError, UnprocessableEntityError) as error:
                if not rejects_format(error):
                    raise
                self._prompt_only.add(route)
        # 从 SDK 的提示词路径重新进入，确保即使首个请求使用原生 Schema 也不会丢失字段约束。
        options["additional_drop_params"] = [*options.get("additional_drop_params", ()), "response_format"]
        return await self._acreate_json_fallback(text_input, system_prompt, response_model, **options)
