from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from agent.llm.llm_manager import LLMManager
from services.model import ModelService
from web.routers.models import (
    CreateModelReq,
    CreateProviderReq,
    UpdateModelReq,
    _normalize_model_params,
)


@pytest.fixture
def service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModelService:
    manager = LLMManager(str(tmp_path / "models.json"))
    assert manager.add_provider("provider", api_key="secret-provider-key")
    service = ModelService()
    monkeypatch.setattr(service, "_manager", lambda: manager)
    return service


def test_service_masks_all_read_api_keys(service: ModelService) -> None:
    assert service.add_model("provider", "model", model="gpt-4.1")
    providers = service.list_providers()
    provider = service.get_provider("provider")
    model = service.get_model_config("model")

    assert provider is not None and model is not None
    assert providers[0]["api_key"] == provider["api_key"] == model["api_key"] == "secr****-key"
    assert "secret-provider-key" not in str((providers, provider, model))
    assert model["reasoning_levels"] == []
    assert "reasoning_checks" not in model and "thinking_endpoint" not in model


def test_copied_model_names_and_provider_order_over_http(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from web.routers import models

    manager = LLMManager(str(tmp_path / "models.json"))
    manager.add_provider("p")
    manager.add_model("p", "org/base", "Remote")
    monkeypatch.setattr(models._svc, "_manager", lambda: manager)
    app = FastAPI()
    app.include_router(models.router)
    client = TestClient(app)
    root = "/models/providers/p"
    target = {"source_id": "org/base", "new_id": "  中文/copy  "}
    assert client.post(f"{root}/models/copy", json=target).json()["id"] == "中文/copy"
    assert client.post(f"{root}/models/copy", json=target).status_code == 409
    assert client.post(f"{root}/models/copy", json={**target, "source_id": "absent"}).status_code == 404
    assert client.post(f"{root}/models/copy", json={**target, "new_id": " "}).status_code == 422
    order = {"expected": ["org/base", "中文/copy"], "model_ids": ["中文/copy", "org/base"]}
    assert client.put(f"{root}/model-order", json=order).status_code == 200
    assert client.put(f"{root}/model-order", json=order).status_code == 200
    stale = {**order, "model_ids": order["expected"]}
    assert client.put(f"{root}/model-order", json=stale).status_code == 409
    assert [m["id"] for m in client.get(f"{root}/models").json()] == order["model_ids"]
    params = {"model_id": "中文/copy"}
    assert client.put("/models/config/model", params=params, json={"model": "Other"}).status_code == 200
    assert client.get("/models/config/model", params=params).json()["model"] == "Other"
    assert client.put("/models/config/rename", params=params, json={"new_id": "new/id"}).json() == {"ok": True}
    assert client.get(f"{root}/models").json()[0]["id"] == "new/id"
    assert client.delete("/models/config/model", params={"model_id": "new/id"}).status_code == 200
    assert client.get(f"{root}/models").json()[0]["model"] == "Remote"


@pytest.mark.parametrize("key", ["secr****-key", ""])
def test_masked_or_empty_key_preserves_existing_secret(service: ModelService, key: str) -> None:
    assert service.update_provider("provider", api_key=key, name="New")
    provider = service.get_provider("provider")
    assert provider is not None and provider["name"] == "New"
    assert service.resolve_provider_api_key("provider", "") == "secret-provider-key"


def test_error_sanitization_removes_configured_and_request_keys(service: ModelService) -> None:
    result = service.sanitize_error(
        RuntimeError("secret-provider-key request-secret"),
        "request-secret",
    )

    assert "secret-provider-key" not in result
    assert "request-secret" not in result


def test_extended_parameters_keep_top_level_and_body_separate() -> None:
    request = CreateModelReq(
        id="model",
        model="gpt-4.1",
        request_params={"api_version": "2025-01-01"},
        extra_body={"custom": True},
        extra_params={"legacy": 1},
    )

    normalized = _normalize_model_params(request)

    assert normalized["request_params"] == {"api_version": "2025-01-01"}
    assert normalized["extra_body"] == {"legacy": 1, "custom": True}
    assert normalized["extra_params"] == {}


def test_serialization_merges_legacy_extra_body() -> None:
    serialized = ModelService.serialize_model_config({
        "request_params": {"api_version": "2025-01-01"},
        "extra_body": {"new": True},
        "extra_params": {"legacy": True},
    })

    assert serialized["request_params"] == {"api_version": "2025-01-01"}
    assert serialized["extra_body"] == {"legacy": True, "new": True}
    assert "extra_params" not in serialized


def test_api_schemas_reject_invalid_protocol_and_ranges() -> None:
    with pytest.raises(ValidationError):
        CreateProviderReq(id="provider", api_type="unknown")
    with pytest.raises(ValidationError):
        UpdateModelReq(temperature=3)
    with pytest.raises(ValidationError):
        UpdateModelReq(timeout=0)
    with pytest.raises(ValidationError):
        UpdateModelReq(request_params={"model": "other"})


async def test_sub_agent_partial_update_and_retryable_persistence_error(monkeypatch) -> None:
    from fastapi import HTTPException

    from web.routers import models

    writes: list[dict[str, object]] = []

    def update(_name: str, **fields: object) -> tuple[bool, str]:
        writes.append(fields)
        return True, "ok"

    monkeypatch.setattr(models._svc, "update_sub_agent", update)
    await models.update_sub_agent("helper", models.SubAgentUpdateReq(description=""))
    await models.update_sub_agent("helper", models.SubAgentUpdateReq(output_schema=None))
    assert writes[0]["description"] == "" and writes[0]["output_schema"] is None
    assert writes[1]["description"] is None and writes[1]["output_schema"] == "clear"

    def disk_failure(_name: str, **fields: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(models._svc, "update_sub_agent", disk_failure)
    with pytest.raises(HTTPException) as failed:
        await models.update_sub_agent("helper", models.SubAgentUpdateReq(description="draft"))
    assert failed.value.status_code == 503


def test_thinking_generation_and_model_specific_settings_over_http(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import AsyncMock

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from core.config import ConfigItem
    from web.routers import config_meta, models

    manager = LLMManager(str(tmp_path / "models.json"))
    manager.add_provider("p", api_key="mock-credential")
    manager.add_model("p", "a", "test", supports_reasoning=True)
    manager.add_model("p", "voice", "test", model_types=["tts"])
    monkeypatch.setattr(ModelService, "_manager", staticmethod(lambda: manager))
    probe = AsyncMock(return_value=("off", "high"))
    monkeypatch.setattr("agent.llm.llm_manager.detect_efforts", probe)
    app = FastAPI()
    app.include_router(models.router)
    client = TestClient(app)
    route = "/models/test-reasoning"
    patch = "/models/config/model?model_id=a"
    setting = ConfigItem("test_effort", "models", "effort", "low", value_type="enum", tag="reasoning:chat")
    assert not config_meta._serialize_item(setting)["editable"]
    assert client.put(patch, json={"reply_reasoning_auto": True}).status_code == 400
    assert client.put(patch, json={"reasoning_effort": "high"}).status_code == 400
    assert not client.post(route, json={"model_id": "voice", "provider_id": "p"}).json()["ok"]
    probe.assert_not_awaited()
    result = client.post(route, json={"model_id": "a", "provider_id": "p"}).json()
    assert result["ok"] and result["reasoning_levels"] == ["off", "high"]
    assert result["thinking"] == {"param": "reasoning_effort", "off": "none", "map": {"high": "high"}}
    assert config_meta._serialize_item(setting)["options"] == ["", "off", "high"]
    assert client.put(patch, json={"reasoning_effort": "high", "reply_reasoning_auto": True}).status_code == 200
    assert client.put(patch, json={"reply_reasoning_auto": False}).status_code == 200
    public = client.get(patch).json()
    assert public["reasoning_effort"] == "high" and not public.get("reply_reasoning_auto")
    assert "thinking_endpoint" not in public and "mock-credential" not in str(public)
    probe.side_effect = ValueError("mock-credential unavailable")
    failure = client.post(route, json={"model_id": "a", "regenerate": True}).json()
    assert not failure["ok"] and "mock-credential" not in str(failure)
    assert client.get(patch).json()["thinking"] == result["thinking"]


def test_model_edits_from_tools_and_web_reject_stale_drafts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from entities.model_control.tools import list_models, update_model_config
    from web.routers import models

    manager = LLMManager(str(tmp_path / "models.json"))
    manager.add_provider("api", base_url="https://api.openai.com/v1")
    manager.add_model("api", "main", "gpt-6.3-astra")
    monkeypatch.setattr("agent.llm.get_llm_manager", lambda: manager)
    monkeypatch.setattr(models._svc, "_manager", lambda: manager)
    app = FastAPI()
    app.include_router(models.router)
    path = "/models/config/model?model_id=main"
    with TestClient(app) as client:
        first = client.get(path).json()["config_revision"]
        assert first == json.loads(list_models("main"))["config_revision"]
        assert client.get("/models/priorities").json()["chat"][0]["config_revision"] == first
        assert client.get("/models/providers/api/models").json()[0]["config_revision"] == first
        tool = json.loads(update_model_config("main", "reply_speed", "fast", first))
        assert tool["ok"] and first != tool["config_revision"]
        assert client.put(path, json={"enabled": False, "expected_revision": first}).status_code == 409
        newest = client.get(path).json()
        assert newest["enabled"] and newest["reply_speed"] == "fast"
        updated = client.put(path, json={"expected_revision": newest["config_revision"], "speed_fallback": True})
        assert updated.status_code == 200
        assert updated.json()["config_revision"] != newest["config_revision"]
        stale = json.loads(update_model_config("main", "enabled", "false", newest["config_revision"]))
        assert stale.get("error") and not stale["retryable"]
        assert client.get(path).json()["enabled"] and client.get(path).json()["speed_fallback"]
        assert client.put(path, json={"reply_speed": "ultrafast"}).status_code == 400
        assert client.put(path, json={"reply_speed": "standard"}).status_code == 200
        assert client.put(path, json={"request_params": {"seed": 42}, "extra_headers": {"X-Private": "test"}}).is_success
        assert client.put(path, json={"extra_body": {"verbosity": "low"}}).is_success
        cfg = manager.get_client("main").config
        assert cfg.request_params == {"seed": 42} and cfg.extra_headers == {"X-Private": "test"}
        assert client.put(path, json={"extra_headers": {}}).is_success
        assert cfg.extra_body == {"verbosity": "low"} and cfg.request_params == {"seed": 42} and not cfg.extra_headers
    assert "config_revision" not in Path(manager.config_path).read_text(encoding="utf-8")


async def test_agent_and_web_share_live_model_notifications(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """完整 Web 生命周期下，工具和 HTTP 的写入互相可见，事件仅通知刷新。"""
    import asyncio
    import json

    import httpx

    from core import realtime_hub
    from core.entity import EntityRegistry
    from core.path import ConfigPaths
    from entities.model_control import tools as _tools  # noqa: F401
    from web.server import create_app

    web_config = tmp_path / "webui.json"
    web_config.write_text(json.dumps({"auth": {"password": "", "api_keys": []},
                                      "server": {"host": "127.0.0.1", "port": 8092}}), encoding="utf-8")
    monkeypatch.setattr(ConfigPaths, "WEBUI_CONFIG", str(web_config))
    manager = LLMManager(str(tmp_path / "models.json"))
    manager.add_provider("gateway", base_url="https://gateway.invalid/v1", api_key="hidden-fixture")
    manager.add_model("gateway", "local-id", "remote-model", speed_modes=["fast"])
    monkeypatch.setattr("agent.llm.get_llm_manager", lambda: manager)
    app = create_app()
    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 1234))
    path = "/api/models/config/model?model_id=local-id"
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=transport, base_url="http://127.0.0.1:8092",
    ) as http:
        sub = realtime_hub.subscribe({"models_changed"})
        try:
            first = (await http.get(path)).raise_for_status().json()
            result = json.loads(await EntityRegistry.execute_tool("patch_model_config", json.dumps({
                "model_name": "local-id", "expected_revision": first["config_revision"],
                "changes": {"reply_speed": "fast", "speed_fallback": True},
            })))
            assert result.get("ok"), result
            assert await asyncio.wait_for(sub.queue.get(), 3) == {"event": "models_changed"}
            snapshot = (await http.get("/api/models/priorities")).raise_for_status().json()["chat"][0]
            assert snapshot["reply_speed"] == "fast" and snapshot["speed_fallback"]
            assert snapshot["config_revision"] == result["config_revision"]
            assert snapshot["speed_scope"] == first["speed_scope"]
            response = await http.put(path, json={"reply_speed": "standard",
                                                  "expected_revision": result["config_revision"]})
            assert response.is_success
            assert await asyncio.wait_for(sub.queue.get(), 3) == {"event": "models_changed"}
            detail = await EntityRegistry.execute_tool("list_models", '{"model_name":"local-id"}')
            assert "hidden-fixture" not in detail
            assert json.loads(detail)["config"]["reply_speed"] == "standard"
            assert json.loads(detail)["config_revision"] == response.json()["config_revision"]
        finally:
            realtime_hub.unsubscribe(sub)
