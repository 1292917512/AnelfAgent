"""模型管理 API 路由（供应商-模型层级）。"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated, Any, Dict, List, Literal, Optional

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import AfterValidator, BaseModel, Field, StringConstraints

from core.network import ProxyMode
from services import ModelService
from services.model import ModelRevisionConflict, ModelType, ProviderError, RoutingPolicy, Speed, model_settings

router = APIRouter(prefix="/models", tags=["models"])

_svc = ModelService()


def _validate_api_type(value: str) -> str:
    if value not in _svc.api_types():
        raise ValueError(f"不支持的 api_type: {value}")
    return value


ApiType = Annotated[str, AfterValidator(_validate_api_type)]
ReasoningEffort = model_settings.ReasoningEffort
VisionFormat = model_settings.VisionFormat
ChatProtocolValue = model_settings.ChatProtocolValue
RequestParams = model_settings.RequestParams
ExtraHeaders = model_settings.ExtraHeaders


def _normalize_model_params(req: BaseModel) -> Dict[str, Any]:
    return model_settings.normalize_model_params(req, create=isinstance(req, CreateModelReq))


# ── 供应商 ───────────────────────────────────────────────────────────


@router.get("/providers")
async def list_providers() -> List[Dict[str, Any]]:
    return _svc.list_providers()


class CreateProviderReq(BaseModel):
    id: str
    name: str = ""
    base_url: str = ""
    api_key: str = ""
    api_type: ApiType = "openai"
    proxy_mode: ProxyMode = "system"
    media_protocol: str = ""


@router.post("/providers")
async def create_provider(req: CreateProviderReq) -> Dict[str, Any]:
    try:
        ok = _svc.add_provider(
            req.id, name=req.name, base_url=req.base_url,
            api_key=req.api_key, api_type=req.api_type, proxy_mode=req.proxy_mode,
            media_protocol=req.media_protocol,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except OSError as exc:
        raise HTTPException(503, "模型配置保存失败，请重试") from exc
    if not ok:
        raise HTTPException(409, f"供应商 '{req.id}' 已存在")
    return {"status": "ok", "id": req.id}


class UpdateProviderReq(BaseModel):
    name: Optional[str] = None
    base_url: Optional[str] = None
    api_key: Optional[str] = None
    clear_api_key: Optional[bool] = None
    provider_enabled: Optional[bool] = None
    api_type: Optional[ApiType] = None
    proxy_mode: Optional[ProxyMode] = None
    media_protocol: Optional[str] = None


@router.put("/providers/{pid}")
async def update_provider(pid: str, req: UpdateProviderReq) -> Dict[str, str]:
    params = {k: v for k, v in req.model_dump().items() if v is not None}
    try:
        updated = _svc.update_provider(pid, **params)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except OSError as exc:
        raise HTTPException(503, "供应商配置保存失败，请重试") from exc
    if not updated:
        raise HTTPException(404, f"供应商 '{pid}' 不存在")
    return {"status": "ok"}


def _check_local(request: Request) -> None:
    """仅允许在运行应用的机器上发起浏览器登录，拒绝跨站网页调用。"""
    origin = request.headers.get("origin")
    if (request.client is None or request.client.host not in {"127.0.0.1", "::1"}
            or request.url.hostname not in {"localhost", "127.0.0.1", "::1"}
            or (origin and origin != f"{request.url.scheme}://{request.headers.get('host')}")
            or request.headers.get("sec-fetch-site") == "cross-site"):
        raise HTTPException(403, "请从本机打开 AnelfAgent 管理账号")


async def _account(request: Request, response: Response, pid: str, action: str) -> dict[str, Any]:
    _check_local(request)
    response.headers["Cache-Control"] = "no-store"
    try:
        return await _svc.account_action(pid, action)
    except (ProviderError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(502, "账号操作失败，请检查网络和本机凭据权限") from exc


@router.get("/providers/{pid}/account")
async def account_status(request: Request, response: Response, pid: str) -> dict[str, Any]:
    return await _account(request, response, pid, "status")


@router.post("/providers/{pid}/account/{action}")
async def manage_account(request: Request, response: Response, pid: str,
                         action: Literal["login", "cancel", "logout", "enable", "disable", "resume"]) -> dict[str, Any]:
    return await _account(request, response, pid, action)


@router.delete("/providers/{pid}")
async def remove_provider(pid: str, request: Request, response: Response) -> Dict[str, Any]:
    revoked = True
    if (_svc.get_provider(pid) or {}).get("account"):
        revoked = (await _account(request, response, pid, "logout"))["revoked"]
    try:
        removed = _svc.remove_provider(pid)
    except OSError as exc:
        raise HTTPException(503, "供应商配置保存失败，请重试") from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if not removed:
        raise HTTPException(404, f"供应商 '{pid}' 不存在")
    return {"status": "ok", **({"revoked": False} if not revoked else {})}


@router.get("/providers/{pid}/models")
async def provider_models(pid: str) -> List[Dict[str, Any]]:
    return [
        _svc.serialize_model_config(model)
        for model in _svc.list_provider_models(pid)
    ]


@router.get("/providers/{pid}/remote-models")
async def fetch_remote_models(pid: str, request: Request) -> Dict[str, Any]:
    """从供应商 API 拉取远程可用模型列表。"""
    if (_svc.get_provider(pid) or {}).get("account"):
        _check_local(request)
    try:
        return {"models": await _svc.fetch_provider_remote_models(pid)}
    except ValueError as e:
        # 非法 base_url（_validate_remote_url）属于客户端输入错误
        raise HTTPException(400, str(e)) from e
    except Exception as e:
        raise HTTPException(
            502,
            f"获取远程模型列表失败: {_svc.sanitize_error(e)}",
        ) from e


class ModelInfoReq(BaseModel):
    model: str
    api_type: ApiType = "openai"


@router.post("/model-info")
async def get_model_info(req: ModelInfoReq) -> Dict[str, Any]:
    """通过 litellm 查询模型能力信息（max_tokens / vision / tools 等）。"""
    return _svc.get_model_info(req.model, req.api_type)


class ModelInfoBatchReq(BaseModel):
    models: List[str] = Field(max_length=500)
    api_type: ApiType = "openai"


@router.post("/model-info/batch")
async def get_model_info_batch(req: ModelInfoBatchReq) -> Dict[str, Any]:
    """批量查询模型能力信息（litellm 本地模型表，一次请求返回全部）。

    供远程模型浏览器的行内元数据展示与批量添加使用，
    避免逐模型一次 HTTP 往返。
    """
    return {
        "info": {m: _svc.get_model_info(m, req.api_type) for m in dict.fromkeys(req.models)}
    }


class CreateModelReq(BaseModel):
    id: str
    model: str = ""
    model_types: List[ModelType] = Field(default_factory=lambda: [ModelType.CHAT])
    media_protocol_override: Optional[str] = None
    temperature_mode: model_settings.TemperatureMode = "auto"
    temperature: model_settings.Temperature | None = Field(
        default=None,
        description="可选采样温度；缺省不下发，由 provider/SDK 按模型默认决定",
    )
    top_p: Optional[float] = Field(
        default=None, ge=0, le=1,
        description="可选 nucleus 采样；缺省不下发，由 provider/SDK 按模型默认决定",
    )
    max_tokens: Optional[int] = Field(
        default=None, ge=0,
        description="可选输出预算上限；缺省不限制，由 provider/SDK 按模型默认决定",
    )
    frequency_penalty: float = Field(default=0.0, ge=-2, le=2)
    presence_penalty: float = Field(default=0.0, ge=-2, le=2)
    timeout: float = Field(default=120.0, gt=0)
    context_window: int = Field(default=0, ge=0)
    supports_vision: bool = False
    supports_video: bool = False
    supports_tools: bool = True
    supports_forced_tool_choice: bool = True
    vision_format: VisionFormat = "base64"
    supports_reasoning: bool = False
    reasoning_effort: ReasoningEffort = ""
    reply_reasoning_auto: bool = False
    reply_speed: Speed = "standard"
    speed_fallback: bool = Field(default=False, strict=True)
    speed_modes: list[str] = Field(default_factory=list, max_length=2)
    reply_reasoning_auto_rounds: int | None = Field(default=None, strict=True, ge=1)
    thinking: Dict[str, Any] = Field(
        default_factory=dict,
        description="思考下发契约（供应商无关）：param 目标字段 / map 档位映射 / on 开启值 / off 关闭值；空对象跟随模型默认行为",
    )
    chat_protocol: ChatProtocolValue = "chat_completions"
    cache_system_prompt: bool = False
    builtin_tools: List[Any] = Field(
        default_factory=list,
        description="供应商内置工具声明（服务端执行，如 web_search/code_interpreter）；与本地同名工具冲突时内置优先",
    )
    request_params: RequestParams = Field(default_factory=dict)
    extra_body: Dict[str, Any] = Field(default_factory=dict)
    extra_params: Dict[str, Any] = Field(
        default_factory=dict,
    )
    extra_headers: ExtraHeaders = Field(
        default_factory=dict,
        description="自定义请求头，最后应用到 HTTP 请求（可覆盖鉴权头）",
    )
    enabled: bool = True


@router.post("/providers/{pid}/models")
async def create_model(pid: str, req: CreateModelReq) -> Dict[str, Any]:
    params = _normalize_model_params(req)
    mid = params.pop("id")
    try:
        ok = _svc.add_model(pid, mid, **params)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except OSError as exc:
        raise HTTPException(503, "模型配置保存失败，请重试") from exc
    if not ok:
        raise HTTPException(409, f"模型 '{mid}' 已存在或供应商不存在")
    return {"status": "ok", "id": mid}


ModelName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class CopyModelReq(BaseModel):
    source_id: str
    new_id: ModelName
    model: ModelName | None = None


@router.post("/providers/{pid}/models/copy")
async def copy_model(pid: str, req: CopyModelReq) -> Dict[str, str]:
    try:
        copied = _svc.copy_model(pid, req.source_id, req.new_id, req.model)
    except KeyError as exc:
        raise HTTPException(404, "源模型不存在") from exc
    except OSError as exc:
        raise HTTPException(503, "模型配置保存失败，请重试") from exc
    if not copied:
        raise HTTPException(409, f"模型 '{req.new_id}' 已存在")
    return {"status": "ok", "id": req.new_id}


class ProviderModelOrderReq(BaseModel):
    expected: list[str]
    model_ids: list[str]


@router.put("/providers/{pid}/model-order")
async def set_provider_model_order(pid: str, req: ProviderModelOrderReq) -> Dict[str, str]:
    try:
        saved = _svc.set_provider_model_order(pid, req.expected, req.model_ids)
    except KeyError as exc:
        raise HTTPException(404, "供应商不存在") from exc
    except OSError as exc:
        raise HTTPException(503, "模型列表顺序保存失败，请重试") from exc
    if not saved:
        raise HTTPException(409, "模型列表已变化，请重新排序")
    return {"status": "ok"}


# ── 优先级 / 默认 / 测试（固定路径，必须在 /{model_id} 之前） ────────


class RoutingUpdate(BaseModel):
    revision: str = Field(min_length=1, max_length=128)
    policy: RoutingPolicy


@router.get("/routing")
async def routing_settings() -> dict[str, Any]:
    return _svc.routing_settings()


@router.put("/routing")
async def update_routing(req: RoutingUpdate) -> dict[str, Any]:
    try:
        ok = _svc.update_routing(req.policy, req.revision)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except OSError as exc:
        raise HTTPException(503, "模型路由保存失败，请重试") from exc
    if not ok:
        raise HTTPException(409, "路由设置已被修改，请重新加载后再编辑")
    return _svc.routing_settings()


@router.get("/routing/history")
async def route_history(response: Response) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    return {"recent": _svc.route_history()}


@router.get("/priorities")
async def get_priorities() -> Dict[str, List[Dict[str, Any]]]:
    return _svc.get_type_priorities()


class SetPriorityReq(BaseModel):
    model_ids: List[str]


@router.put("/priorities/{model_type}")
async def set_priority(model_type: str, req: SetPriorityReq) -> Dict[str, str]:
    try:
        _svc.set_type_priority(model_type, req.model_ids)
    except OSError as exc:
        raise HTTPException(503, "模型优先级保存失败，请重试") from exc
    return {"status": "ok"}


class SetDefaultReq(BaseModel):
    model_id: str


@router.put("/config/default")
async def set_default(req: SetDefaultReq) -> Dict[str, str]:
    try:
        ok = _svc.set_default(req.model_id)
    except OSError as exc:
        raise HTTPException(503, "默认模型保存失败，请重试") from exc
    if not ok:
        raise HTTPException(400, f"模型 '{req.model_id}' 不存在、已停用或不支持工具调用，无法设为默认对话模型")
    return {"status": "ok"}


@router.post("/reload")
async def reload_models() -> Dict[str, Any]:
    """从磁盘热重载模型配置（手改 llm_clients.json 后无需重启即可生效）。"""
    summary = _svc.reload_from_disk()
    if not summary.get("ok"):
        raise HTTPException(400, summary.get("error", "模型配置重载失败"))
    return summary


# ── 子代理统一注册表（内置难度档 + 自定义档案） ──────────────────────


@router.get("/sub-agents")
async def list_sub_agents() -> Dict[str, Any]:
    """全部子代理档案（内置难度档在前，含模型可用性标记）。"""
    return {"sub_agents": _svc.list_sub_agents()}


@contextmanager
def _sub_agent_write() -> Iterator[None]:
    """持久化失败可重试，字段校验仍由调用处映射为客户端错误。"""
    try:
        yield
    except OSError as exc:
        raise HTTPException(503, "子代理档案保存失败，请重试") from exc


class SubAgentCreateReq(BaseModel):
    name: str
    model_id: str
    description: str = ""
    instructions: str = ""
    tool_tags: List[str] = Field(default_factory=list)
    blocked_tools: List[str] = Field(default_factory=list)
    output_schema: Optional[Dict[str, Any]] = None


@router.post("/sub-agents")
async def create_sub_agent(req: SubAgentCreateReq) -> Dict[str, Any]:
    with _sub_agent_write():
        ok, message = _svc.create_sub_agent(
            req.name, req.model_id, req.description,
            instructions=req.instructions,
            tool_tags=req.tool_tags,
            blocked_tools=req.blocked_tools,
            output_schema=req.output_schema,
        )
    if not ok:
        raise HTTPException(400, message)
    return {"status": "ok", "message": message}


class SubAgentUpdateReq(BaseModel):
    model_id: Optional[str] = None
    models: Optional[List[str]] = None
    description: Optional[str] = None
    instructions: Optional[str] = None
    tool_tags: Optional[List[str]] = None
    blocked_tools: Optional[List[str]] = None
    output_schema: Optional[Dict[str, Any]] = None


@router.put("/sub-agents/{name}")
async def update_sub_agent(name: str, req: SubAgentUpdateReq) -> Dict[str, Any]:
    with _sub_agent_write():
        ok, message = _svc.update_sub_agent(
            name,
            model_id=req.model_id or "",
            models=req.models,
            description=req.description,
            instructions=req.instructions,
            tool_tags=req.tool_tags,
            blocked_tools=req.blocked_tools,
            output_schema="clear" if "output_schema" in req.model_fields_set and req.output_schema is None else req.output_schema,
        )
    if not ok:
        raise HTTPException(404 if "不存在" in message else 400, message)
    return {"status": "ok", "message": message}


@router.delete("/sub-agents/{name}")
async def delete_sub_agent(name: str) -> Dict[str, str]:
    with _sub_agent_write():
        ok, message = _svc.remove_sub_agent(name)
    if not ok:
        raise HTTPException(404 if "不存在" in message else 400, message)
    return {"status": "ok", "message": message}


class TestConnectionReq(BaseModel):
    proxy_mode: ProxyMode = "system"
    base_url: str
    api_key: str = ""
    provider_id: str = ""
    api_type: ApiType = "openai"
    extra_headers: ExtraHeaders = Field(default_factory=dict)


@router.post("/test")
async def test_connection(req: TestConnectionReq) -> Dict[str, str]:
    try:
        api_type = req.api_type
        if req.provider_id and "api_type" not in req.model_fields_set:
            prov = _svc.get_provider(req.provider_id)
            if prov is not None:
                api_type = prov.get("api_type", api_type)
        api_key = _svc.resolve_provider_api_key(req.provider_id, req.api_key, req.base_url, api_type)
        result = await _svc.test_connection(
            req.base_url, api_key, api_type, req.extra_headers or None, proxy_mode=req.proxy_mode,
        )
        return {"result": result}
    except ValueError as e:
        # 非法 base_url（_validate_remote_url）属于客户端输入错误
        raise HTTPException(400, str(e)) from e
    except Exception as e:
        return {
            "result": f"连接失败: {_svc.sanitize_error(e, req.api_key)}",
        }


@router.get("/api-types")
async def list_api_types() -> Dict[str, Any]:
    """返回支持的 api_type 列表（单一权威来源，前端不再硬编码）。

    common 组（openai/anthropic）为两大主流协议，市面上绝大多数中转/
    国产模型都是其兼容实现；其余归为 other。
    """
    return {"api_types": _svc.list_api_types()}


@router.get("/media-protocols")
async def list_media_protocols() -> Dict[str, Any]:
    """返回运行时媒体适配器清单，供供应商配置选择 ASR/TTS/图片等协议。"""
    return {"protocols": _svc.list_media_protocols()}


@router.get("/model-types")
async def list_model_types() -> Dict[str, Any]:
    """模型创建和编辑的能力选项。视觉路由还可随对话模型的视觉开关启用。"""
    return {"types": ModelType.selectable()}


class TestReasoningReq(BaseModel):
    model_id: ModelName
    provider_id: str | None = None
    regenerate: bool = False
    effort: ReasoningEffort | None = None


@router.post("/test-reasoning")
async def test_reasoning(req: TestReasoningReq) -> Dict[str, Any]:
    try:
        result = await _svc.generate_thinking(
            req.model_id, provider_id=req.provider_id, regenerate=req.regenerate, effort=req.effort,
        )
    except Exception as exc:
        return {"ok": False, "error": _svc.sanitize_error(exc)[:400]}
    return {"ok": True, **result}


class ProbeReq(BaseModel):
    base_url: str
    api_key: str = ""
    model: str
    api_type: ApiType = "openai"
    provider_id: str = ""


@router.post("/probe")
async def probe_capabilities(req: ProbeReq) -> Dict[str, Any]:
    try:
        api_key = _svc.resolve_provider_api_key(req.provider_id, req.api_key, req.base_url, req.api_type)
        return await _svc.probe_capabilities(
            req.base_url, api_key, req.model, req.api_type, provider_id=req.provider_id,
        )
    except Exception as e:
        return {"error": _svc.sanitize_error(e, req.api_key)}


# ── LiteLLM 模型价格表 ───────────────────────────────────────────────


@router.get("/cost-map/info")
async def get_cost_map_info() -> Dict[str, Any]:
    """返回当前内存中 LiteLLM 模型价格表的信息。"""
    return _svc.cost_map_info()


class CostMapUpdateReq(BaseModel):
    proxy_mode: ProxyMode = "system"


@router.post("/cost-map/update")
async def update_cost_map(req: CostMapUpdateReq) -> Dict[str, Any]:
    """从 GitHub 拉取最新 LiteLLM 模型价格表并合并（保留自定义注册模型），支持代理。"""
    try:
        return await _svc.update_cost_map(req.proxy_mode)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"更新失败: {e}") from e


# ── 模型（动态路径 /{model_id}，放最后避免吞掉固定路径） ────────────


class UpdateModelReq(model_settings.ModelPatch, extra="ignore"):
    """旧客户端可能提交只读字段，继续忽略。改名使用独立入口。"""

    expected_revision: str | None = Field(default=None, min_length=1, max_length=128)
    id: Optional[str] = None


class TestChatReq(BaseModel):
    """真实链路对话测试（保存并测试）。

    model_id 指向已保存模型时以其配置为基底；draft 为编辑中的模型草稿
    （模型级字段），合并后构造临时客户端走真实流式链路。
    """

    provider_id: str
    model_id: str = ""
    draft: Optional[UpdateModelReq] = None


@router.post("/test-chat")
async def test_chat(req: TestChatReq) -> Dict[str, Any]:
    try:
        draft = _normalize_model_params(req.draft) if req.draft is not None else None
        if draft is not None:
            draft.pop("id", None)
        return await _svc.test_chat(req.provider_id, req.model_id, draft)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    except Exception as e:
        return {"ok": False, "error": _svc.sanitize_error(e)}


@router.get("/config/model")
@router.get("/{model_id}")
async def get_model(model_id: str) -> Dict[str, Any]:
    cfg = _svc.get_model_config(model_id)
    if cfg is None:
        raise HTTPException(404, f"模型 '{model_id}' 不存在")
    return _svc.serialize_model_config(cfg)


@router.put("/config/model")
@router.put("/{model_id}")
async def update_model(model_id: str, req: UpdateModelReq) -> Dict[str, str]:
    params = _normalize_model_params(req)
    params.pop("id", None)  # 改名通过独立接口处理
    try:
        updated = _svc.update_model_with_revision(model_id, **params)
    except ModelRevisionConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except OSError as exc:
        raise HTTPException(503, "模型配置保存失败，请重试") from exc
    if not updated:
        raise HTTPException(404, f"模型 '{model_id}' 不存在")
    return {"status": "ok", "config_revision": updated}


@router.delete("/config/model")
@router.delete("/{model_id}")
async def remove_model(model_id: str) -> Dict[str, str]:
    try:
        removed = _svc.remove_model(model_id)
    except OSError as exc:
        raise HTTPException(503, "模型配置保存失败，请重试") from exc
    if not removed:
        raise HTTPException(404, f"模型 '{model_id}' 不存在")
    return {"status": "ok"}


class RenameModelReq(BaseModel):
    new_id: ModelName


@router.put("/{model_id}/rename")
@router.put("/config/rename")
async def rename_model(model_id: str, req: RenameModelReq) -> Dict[str, Any]:
    try:
        ok = _svc.rename_model(model_id, req.new_id)
    except OSError as exc:
        raise HTTPException(503, "模型配置保存失败，请重试") from exc
    return {"ok": ok}


class MovePriorityReq(BaseModel):
    direction: int


@router.put("/{model_id}/priority-move/{model_type}")
async def move_priority(
    model_id: str, model_type: str, req: MovePriorityReq,
) -> Dict[str, Any]:
    try:
        ok = _svc.move_model_priority(model_type, model_id, req.direction)
    except OSError as exc:
        raise HTTPException(503, "模型优先级保存失败，请重试") from exc
    return {"ok": ok}
