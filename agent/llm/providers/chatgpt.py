"""ChatGPT 套餐的官方 Responses 流式传输。

模型看到 AnelfAgent 的对话、图片和工具，按需附加联网搜索、推理和输出选项。
Token 只增加工具命名空间和显式选用的能力。保留原输入顺序和缓存键，不保存服务端会话。
"""

from __future__ import annotations

import re
from collections.abc import AsyncGenerator
from typing import TYPE_CHECKING, Any

import httpx

from agent.llm.protocol import ChatProtocol, TransportMode
from agent.llm.reasoning import endpoint_key, normalize_effort, standard_thinking
from agent.llm.responses.client import parse_responses_payload
from agent.llm.retry import retry_after_headers
from agent.llm.types import ChatStreamDelta

from . import ProviderError
from .openai_oauth import RESOURCE, OpenAISession
from .openai_speed import remember_rejection, save_catalog
from .response_events import response_events

if TYPE_CHECKING:
    from agent.llm.llm_client import LLMClient
    from agent.llm.request_observation import RequestObservation

_QUOTA = "subscription_sharing_usage_limit_exceeded"
_NAMESPACE = "anelf"


def _model(entry: dict[str, Any]) -> dict[str, Any]:
    slug = entry["slug"]
    levels = entry.get("supported_reasoning_levels") or entry.get("supported_reasoning_efforts") or []
    efforts = tuple(normalize_effort(x.get("effort") if isinstance(x, dict) else x) for x in levels)
    thinking = standard_thinking(efforts)
    context = entry.get("context_window")
    return {
        "id": slug,
        "display_name": entry.get("display_name") or slug,
        "owned_by": "OpenAI",
        "created": None,
        "settings": {
            "model": slug,
            "model_types": ["chat"],
            "chat_protocol": "responses",
            "supports_vision": "image" in (entry.get("input_modalities") or []) or entry.get("supports_vision") is True,
            "supports_tools": entry.get("supports_tools") is not False,
            "context_window": context if type(context) is int and context > 0 else 0,
            "supports_reasoning": bool(thinking or entry.get("supports_reasoning_summaries")),
            "thinking": thinking,
        },
    }


def _tools(request: dict[str, Any], raw: list[dict], choice: Any, search: bool) -> None:
    # 强制具体函数时只暴露该函数。保留 required 语义，避免限定名与裸名混用。
    functions = []
    for tool in raw:
        if tool.get("type") not in ("function", "custom"):
            raise ProviderError("此账号接口不支持该工具类型", fallback=False)
        if tool["type"] == "function":
            tool = {"strict": False, **tool}
        functions.append(tool)
    if isinstance(choice, dict):
        functions = [f for f in functions if f["name"] == choice.get("name")]
        if not functions:
            raise ProviderError("未找到指定工具", fallback=False)
        choice, search = "required", False
    tools = []
    if functions:
        tools.append({"type": "namespace", "name": _NAMESPACE, "description": "AnelfAgent tools", "tools": functions})
    if search and choice not in ("required", "none"):
        tools.append({"type": "web_search"})
    if tools:
        request["tools"] = tools
        if choice in ("auto", "required", "none"):
            request["tool_choice"] = choice


def request_body(
    client: LLMClient, messages: list[dict], options: dict | None, tools: list[dict] | None, tool_choice: Any
) -> dict[str, Any]:
    """复用已有消息、思考档位和工具协议投影，仅允许套餐支持的字段上行。"""
    cfg = client.config
    builtins = cfg.normalized_builtin_tools()
    if any(t["type"] != "web_search" for t in builtins):
        raise ProviderError("套餐仅支持内置联网搜索，其他工具请通过本地工具接入", fallback=False)
    base = client._build_responses_kwargs(messages, options, tools, tool_choice)
    items = base["input"]
    if isinstance(items, str):
        items = [{"role": "user", "content": items}]
    # 来自其他协议的 call_id 不是 Responses item ID，不能用作 id。
    inputs = []
    for item in items:
        if item.get("type") == "function_call" and not item.get("namespace"):
            item = {**item, "namespace": _NAMESPACE}
            if item.get("id") == item.get("call_id"):
                item.pop("id", None)
        inputs.append(item)
    body: dict[str, Any] = {"model": cfg.model, "input": inputs, "stream": True, "store": False}
    if base.get("instructions"):
        body["instructions"] = base["instructions"]
    extra = base.get("extra", {})
    if extra.get("prompt_cache_key"):
        body["prompt_cache_key"] = extra["prompt_cache_key"]
    reasoning = dict(extra.get("reasoning") or {})
    if cfg.supports_reasoning:
        if cfg.extra_body.get("summary") == "auto":
            reasoning["summary"] = "auto"
        body["include"] = ["reasoning.encrypted_content"]
    if reasoning:
        body["reasoning"] = reasoning
    text: dict[str, Any] = {}
    verbosity = cfg.extra_body.get("verbosity")
    if verbosity in ("low", "medium", "high"):
        text["verbosity"] = verbosity
    fmt = (options or {}).get("response_format")
    if isinstance(fmt, dict) and fmt.get("type") in ("json_schema", "json_object"):
        text["format"] = {**fmt.get("json_schema", {}), "type": fmt["type"]}
    if text:
        body["text"] = text
    raw = [t for t in (base.get("tools") or []) if t["type"] != "web_search"]
    _tools(body, raw, base.get("tool_choice"), bool(builtins and tools))
    return body


def _safe(value: Any) -> str:
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.\[\]-]{1,120}", value) else ""


class ChatGPT(OpenAISession):
    async def _failure(self, response: httpx.Response, data: dict[str, Any], started: bool = False) -> None:
        error = data.get("error") or data
        code = _safe(error.get("code")) if isinstance(error, dict) else ""
        param = _safe(error.get("param")) if isinstance(error, dict) else ""
        status = response.status_code
        rid = _safe(response.headers.get("x-request-id"))
        denied = status in (401, 403) or code in {
            "subscription_sharing_invalid_user", "subscription_sharing_route_not_supported",
            "subscription_sharing_user_not_eligible", "chatpass_v2_scope_not_authorized",
            "chatpass_v2_invalid_authorization_context",
        }
        fallback = False
        category = ""
        hint = "ChatGPT 请求失败"
        if denied:
            category = "auth"
            hint = "请检查账号、工作区授权与服务可用性"
        elif code == "subscription_sharing_unsupported_capability":
            category = "param_error"
            hint = "当前套餐不支持此模型或参数，请检查能力设置"
        elif code in {_QUOTA, "rate_limit_exceeded"} or status == 429:
            category = "quota" if code == _QUOTA else "rate_limit"
            delay = retry_after_headers(response.headers)
            await self.pause(delay if code == _QUOTA else delay or 60)
            hint = "会员或应用额度受限，请查看 ChatGPT 用量" if code == _QUOTA else "请求过于频繁，稍后重试"
            fallback = not started
        elif status >= 500 or code in {
            "server_error",
            "subscription_sharing_usage_unavailable",
            "subscription_sharing_user_unavailable",
        }:
            delay = retry_after_headers(response.headers) or 30
            await self.pause(delay)
            hint = "服务暂不可用，已暂停请求"
            fallback = not started
        elif status == 408 or code in {"insufficient_quota", "context_length_exceeded"}:
            category = "context_overflow" if code == "context_length_exceeded" else ""
            fallback = not started
        detail = " ".join(x for x in (f"HTTP {status}", code, param, rid) if x)
        raise ProviderError(f"{hint} ({detail})", fallback=fallback, code=code, status=status,
                            category=category, param=param)

    async def _check(self, response: httpx.Response) -> None:
        if response.is_success:
            return
        await response.aread()
        try:
            data = response.json()
        except ValueError:
            data = {}
        await self._failure(response, data if isinstance(data, dict) else {})

    async def catalog(self) -> list[dict[str, Any]]:
        token = await self.token(catalog=True)
        async with self.http() as http:
            reply = await http.get(RESOURCE + "/models", headers={"Authorization": f"Bearer {token}"})
            await self._check(reply)
            models = reply.json().get("models")
        if not isinstance(models, list):
            raise ProviderError("账号没有返回有效的模型目录")
        visible = [
            m
            for m in models
            if isinstance(m, dict) and m.get("visibility") == "list" and isinstance(m.get("slug"), str) and m["slug"]
        ]
        await save_catalog(self.vault, token, visible)
        return [_model(m) for m in visible]

    async def stream(
        self,
        client: LLMClient,
        messages: list[dict],
        *,
        options: dict | None = None,
        tools: list[dict] | None = None,
        tool_choice: Any = None,
        request_observer: RequestObservation | None = None,
    ) -> AsyncGenerator[ChatStreamDelta, None]:
        started = text = summary = False
        cfg = client.config
        origin = endpoint_key(cfg, ChatProtocol.RESPONSES)
        body = request_body(client, messages, options, tools, tool_choice)
        token = ""
        try:
            token = await self.token()
            if request_observer:
                if request_observer.speed:
                    request_observer.speed.apply(body)
                await request_observer.record(
                    body, ChatProtocol.RESPONSES, cfg.api_type, transport=TransportMode.NATIVE
                )
            if not cfg.active or cfg.connection_id != self.vault.key:
                raise ProviderError("账号已停用或切换", fallback=False)
            async with (
                self.http(cfg.timeout) as http,
                http.stream(
                    "POST",
                    RESOURCE + "/responses",
                    json=body,
                    headers={"Authorization": f"Bearer {token}", "Accept": "text/event-stream", "Cache-Control": "no-store"},
                ) as response,
            ):
                await self._check(response)
                async for obj in response_events(response):
                    kind = obj["type"]
                    payload = obj.get("response") or obj
                    if kind in (
                        "response.failed",
                        "response.error",
                        "error",
                        "response.cancelled",
                        "response.incomplete",
                    ):
                        await self._failure(response, payload, started)
                    if kind.startswith("response.web_search_call.") or (
                        kind in ("response.output_text.delta", "response.reasoning_summary_text.delta")
                        and obj.get("delta")
                    ):
                        started = True
                        if request_observer:
                            request_observer.replay_blocked = True
                            if request_observer.speed:
                                request_observer.speed.started = True
                    if kind == "response.output_text.delta" and obj.get("delta"):
                        text = True
                        yield ChatStreamDelta(content=obj["delta"])
                    elif kind == "response.reasoning_summary_text.delta" and obj.get("delta"):
                        summary = True
                        yield ChatStreamDelta(reasoning_content=obj["delta"])
                    elif kind == "response.completed":
                        if payload.get("error") or payload.get("status", "completed") != "completed":
                            await self._failure(response, payload, started)
                        # 创建事件可能只回显请求等级，完成时才确定实际使用的服务等级。
                        if request_observer and request_observer.speed:
                            request_observer.speed.observe(payload)
                        # 只在终态发布本地工具，不对残缺或取消的流执行任何函数。
                        result = parse_responses_payload(payload).to_chat_result()
                        yield ChatStreamDelta(
                            content="" if text else result.content,
                            reasoning_content="" if summary else result.reasoning_content,
                            tool_calls=result.tool_calls,
                            finish_reason=result.finish_reason,
                            usage=result.usage,
                            responses_output=result.responses_output,
                            reasoning_origin=origin,
                        )
                        return
            raise ProviderError("回复在完成前中断", fallback=not started)
        except ProviderError as exc:
            speed = request_observer.speed if request_observer else None
            if (token and not started and speed and not speed.downgraded
                    and speed.adapter.rejects(exc) and speed.adapter.parameter in body):
                await remember_rejection(self.vault, token, body["model"], speed.choice.level)
            raise
        except (httpx.HTTPError, OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
            raise ProviderError(f"会员连接失败 ({type(exc).__name__})", fallback=not started) from None
