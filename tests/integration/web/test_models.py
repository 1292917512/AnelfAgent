from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from agent.llm.llm_client import LLMClientConfig
from services.model import ModelService

_serialize_model_config = ModelService().serialize_model_config

from web.routers.models import (
    CreateModelReq,
    CreateProviderReq,
    UpdateModelReq,
    _normalize_model_params,
)


class FakeManager:
    def __init__(self) -> None:
        self.provider = SimpleNamespace(api_key="secret-provider-key")
        self.updated: dict = {}

    def list_providers(self):
        return [{
            "id": "provider",
            "name": "Provider",
            "api_key": self.provider.api_key,
        }]

    def get_provider(self, provider_id: str):
        return self.provider if provider_id == "provider" else None

    def get_client(self, model_id: str):
        if model_id != "model":
            return None
        return SimpleNamespace(config=LLMClientConfig(
            name="model",
            model="gpt-4.1",
            provider_id="provider",
            api_key=self.provider.api_key,
        ))

    def update_provider(self, provider_id: str, **kwargs):
        self.updated = kwargs
        return provider_id == "provider"


def test_service_masks_all_read_api_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    service = ModelService()
    manager = FakeManager()
    monkeypatch.setattr(service, "_manager", lambda: manager)

    providers = service.list_providers()
    model = service.get_model_config("model")

    assert "secret-provider-key" not in providers[0]["api_key"]
    assert model is not None
    assert "secret-provider-key" not in model["api_key"]


def test_copied_model_names_and_provider_order_over_http(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from agent.llm.llm_manager import LLMManager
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


def test_masked_or_empty_key_preserves_existing_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = ModelService()
    manager = FakeManager()
    monkeypatch.setattr(service, "_manager", lambda: manager)

    assert service.update_provider("provider", api_key="secr****-key", name="New")
    assert manager.updated == {"name": "New"}


def test_error_sanitization_removes_configured_and_request_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = ModelService()
    manager = FakeManager()
    monkeypatch.setattr(service, "_manager", lambda: manager)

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
    serialized = _serialize_model_config({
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
